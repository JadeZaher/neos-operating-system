"""Graduated Engagement ('Hitchhiker's Guide') Tier -1 -> Tier 0 device key service.

Tier -1 (Zero-Account Device Key):
  Browser generates a non-extractable ES256 (P-256) WebCrypto keypair stored in
  IndexedDB (or an Ed25519 keypair). Every micro-action (thumbs-up, bookmarked
  role/share, orientation step) proves key possession over (action_kind, target_id,
  timestamp) and records into DeviceGuestJourney with zero account modal and zero PII.

Tier 0 (Claimed Anonymous / Pseudonymous Member + Multi-Key Lineage):
  Promotes a DeviceGuestJourney into a pseudonymous User + UserDeviceKey. Adding a
  second backup device key requires a signed KeyLinkageAttestation carrying
  prev_key_digest so browser storage eviction never locks the member out, and any
  active non-revoked UserDeviceKey can mint a standard neos_session.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import uuid
from typing import Any

from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.auth.did import decode_did_key, verify_did_signature
from neos_agent.db.models import (
    AuthChallenge,
    AuthSession,
    DeviceGuestJourney,
    User,
    UserDeviceKey,
)

# Freshness window for proof-of-possession micro-action timestamps (seconds)
TOUCH_TIMESTAMP_SKEW_SECONDS = 300
# Default guest journey retention window
GUEST_JOURNEY_TTL_DAYS = 90
# Challenge TTL for claim / login
DEVICE_CHALLENGE_TTL_MINUTES = 5

ALLOWED_TOUCH_ACTIONS = frozenset({
    "thumbs_up",
    "bookmark_role",
    "bookmark_share",
    "bookmark_need",
    "orientation_step",
    "explore_circle",
    "intro_request",
})


def _utcnow_naive() -> _dt.datetime:
    """Naive UTC timestamp for TIMESTAMP WITHOUT TIME ZONE columns."""
    return _dt.datetime.now(_dt.UTC).replace(tzinfo=None)


def _utcnow_aware() -> _dt.datetime:
    """Timezone-aware UTC timestamp for AuthChallenge/AuthSession columns."""
    return _dt.datetime.now(_dt.UTC)


def canonical_touch_message(action_kind: str, target_id: str, timestamp: int | str) -> str:
    """Canonical payload signed by a Tier -1 device key for a micro-action."""
    return f"neos:touch:{action_kind}:{target_id}:{timestamp}"


def key_digest(key_did: str) -> str:
    """SHA-256 hex digest of a did:key string, used for KeyLinkageAttestation lineage."""
    return hashlib.sha256(key_did.encode("utf-8")).hexdigest()


def canonical_key_linkage_message(prev_key_digest: str, new_key_did: str) -> str:
    """Canonical KeyLinkageAttestation payload binding a new backup key to an active key."""
    return f"neos:key-link:{prev_key_digest}:{new_key_did}"


def _parse_touch_timestamp(raw: Any) -> tuple[int | str, float]:
    """Validate timestamp (Unix epoch seconds or ISO-8601 string) and return (canonical_str, epoch_float)."""
    if isinstance(raw, bool) or raw is None:
        raise ApiError(400, "timestamp is required")
    if isinstance(raw, (int, float)):
        epoch = float(raw)
        canonical = int(raw) if float(raw).is_integer() else str(raw)
        return canonical, epoch
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ApiError(400, "timestamp is required")
        try:
            epoch = float(text)
            return text, epoch
        except ValueError:
            try:
                parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=_dt.UTC)
                return text, parsed.timestamp()
            except ValueError:
                raise ApiError(400, "Invalid timestamp format (use Unix epoch seconds or ISO-8601)") from None
    raise ApiError(400, "Invalid timestamp format")


def _validate_did(did: str) -> str:
    """Validate that `did` is a supported Ed25519 or compressed P-256 did:key and return its algorithm."""
    try:
        alg, _ = decode_did_key(did)
        return alg
    except ValueError as exc:
        raise ApiError(400, f"Invalid did:key: {exc}") from None


async def issue_device_challenge(session, did: str) -> AuthChallenge:
    """Issue a short-lived AuthChallenge for any valid Ed25519 or P-256 did:key."""
    did = (did or "").strip()
    _validate_did(did)
    challenge = AuthChallenge(
        did=did,
        challenge=os.urandom(32).hex(),
        expires_at=_utcnow_aware() + _dt.timedelta(minutes=DEVICE_CHALLENGE_TTL_MINUTES),
        used=False,
    )
    session.add(challenge)
    await session.flush()
    return challenge


async def _consume_challenge(session, did: str, challenge_hex: str, signature_hex: str) -> None:
    """Validate, consume, and cryptographically verify an AuthChallenge for `did`."""
    row = (await session.execute(
        select(AuthChallenge).where(
            AuthChallenge.did == did,
            AuthChallenge.challenge == challenge_hex,
            AuthChallenge.used.is_(False),
        )
    )).scalar_one_or_none()
    if row is None:
        raise ApiError(401, "Invalid or expired challenge")

    expires = row.expires_at
    now_cmp = _utcnow_aware() if expires.tzinfo is not None else _utcnow_naive()
    if expires <= now_cmp:
        raise ApiError(401, "Invalid or expired challenge")

    row.used = True
    await session.flush()

    if not verify_did_signature(did, challenge_hex, signature_hex):
        raise ApiError(401, "Invalid signature")


async def record_guest_touch(
    session,
    *,
    pubkey_did: str,
    action_kind: str,
    target_id: str,
    timestamp: int | str,
    signature_hex: str,
    ecosystem_id: uuid.UUID | None = None,
    metadata: dict | None = None,
    now_epoch: float | None = None,
) -> DeviceGuestJourney:
    """Verify proof-of-possession and record a Tier -1 micro-action on DeviceGuestJourney."""
    pubkey_did = (pubkey_did or "").strip()
    action_kind = (action_kind or "").strip().lower()
    target_id = (target_id or "").strip()
    signature_hex = (signature_hex or "").strip()

    if not pubkey_did or not action_kind or not target_id or not signature_hex:
        raise ApiError(400, "pubkey_did, action_kind, target_id, timestamp, and signature are required")
    if len(action_kind) > 64 or len(target_id) > 255:
        raise ApiError(400, "action_kind or target_id exceeds length limit")
    if action_kind not in ALLOWED_TOUCH_ACTIONS:
        raise ApiError(400, f"Unsupported action_kind '{action_kind}'", {"allowed": sorted(ALLOWED_TOUCH_ACTIONS)})

    _validate_did(pubkey_did)
    ts_canonical, ts_epoch = _parse_touch_timestamp(timestamp)
    current_epoch = _utcnow_aware().timestamp() if now_epoch is None else now_epoch
    if abs(current_epoch - ts_epoch) > TOUCH_TIMESTAMP_SKEW_SECONDS:
        raise ApiError(400, "Touch timestamp is outside the acceptable freshness window")

    message = canonical_touch_message(action_kind, target_id, ts_canonical)
    if not verify_did_signature(pubkey_did, message, signature_hex):
        raise ApiError(401, "Invalid device proof-of-possession signature")

    now = _utcnow_naive()
    expires_at = now + _dt.timedelta(days=GUEST_JOURNEY_TTL_DAYS)

    journey = await session.scalar(
        select(DeviceGuestJourney).where(DeviceGuestJourney.pubkey_did == pubkey_did)
    )
    entry: dict[str, Any] = {
        "action_kind": action_kind,
        "target_id": target_id,
        "timestamp": ts_canonical,
        "recorded_at": now.isoformat(),
    }
    if ecosystem_id is not None:
        entry["ecosystem_id"] = str(ecosystem_id)
    if isinstance(metadata, dict) and metadata:
        entry["metadata"] = metadata

    if journey is None:
        journey = DeviceGuestJourney(
            id=uuid.uuid4(),
            pubkey_did=pubkey_did,
            ecosystem_id=ecosystem_id,
            micro_actions=[entry],
            expires_at=expires_at,
        )
        session.add(journey)
    else:
        existing_actions = list(journey.micro_actions or [])
        existing_actions.append(entry)
        journey.micro_actions = existing_actions
        if ecosystem_id is not None and journey.ecosystem_id is None:
            journey.ecosystem_id = ecosystem_id
        journey.expires_at = expires_at

    await session.flush()
    return journey


async def claim_device_journey(
    session,
    *,
    pubkey_did: str,
    challenge_hex: str,
    signature_hex: str,
    display_name: str,
    label: str = "Primary device",
    is_non_extractable: bool | None = None,
) -> tuple[User, UserDeviceKey, DeviceGuestJourney | None]:
    """Promote a Tier -1 DeviceGuestJourney into a Tier 0 pseudonymous User + UserDeviceKey."""
    pubkey_did = (pubkey_did or "").strip()
    challenge_hex = (challenge_hex or "").strip()
    signature_hex = (signature_hex or "").strip()
    display_name = (display_name or "").strip()
    label = (label or "Primary device").strip()[:120]

    if not pubkey_did or not challenge_hex or not signature_hex:
        raise ApiError(400, "pubkey_did, challenge, and signature are required")
    if not display_name:
        display_name = f"Member-{pubkey_did[-8:]}"

    alg = _validate_did(pubkey_did)
    await _consume_challenge(session, pubkey_did, challenge_hex, signature_hex)

    # Check if key is already bound to another user
    existing_key = await session.scalar(
        select(UserDeviceKey).where(UserDeviceKey.key_did == pubkey_did)
    )
    if existing_key is not None:
        if existing_key.revoked_at is not None:
            raise ApiError(403, "This device key has been revoked")
        user = await session.scalar(select(User).where(User.id == existing_key.user_id))
        if user is None or user.disabled_at is not None:
            raise ApiError(403, "Account unavailable")
        journey = await session.scalar(
            select(DeviceGuestJourney).where(DeviceGuestJourney.pubkey_did == pubkey_did)
        )
        if journey is not None and journey.claimed_by_user_id is None:
            journey.claimed_by_user_id = user.id
            journey.claimed_at = _utcnow_naive()
            await session.flush()
        return user, existing_key, journey

    journey = await session.scalar(
        select(DeviceGuestJourney).where(DeviceGuestJourney.pubkey_did == pubkey_did)
    )
    if journey is not None and journey.claimed_by_user_id is not None:
        raise ApiError(409, "This guest journey has already been claimed")

    user = await session.scalar(select(User).where(User.did == pubkey_did))
    if user is None:
        user = User(
            id=uuid.uuid4(),
            did=pubkey_did,
            display_name=display_name,
        )
        session.add(user)
        await session.flush()
    elif user.disabled_at is not None:
        raise ApiError(403, "Account unavailable")

    non_extractable = (alg == "p256") if is_non_extractable is None else bool(is_non_extractable)
    device_key = UserDeviceKey(
        id=uuid.uuid4(),
        user_id=user.id,
        key_did=pubkey_did,
        key_alg=alg,
        label=label,
        is_non_extractable=non_extractable,
    )
    session.add(device_key)

    if journey is not None:
        journey.claimed_by_user_id = user.id
        journey.claimed_at = _utcnow_naive()

    await session.flush()
    return user, device_key, journey


async def add_linked_device_key(
    session,
    *,
    user: User,
    new_key_did: str,
    prev_key_did: str,
    linkage_signature_hex: str,
    new_key_proof_signature_hex: str | None = None,
    label: str = "Backup device",
    is_non_extractable: bool | None = None,
) -> UserDeviceKey:
    """Register a backup/secondary UserDeviceKey with signed KeyLinkageAttestation lineage."""
    new_key_did = (new_key_did or "").strip()
    prev_key_did = (prev_key_did or "").strip()
    linkage_signature_hex = (linkage_signature_hex or "").strip()
    label = (label or "Backup device").strip()[:120]

    if not new_key_did or not prev_key_did or not linkage_signature_hex:
        raise ApiError(400, "new_key_did, prev_key_did, and linkage_signature are required")
    if new_key_did == prev_key_did:
        raise ApiError(400, "new_key_did must differ from prev_key_did")

    new_alg = _validate_did(new_key_did)
    _validate_did(prev_key_did)

    # Confirm prev_key_did is an active key owned by `user`
    prev_key = await session.scalar(
        select(UserDeviceKey).where(
            UserDeviceKey.user_id == user.id,
            UserDeviceKey.key_did == prev_key_did,
            UserDeviceKey.revoked_at.is_(None),
        )
    )
    if prev_key is None and user.did != prev_key_did:
        raise ApiError(403, "prev_key_did is not an active device key for this account")

    existing_new = await session.scalar(
        select(UserDeviceKey).where(UserDeviceKey.key_did == new_key_did)
    )
    if existing_new is not None:
        raise ApiError(409, "This device key is already registered")

    digest = key_digest(prev_key_did)
    attestation_msg = canonical_key_linkage_message(digest, new_key_did)
    if not verify_did_signature(prev_key_did, attestation_msg, linkage_signature_hex):
        raise ApiError(401, "Invalid KeyLinkageAttestation signature from previous device key")

    if new_key_proof_signature_hex is not None:
        if not verify_did_signature(new_key_did, attestation_msg, new_key_proof_signature_hex.strip()):
            raise ApiError(401, "Invalid proof-of-possession signature from new device key")

    non_extractable = (new_alg == "p256") if is_non_extractable is None else bool(is_non_extractable)
    device_key = UserDeviceKey(
        id=uuid.uuid4(),
        user_id=user.id,
        key_did=new_key_did,
        key_alg=new_alg,
        label=label,
        is_non_extractable=non_extractable,
        prev_key_digest=digest,
        linkage_signature=linkage_signature_hex,
    )
    session.add(device_key)
    await session.flush()
    return device_key


async def revoke_device_key(session, *, user: User, key_id: uuid.UUID) -> UserDeviceKey:
    """Revoke a UserDeviceKey while refusing to revoke the user's last active key."""
    key = await session.scalar(
        select(UserDeviceKey).where(
            UserDeviceKey.id == key_id,
            UserDeviceKey.user_id == user.id,
        )
    )
    if key is None:
        raise ApiError(404, "Device key not found")
    if key.revoked_at is not None:
        return key

    active_keys = list((await session.execute(
        select(UserDeviceKey).where(
            UserDeviceKey.user_id == user.id,
            UserDeviceKey.revoked_at.is_(None),
        )
    )).scalars().all())
    if len(active_keys) <= 1:
        raise ApiError(409, "Cannot revoke your last active device key; add a backup key first")

    key.revoked_at = _utcnow_naive()
    await session.flush()
    return key


async def authenticate_device_key_login(
    session,
    *,
    did: str,
    challenge_hex: str,
    signature_hex: str,
    session_max_age_hours: int = 168,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, UserDeviceKey | None, AuthSession]:
    """Authenticate any active non-revoked UserDeviceKey (or primary User.did) and mint an AuthSession."""
    did = (did or "").strip()
    challenge_hex = (challenge_hex or "").strip()
    signature_hex = (signature_hex or "").strip()

    if not did or not challenge_hex or not signature_hex:
        raise ApiError(400, "did, challenge, and signature are required")

    _validate_did(did)
    await _consume_challenge(session, did, challenge_hex, signature_hex)

    # First check UserDeviceKey (supports primary + backup keys across P-256 and Ed25519)
    device_key = await session.scalar(
        select(UserDeviceKey).where(UserDeviceKey.key_did == did)
    )
    user: User | None = None
    if device_key is not None:
        if device_key.revoked_at is not None:
            raise ApiError(401, "This device key has been revoked")
        user = await session.scalar(select(User).where(User.id == device_key.user_id))
    else:
        # Fallback to primary User.did for legacy users without UserDeviceKey rows
        user = await session.scalar(select(User).where(User.did == did))

    if user is None:
        raise ApiError(404, "No account is registered for this device key")
    if user.disabled_at is not None:
        raise ApiError(403, "Account unavailable")

    auth_session = AuthSession(
        id=uuid.uuid4(),
        user_id=user.id,
        expires_at=_utcnow_aware() + _dt.timedelta(hours=session_max_age_hours),
        user_agent=user_agent[:500] if user_agent else None,
        ip_address=ip_address[:50] if ip_address else None,
    )
    session.add(auth_session)
    await session.flush()
    return user, device_key, auth_session


def serialize_journey(journey: DeviceGuestJourney) -> dict:
    return {
        "id": str(journey.id),
        "pubkey_did": journey.pubkey_did,
        "ecosystem_id": str(journey.ecosystem_id) if journey.ecosystem_id else None,
        "micro_actions": list(journey.micro_actions or []),
        "micro_action_count": len(journey.micro_actions or []),
        "claimed_by_user_id": str(journey.claimed_by_user_id) if journey.claimed_by_user_id else None,
        "claimed_at": journey.claimed_at.isoformat() if journey.claimed_at else None,
        "expires_at": journey.expires_at.isoformat() if journey.expires_at else None,
    }


def serialize_device_key(key: UserDeviceKey) -> dict:
    return {
        "id": str(key.id),
        "user_id": str(key.user_id),
        "key_did": key.key_did,
        "key_alg": key.key_alg,
        "label": key.label,
        "is_non_extractable": key.is_non_extractable,
        "prev_key_digest": key.prev_key_digest,
        "has_linkage_signature": bool(key.linkage_signature),
        "revoked_at": key.revoked_at.isoformat() if key.revoked_at else None,
        "created_at": key.created_at.isoformat() if key.created_at else None,
    }
