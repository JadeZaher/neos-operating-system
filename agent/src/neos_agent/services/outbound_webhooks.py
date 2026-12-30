"""Outbound webhook secret protection, connect-time DNS pinning SSRF guard, and durable outbox delivery."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import time
from typing import Literal
import uuid
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
import httpcore
import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.db.models import User
from neos_agent.db.models.webhooks import OutboundWebhook, OutboundWebhookDelivery

logger = logging.getLogger(__name__)

# One uniform message so callers cannot probe internal DNS/IP topology through distinct errors.
TARGET_NOT_ALLOWED = "Webhook target is not allowed"

WEBHOOK_EVENT_CATALOG = frozenset({
    "notification.created",
    "automation.triggered",
    "proposal.created",
    "proposal.entered_consent",
    "event.starting_soon",
    "meeting.started",
    "meeting.ended",
    "meeting.action_executed",
    "project.created",
    "work_item.created",
    "work_item.moved",
    "work_item.completed",
    "newcomer.joined",
    "webhook.test",
})

WEBHOOK_SCOPES = frozenset({"personal", "ecosystem"})
MAX_WEBHOOKS_PER_OWNER = 20
MAX_URL_LENGTH = 2048
MAX_PAYLOAD_BYTES = 256 * 1024
MAX_ATTEMPTS = 5
LEASE_DURATION = timedelta(minutes=2)
BACKOFF_SCHEDULE = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(minutes=30),
)

_HKDF_SALT = b"neos-outbound-webhook-v1"
_HKDF_INFO = b"aes-256-gcm"
_ENVELOPE_VERSION = "v1"


async def _owner_still_steward(session: AsyncSession, hook: OutboundWebhook) -> bool:
    """Live check that an ecosystem hook's owner still administers its ecosystem."""
    from neos_agent.api.policy import can_administer_ecosystem
    from neos_agent.db.models import Member

    if hook.ecosystem_id is None:
        return False
    member = await session.scalar(
        select(Member).where(Member.user_id == hook.owner_user_id, Member.ecosystem_id == hook.ecosystem_id)
    )
    return can_administer_ecosystem(member, hook.ecosystem_id)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _stamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(segment: str, expected_len: int | None = None) -> bytes:
    cleaned = segment.strip()
    if not cleaned:
        raise ValueError("Empty base64url segment")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    if expected_len is not None and len(raw) != expected_len:
        raise ValueError("Unexpected decoded byte length")
    return raw


def _is_production() -> bool:
    return os.environ.get("NEOS_ENV", "development") == "production"


def _resolve_master_secret(settings=None) -> str:
    if _is_production():
        # Production never falls back to other secrets: key separation is the point.
        val = (getattr(settings, "WEBHOOK_SECRET_KEY", None) if settings is not None else None) or os.environ.get("WEBHOOK_SECRET_KEY") or ""
        trimmed = str(val).strip()
        if len(trimmed.encode("utf-8")) >= 32:
            return trimmed
        raise RuntimeError("WEBHOOK_SECRET_KEY (>= 32 bytes) is required in production")
    for attr in ("WEBHOOK_SECRET_KEY", "ENGAGEMENT_SIGNING_SECRET", "SESSION_SECRET"):
        val = (getattr(settings, attr, None) if settings is not None else None) or os.environ.get(attr) or ""
        trimmed = str(val).strip()
        if len(trimmed.encode("utf-8")) >= 32:
            return trimmed
    raise RuntimeError(
        "WEBHOOK_SECRET_KEY, ENGAGEMENT_SIGNING_SECRET, or SESSION_SECRET (>= 32 bytes) is required"
    )


def is_webhook_crypto_configured(settings=None) -> bool:
    try:
        _resolve_master_secret(settings)
        return True
    except RuntimeError:
        return False


def _derive_encryption_key(settings=None, *, secret_material: str | None = None) -> bytes:
    raw = secret_material.strip() if secret_material else _resolve_master_secret(settings)
    if len(raw.encode("utf-8")) < 32:
        raise RuntimeError("Webhook encryption secret must be at least 32 bytes")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(raw.encode("utf-8"))


def generate_webhook_secret() -> tuple[str, str]:
    secret = f"whsec_{_b64u_encode(secrets.token_bytes(32))}"
    return secret, secret[:12]


def encrypt_webhook_secret(
    plaintext: str,
    owner_user_id: uuid.UUID | str,
    ecosystem_id: uuid.UUID | str | None,
    *,
    settings=None,
    secret_material: str | None = None,
    iv: bytes | None = None,
) -> str:
    key = _derive_encryption_key(settings, secret_material=secret_material)
    nonce = iv if iv is not None else secrets.token_bytes(12)
    if len(nonce) != 12:
        raise ValueError("AES-256-GCM nonce must be 12 bytes")
    aad = f"{owner_user_id}:{ecosystem_id or 'personal'}".encode("utf-8")
    ct_and_tag = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    ciphertext, tag = ct_and_tag[:-16], ct_and_tag[-16:]
    return f"{_ENVELOPE_VERSION}.{_b64u_encode(nonce)}.{_b64u_encode(ciphertext)}.{_b64u_encode(tag)}"


def decrypt_webhook_secret(
    envelope: str,
    owner_user_id: uuid.UUID | str,
    ecosystem_id: uuid.UUID | str | None,
    *,
    settings=None,
    secret_material: str | None = None,
) -> str:
    parts = envelope.split(".")
    if len(parts) != 4 or parts[0] != _ENVELOPE_VERSION:
        raise ValueError("Unsupported encrypted webhook secret envelope")
    nonce = _b64u_decode(parts[1], 12)
    ciphertext = _b64u_decode(parts[2])
    tag = _b64u_decode(parts[3], 16)
    key = _derive_encryption_key(settings, secret_material=secret_material)
    aad = f"{owner_user_id}:{ecosystem_id or 'personal'}".encode("utf-8")
    plaintext = AESGCM(key).decrypt(nonce, ciphertext + tag, aad)
    return plaintext.decode("utf-8")


def sign_webhook_payload(signing_secret: str, raw_body: str, timestamp_seconds: int) -> str:
    signed_message = f"{timestamp_seconds}.{raw_body}".encode("utf-8")
    digest = hmac.new(signing_secret.encode("utf-8"), signed_message, hashlib.sha256).hexdigest()
    return f"t={timestamp_seconds},v1={digest}"


def is_public_ip(raw_ip: str) -> bool:
    cleaned = raw_ip.strip().strip("[]")
    if "%" in cleaned:
        return False
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr.sixtofour is not None:
            return False
        else:
            words = addr.packed
            # NAT64 64:ff9b::/96 -> validate embedded IPv4 tail
            if words[:12] == b"\x00\x64\xff\x9b" + b"\x00" * 8:
                addr = ipaddress.IPv4Address(words[12:16])
            else:
                if not (words[0] & 0xE0 == 0x20):  # Strictly 2000::/3 global unicast
                    return False
                w0 = int.from_bytes(words[0:2], "big")
                w1 = int.from_bytes(words[2:4], "big")
                if w0 == 0x2001 and (w1 & 0xFE00) == 0:  # IETF protocol assignments 2001::/23
                    return False
                if w0 == 0x2001 and w1 == 0x0DB8:  # Documentation
                    return False
                if w0 == 0x3FFF and (w1 & 0xF000) == 0:  # Documentation
                    return False
                if addr.is_multicast or addr.is_private or addr.is_reserved or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
                    return False
                return True

    cgnat = ipaddress.IPv4Network("100.64.0.0/10")
    benchmarking = ipaddress.IPv4Network("198.18.0.0/15")
    if addr in cgnat or addr in benchmarking:
        return False
    return bool(addr.is_global) and not (
        addr.is_multicast
        or addr.is_private
        or addr.is_reserved
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
    )


async def resolve_public_ips(host: str, port: int, *, resolver=None) -> list[str]:
    """Validate destination hostname/literal IP and return ordered validated public IP strings."""
    cleaned_host = host.strip().strip("[]").rstrip(".").lower()
    if (
        not cleaned_host
        or cleaned_host == "localhost"
        or cleaned_host.endswith(".localhost")
        or cleaned_host.endswith(".local")
        or cleaned_host.endswith(".internal")
    ):
        raise ValueError("Webhook target host is not permitted")

    try:
        ipaddress.ip_address(cleaned_host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not is_public_ip(cleaned_host):
            raise ValueError("Webhook target IP address is not publicly routable")
        return [cleaned_host]

    lookup = resolver or asyncio.get_running_loop().getaddrinfo
    try:
        records = await lookup(cleaned_host, port, type=socket.SOCK_STREAM)
    except OSError as err:
        raise ValueError("Webhook target hostname could not be resolved") from err

    if not records:
        raise ValueError("Webhook target hostname could not be resolved")

    validated: list[str] = []
    for rec in records:
        ip_str = str(rec[4][0]).split("%", 1)[0]
        if not is_public_ip(ip_str):
            raise ValueError("Webhook target resolved to a non-public IP address")
        if ip_str not in validated:
            validated.append(ip_str)
    return validated


async def validate_webhook_target(raw_url: str, *, resolver=None) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip() or len(raw_url.strip()) > MAX_URL_LENGTH:
        raise ValueError("Webhook target URL must be a non-empty string up to 2048 characters")

    cleaned = raw_url.strip()
    try:
        parsed = urlsplit(cleaned)
        host = (parsed.hostname or "").strip("[]").rstrip(".").lower()
        port = parsed.port or 443
    except ValueError as err:
        raise ValueError("Webhook target URL is invalid") from err

    if parsed.scheme.lower() != "https":
        raise ValueError("Webhook target URL must use HTTPS")
    if parsed.username or parsed.password or "@" in parsed.netloc or parsed.fragment:
        raise ValueError("Webhook target URL must not include credentials or fragments")

    await resolve_public_ips(host, port, resolver=resolver)
    return cleaned


class _SsrfPinningBackend(httpcore.AsyncNetworkBackend):
    """Connect-time DNS pinning network backend eliminating DNS rebinding TOCTOU."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, resolver=None):
        self._inner = inner
        self._resolver = resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        ips = await resolve_public_ips(host, port, resolver=self._resolver)
        last_err: Exception | None = None
        for ip in ips:
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_err = exc
        raise last_err or OSError("Unable to connect to validated public address")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        raise ValueError("Unix domain sockets are not permitted for webhook egress")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def build_ssrf_http_client(*, resolver=None) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient pinned to public IPs with redirects and proxies disabled."""
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool._network_backend = _SsrfPinningBackend(
        transport._pool._network_backend,
        resolver=resolver,
    )
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(10.0, connect=5.0),
        follow_redirects=False,
        trust_env=False,
    )


def serialize_webhook(hook: OutboundWebhook) -> dict:
    return {
        "id": str(hook.id),
        "owner_user_id": str(hook.owner_user_id),
        "scope": hook.scope,
        "ecosystem_id": str(hook.ecosystem_id) if hook.ecosystem_id else None,
        "name": hook.name,
        "target_url": hook.target_url,
        "secret_prefix": hook.secret_prefix,
        "event_types": list(hook.event_types or []),
        "active": bool(hook.active),
        "last_delivered_at": _stamp(hook.last_delivered_at),
        "last_failed_at": _stamp(hook.last_failed_at),
        "created_at": _stamp(hook.created_at),
        "updated_at": _stamp(hook.updated_at),
    }


def serialize_delivery(row: OutboundWebhookDelivery) -> dict:
    return {
        "id": str(row.id),
        "webhook_id": str(row.webhook_id),
        "event_id": row.event_id,
        "event_type": row.event_type,
        "attempt_count": int(row.attempt_count or 0),
        "status": row.status,
        "last_http_status": row.last_http_status,
        "last_error": row.last_error,
        "next_attempt_at": _stamp(row.next_attempt_at),
        "delivered_at": _stamp(row.delivered_at),
        "created_at": _stamp(row.created_at),
    }


async def stage_webhook_deliveries(
    session: AsyncSession,
    *,
    scope: Literal["personal", "ecosystem"],
    event_id: str,
    event_type: str,
    payload: dict,
    owner_user_id: uuid.UUID | None = None,
    ecosystem_id: uuid.UUID | None = None,
    webhook_id: uuid.UUID | None = None,
) -> int:
    """Stage durable webhook deliveries strictly isolated to `scope` ('personal' or 'ecosystem')."""
    if event_type not in WEBHOOK_EVENT_CATALOG or scope not in WEBHOOK_SCOPES:
        return 0

    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    if len(raw_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        logger.warning("Skipping webhook payload over 256 KiB for event %s", event_id)
        return 0

    stmt = select(OutboundWebhook).where(
        OutboundWebhook.active.is_(True),
        OutboundWebhook.revoked_by_admin_at.is_(None),
        OutboundWebhook.scope == scope,
    )
    if scope == "personal":
        if owner_user_id is None:
            return 0
        stmt = stmt.where(OutboundWebhook.owner_user_id == owner_user_id)
    else:
        if ecosystem_id is None:
            return 0
        stmt = stmt.where(OutboundWebhook.ecosystem_id == ecosystem_id)
        if owner_user_id is not None and webhook_id is None:
            stmt = stmt.where(OutboundWebhook.owner_user_id == owner_user_id)

    if webhook_id is not None:
        stmt = stmt.where(OutboundWebhook.id == webhook_id)

    hooks = list((await session.scalars(stmt)).all())
    now = _utcnow()
    staged = 0
    for hook in hooks:
        subscribed = set(hook.event_types or [])
        if event_type not in subscribed:
            continue
        try:
            async with session.begin_nested():
                session.add(
                    OutboundWebhookDelivery(
                        id=uuid.uuid4(),
                        webhook_id=hook.id,
                        event_id=event_id[:160],
                        event_type=event_type[:80],
                        payload_json=raw_json,
                        attempt_count=0,
                        status="pending",
                        next_attempt_at=now,
                    )
                )
                await session.flush()
            staged += 1
        except IntegrityError:
            pass
    return staged


@dataclass(frozen=True)
class PreparedWebhookDelivery:
    delivery_id: uuid.UUID
    webhook_id: uuid.UUID
    target_url: str
    signing_secret: str
    event_type: str
    payload_json: str


async def send_signed_webhook_http(
    prepared: PreparedWebhookDelivery,
    *,
    client: httpx.AsyncClient | None = None,
    resolver=None,
    now_seconds: int | None = None,
) -> tuple[bool, int | None, str | None]:
    """Stream signed POST without redirects or response-body buffering, returning (ok, status, err)."""
    if len(prepared.payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return False, None, "Webhook payload exceeds 256 KiB limit"

    try:
        destination = await validate_webhook_target(prepared.target_url, resolver=resolver)
    except ValueError as err:
        logger.warning("Webhook target rejected: %s", err)
        return False, None, TARGET_NOT_ALLOWED

    ts = now_seconds if now_seconds is not None else int(time.time())
    signature = sign_webhook_payload(prepared.signing_secret, prepared.payload_json, ts)
    headers = {
        "Content-Type": "application/json",
        "X-NEOS-Event": prepared.event_type,
        "X-NEOS-Delivery": str(prepared.delivery_id),
        "X-NEOS-Signature": signature,
    }

    owns_client = client is None
    active_client = client or build_ssrf_http_client(resolver=resolver)
    try:
        async with asyncio.timeout(15.0):
            async with active_client.stream(
                "POST",
                destination,
                content=prepared.payload_json.encode("utf-8"),
                headers=headers,
            ) as response:
                status_code = response.status_code
        if 200 <= status_code < 300:
            return True, status_code, None
        return False, status_code, f"Destination returned HTTP {status_code}"
    except (TimeoutError, asyncio.TimeoutError, httpx.HTTPError, OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc):
            logger.warning("Webhook target rejected during delivery: %s", exc)
            return False, None, TARGET_NOT_ALLOWED
        return False, None, "Network delivery failed or timed out"
    finally:
        if owns_client:
            await active_client.aclose()


async def deliver_single_webhook(
    delivery: OutboundWebhookDelivery,
    hook: OutboundWebhook,
    *,
    settings=None,
    client: httpx.AsyncClient | None = None,
    resolver=None,
    now_seconds: int | None = None,
) -> tuple[bool, int | None, str | None]:
    """Decrypt secret and send one signed webhook HTTP POST."""
    if len(delivery.payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return False, None, "Webhook payload exceeds 256 KiB limit"

    try:
        signing_secret = decrypt_webhook_secret(
            hook.signing_secret_enc,
            hook.owner_user_id,
            hook.ecosystem_id,
            settings=settings,
        )
    except Exception:
        return False, None, "Unable to decrypt webhook signing secret"

    prepared = PreparedWebhookDelivery(
        delivery_id=delivery.id,
        webhook_id=hook.id,
        target_url=hook.target_url,
        signing_secret=signing_secret,
        event_type=delivery.event_type,
        payload_json=delivery.payload_json,
    )
    return await send_signed_webhook_http(
        prepared,
        client=client,
        resolver=resolver,
        now_seconds=now_seconds,
    )


async def deliver_due_webhooks(
    factory,
    settings=None,
    *,
    batch_size: int = 25,
    client: httpx.AsyncClient | None = None,
    resolver=None,
) -> int:
    """Claim due deliveries, perform external HTTP completely outside DB sessions, then finalize with lease fencing."""
    if not is_webhook_crypto_configured(settings):
        return 0

    scan_now = _utcnow()
    from sqlalchemy import or_

    async with factory() as session:
        due_ids = list(
            (
                await session.scalars(
                    select(OutboundWebhookDelivery.id)
                    .where(
                        or_(
                            (OutboundWebhookDelivery.status.in_(("pending", "failed")))
                            & (
                                OutboundWebhookDelivery.next_attempt_at.is_(None)
                                | (OutboundWebhookDelivery.next_attempt_at <= scan_now)
                            ),
                            (OutboundWebhookDelivery.status == "processing")
                            & OutboundWebhookDelivery.lease_expires_at.is_not(None)
                            & (OutboundWebhookDelivery.lease_expires_at <= scan_now),
                        )
                    )
                    .order_by(OutboundWebhookDelivery.next_attempt_at.asc(), OutboundWebhookDelivery.created_at.asc())
                    .limit(batch_size)
                )
            ).all()
        )

    if not due_ids:
        return 0

    processed = 0
    for delivery_id in due_ids:
        claim_token = secrets.token_hex(16)
        claim_now = _utcnow()
        lease_until = claim_now + LEASE_DURATION
        prepared: PreparedWebhookDelivery | None = None
        claimed_attempts = 0
        early_dead_error: str | None = None

        # Phase 1: atomic CAS claim + load owner/webhook/secret + release DB session before network I/O
        async with factory() as session:
            result = await session.execute(
                update(OutboundWebhookDelivery)
                .where(
                    OutboundWebhookDelivery.id == delivery_id,
                    or_(
                        (OutboundWebhookDelivery.status.in_(("pending", "failed")))
                        & (
                            OutboundWebhookDelivery.next_attempt_at.is_(None)
                            | (OutboundWebhookDelivery.next_attempt_at <= claim_now)
                        ),
                        (OutboundWebhookDelivery.status == "processing")
                        & OutboundWebhookDelivery.lease_expires_at.is_not(None)
                        & (OutboundWebhookDelivery.lease_expires_at <= claim_now),
                    ),
                )
                .values(status="processing", claim_token=claim_token, lease_expires_at=lease_until)
            )
            if not result.rowcount:
                await session.rollback()
                continue
            await session.commit()

            delivery = await session.get(OutboundWebhookDelivery, delivery_id)
            if delivery is None or delivery.claim_token != claim_token or delivery.status != "processing":
                continue
            claimed_attempts = int(delivery.attempt_count or 0)
            hook = await session.get(OutboundWebhook, delivery.webhook_id)
            owner = await session.get(User, hook.owner_user_id) if hook is not None else None

            steward_lost = False
            if hook is not None and hook.active and hook.scope == "ecosystem":
                steward_lost = not await _owner_still_steward(session, hook)
                if steward_lost:
                    hook.active = False
                    await session.commit()

            if hook is None or not hook.active:
                early_dead_error = (
                    "Webhook owner is no longer an ecosystem steward" if steward_lost
                    else "Webhook endpoint is inactive or removed"
                )
            elif owner is None or owner.disabled_at is not None:
                early_dead_error = "Webhook owner account is disabled"
            elif len(delivery.payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
                early_dead_error = "Webhook payload exceeds 256 KiB limit"
            else:
                try:
                    secret = decrypt_webhook_secret(
                        hook.signing_secret_enc,
                        hook.owner_user_id,
                        hook.ecosystem_id,
                        settings=settings,
                    )
                    prepared = PreparedWebhookDelivery(
                        delivery_id=delivery.id,
                        webhook_id=hook.id,
                        target_url=hook.target_url,
                        signing_secret=secret,
                        event_type=delivery.event_type,
                        payload_json=delivery.payload_json,
                    )
                except Exception:
                    early_dead_error = "Unable to decrypt webhook signing secret"

        # Phase 2: external HTTPS delivery completely outside DB connection pool
        if early_dead_error is not None:
            ok, status_code, error_msg, force_dead = False, None, early_dead_error, True
        else:
            assert prepared is not None
            ok, status_code, error_msg = await send_signed_webhook_http(
                prepared,
                client=client,
                resolver=resolver,
            )
            force_dead = error_msg in {
                "Webhook payload exceeds 256 KiB limit",
                "Unable to decrypt webhook signing secret",
            }

        # Phase 3: lease-fenced finalization in fresh session
        finished = _utcnow()
        next_attempt_count = claimed_attempts + 1
        async with factory() as session:
            if ok:
                res = await session.execute(
                    update(OutboundWebhookDelivery)
                    .where(
                        OutboundWebhookDelivery.id == delivery_id,
                        OutboundWebhookDelivery.claim_token == claim_token,
                        OutboundWebhookDelivery.status == "processing",
                    )
                    .values(
                        attempt_count=next_attempt_count,
                        status="delivered",
                        last_http_status=status_code,
                        last_error=None,
                        delivered_at=finished,
                        next_attempt_at=None,
                        claim_token=None,
                        lease_expires_at=None,
                    )
                )
                if res.rowcount and prepared is not None:
                    await session.execute(
                        update(OutboundWebhook)
                        .where(OutboundWebhook.id == prepared.webhook_id)
                        .values(last_delivered_at=finished)
                    )
            else:
                dead_letter = force_dead or next_attempt_count >= MAX_ATTEMPTS
                next_status = "dead_letter" if dead_letter else "failed"
                next_at = (
                    None
                    if dead_letter
                    else finished + BACKOFF_SCHEDULE[min(next_attempt_count - 1, len(BACKOFF_SCHEDULE) - 1)]
                )
                bounded_error = (error_msg or "Delivery failed")[:512]
                res = await session.execute(
                    update(OutboundWebhookDelivery)
                    .where(
                        OutboundWebhookDelivery.id == delivery_id,
                        OutboundWebhookDelivery.claim_token == claim_token,
                        OutboundWebhookDelivery.status == "processing",
                    )
                    .values(
                        attempt_count=next_attempt_count,
                        status=next_status,
                        last_http_status=status_code,
                        last_error=bounded_error,
                        next_attempt_at=next_at,
                        claim_token=None,
                        lease_expires_at=None,
                    )
                )
                if res.rowcount and prepared is not None:
                    await session.execute(
                        update(OutboundWebhook)
                        .where(OutboundWebhook.id == prepared.webhook_id)
                        .values(last_failed_at=finished)
                    )
            await session.commit()
        processed += 1

    return processed
