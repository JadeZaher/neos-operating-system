"""Optional Universal Profile (Tribe Match) ticket sign-in and level-badge sync.

Ported from neos-den's five-check Ed25519 `connect_handback` flow and upgraded
for multi-ecosystem NEOS:
  - Multi-worker replay protection backed by DB `ExternalTicketNonce` (instead of
    process-local `_SEEN`).
  - Persists links in `UserExternalIdentity(provider="universal_profile")` without
    displacing anonymous `did:key` identity or mutating core `User` tables.
  - Optional `sync_level_badge()` webhook for `Explorer` / `Builder` / `Co-Creator`.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

import httpx
from nacl.signing import VerifyKey
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from neos_agent.db.models import ExternalTicketNonce, User, UserExternalIdentity

logger = logging.getLogger(__name__)

UP_PROVIDER = "universal_profile"
VALID_LEVEL_BADGES = frozenset({"Explorer", "Builder", "Co-Creator"})


def _str_setting(settings, name: str) -> str:
    val = getattr(settings, name, "")
    return val.strip() if isinstance(val, str) else ""


def is_up_configured(settings) -> bool:
    """True only when Universal Profile connection code is explicitly configured."""
    return bool(_str_setting(settings, "UP_CONNECTION_CODE"))


def canonical(note: dict) -> bytes:
    """Canonical compact sorted-key UTF-8 JSON bytes signed by Tribe Match."""
    return json.dumps(note, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _parse_time(value: str | None) -> datetime:
    raw = (value or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def verify_handback_note(
    session,
    note: dict,
    signature_hex: str,
    public_key_hex: str,
    site: str,
    *,
    now: datetime | None = None,
) -> str | None:
    """Run all five Universal Profile handback checks with DB-backed nonce replay protection.

    Returns ``None`` when the note is valid, else a short machine reason code:
    ``"signature"`` | ``"type"`` | ``"site"`` | ``"expired"`` | ``"nonce"``.
    """
    # 1. Ed25519 signature over canonical JSON note
    try:
        if not public_key_hex or not signature_hex:
            return "signature"
        VerifyKey(bytes.fromhex(public_key_hex)).verify(
            canonical(note),
            bytes.fromhex(signature_hex),
        )
    except Exception:
        return "signature"

    # 2. Envelope type and issuer
    if note.get("type") != "connect_handback" or note.get("issuer") != "tribe-match":
        return "type"

    # 3. Target site binding
    body = note.get("body") if isinstance(note.get("body"), dict) else {}
    if body.get("site") != site:
        return "site"

    # 4. Expiration check
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        expires_at = _parse_time(note.get("expires_at"))
        if expires_at <= current:
            return "expired"
    except Exception:
        return "expired"

    # 5. Multi-worker DB-backed nonce replay check
    nonce = note.get("nonce")
    if not isinstance(nonce, str) or not nonce.strip():
        return "nonce"
    nonce = nonce.strip()[:255]

    now_naive = current.replace(tzinfo=None)
    expires_naive = expires_at.replace(tzinfo=None)

    # Best-effort pruning of expired nonces for this provider
    await session.execute(
        delete(ExternalTicketNonce).where(
            ExternalTicketNonce.provider == UP_PROVIDER,
            ExternalTicketNonce.expires_at <= now_naive,
        )
    )

    try:
        async with session.begin_nested():
            session.add(
                ExternalTicketNonce(
                    id=uuid.uuid4(),
                    provider=UP_PROVIDER,
                    nonce=nonce,
                    expires_at=expires_naive,
                )
            )
            await session.flush()
    except IntegrityError:
        return "nonce"

    return None


async def exchange_ticket(
    session,
    settings,
    ticket: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[dict | None, str]:
    """Swap a one-time Universal Profile ticket for a verified handback body."""
    code = _str_setting(settings, "UP_CONNECTION_CODE")
    if not code:
        return None, "not_configured"
    api_base = (_str_setting(settings, "UP_API") or "https://api.tribematch.org/api/v1/up").rstrip("/")
    site = _str_setting(settings, "UP_SITE") or "neos"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15)
    try:
        key_resp = await client.get(f"{api_base}/public-key")
        if key_resp.status_code != 200:
            return None, f"public_key_{key_resp.status_code}"
        key_data = key_resp.json()
        public_key = key_data.get("public_key") or key_data.get("key") or ""

        resp = await client.post(
            f"{api_base}/exchange",
            json={"site": site, "code": code, "ticket": ticket},
        )
        if resp.status_code != 200:
            return None, f"exchange_{resp.status_code}"
        data = resp.json()
    finally:
        if owns_client:
            await client.aclose()

    note = data.get("note") if isinstance(data.get("note"), dict) else {}
    why = await verify_handback_note(
        session,
        note,
        data.get("signature") or "",
        public_key,
        site,
    )
    if why:
        return None, why
    return note.get("body") or {}, ""


async def read_profile(
    settings,
    person_id: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict:
    """Fetch optional Universal Profile parts for a verified person_id."""
    code = _str_setting(settings, "UP_CONNECTION_CODE")
    if not code or not person_id:
        return {}
    api_base = (_str_setting(settings, "UP_API") or "https://api.tribematch.org/api/v1/up").rstrip("/")
    site = _str_setting(settings, "UP_SITE") or "neos"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15)
    try:
        resp = await client.post(
            f"{api_base}/profile",
            json={"site": site, "code": code, "person_id": person_id},
        )
        return resp.json() if resp.status_code == 200 else {}
    finally:
        if owns_client:
            await client.aclose()


async def upsert_universal_profile_identity(
    session,
    *,
    user: User,
    body: dict,
    issuer: str = "tribe-match",
) -> UserExternalIdentity:
    """Attach or refresh a `universal_profile` external identity on `user` in place."""
    person_id = str(body.get("person_id") or "").strip()[:120]
    did_val = str(body.get("did") or "").strip()[:255]
    subject = person_id or did_val
    if not subject:
        raise ValueError("Universal Profile handback missing person_id and did")

    existing = await session.scalar(
        select(UserExternalIdentity).where(
            UserExternalIdentity.provider == UP_PROVIDER,
            UserExternalIdentity.issuer == issuer,
            UserExternalIdentity.subject == subject,
        )
    )
    metadata = {
        "did": did_val or None,
        "is_test": body.get("is_test") is True,
        "public_profile_url": (
            body.get("public_profile_url")
            if isinstance(body.get("public_profile_url"), str)
            and body.get("public_profile_url").startswith("https://")
            else None
        ),
    }
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    if existing is not None:
        if existing.user_id != user.id and existing.revoked_at is None:
            raise ValueError("Universal Profile identity is already linked to another user")
        existing.user_id = user.id
        existing.correlation_id = person_id or existing.correlation_id
        existing.metadata_json = metadata
        existing.revoked_at = None
        existing.linked_at = now_naive
        await session.flush()
        return existing

    identity = UserExternalIdentity(
        id=uuid.uuid4(),
        user_id=user.id,
        provider=UP_PROVIDER,
        issuer=issuer,
        subject=subject,
        correlation_id=person_id or None,
        verified_email=None,
        metadata_json=metadata,
        linked_at=now_naive,
    )
    session.add(identity)
    await session.flush()
    return identity


async def sync_level_badge(
    settings,
    *,
    person_id: str,
    level: str,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Optionally push a `Builder` / `Co-Creator` / `Explorer` level badge back to Universal Profile."""
    code = _str_setting(settings, "UP_CONNECTION_CODE")
    if not code or not person_id:
        return False
    if level not in VALID_LEVEL_BADGES:
        raise ValueError(f"Unsupported level badge: {level}")

    api_base = (_str_setting(settings, "UP_API") or "https://api.tribematch.org/api/v1/up").rstrip("/")
    site = _str_setting(settings, "UP_SITE") or "neos"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15)
    try:
        resp = await client.post(
            f"{api_base}/level",
            json={
                "site": site,
                "code": code,
                "person_id": person_id,
                "level": level,
            },
        )
        return 200 <= resp.status_code < 300
    except Exception as exc:
        logger.warning(
            "Universal Profile level badge sync failed for person_id=%s (%s)",
            person_id,
            type(exc).__name__,
        )
        return False
    finally:
        if owns_client:
            await client.aclose()
