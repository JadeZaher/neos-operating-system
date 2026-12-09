"""Key-bound and PIN-bound single-use Bridge onboarding handoffs into private or public ecosystems."""
from __future__ import annotations

import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.auth.did import did_key_jwk_thumbprint, verify_did_signature
from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import (
    BridgeOnboardingHandoff,
    Domain,
    Ecosystem,
    EcosystemBridgeLink,
    User,
    UserDeviceKey,
)
from neos_agent.services.bridge_link import BridgeRefused, base_url, hash_token
from neos_agent.services.member_lifecycle import agreement_brief, place_member

DEFAULT_HANDOFF_TTL_HOURS = 24
MAX_HANDOFF_TTL_HOURS = 72


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def mint_onboarding_handoff(
    session,
    link: EcosystemBridgeLink,
    body: dict[str, Any],
) -> tuple[BridgeOnboardingHandoff, str]:
    """Mint a single-use, human-only, key- or PIN-bound `BridgeOnboardingHandoff`."""
    if not isinstance(body, dict):
        raise BridgeRefused("body")

    room_id = str(body.get("room_id") or "").strip()
    if not room_id or len(room_id) > 200:
        raise BridgeRefused("body", "'room_id' is required (max 200 chars).")

    if body.get("human_only") is False:
        raise BridgeRefused("human-only")

    bound_pubkey_thumbprint = (
        str(body["bound_pubkey_thumbprint"]).strip()
        if body.get("bound_pubkey_thumbprint")
        else None
    )
    raw_pin = str(body["pin"]).strip() if body.get("pin") else None
    pin_hash = str(body["pin_hash"]).strip() if body.get("pin_hash") else None
    if raw_pin and not pin_hash:
        pin_hash = hash_token(raw_pin)

    # Refuse unbound bearer invites into private ecosystems!
    if not bound_pubkey_thumbprint and not pin_hash:
        raise BridgeRefused("unbound-handoff")

    expected_did = str(body["expected_did"]).strip() if body.get("expected_did") else None

    recommended_domain_id = None
    if body.get("recommended_domain_id"):
        try:
            dom_uuid = uuid.UUID(str(body["recommended_domain_id"]))
        except (ValueError, TypeError):
            raise BridgeRefused("bad-ref", "'recommended_domain_id' must be a valid UUID.") from None
        dom = await session.scalar(
            restrict_to_ecosystems(
                select(Domain).where(Domain.id == dom_uuid),
                Domain,
                [link.ecosystem_id],
                include_shared=False,
            )
        )
        if dom is None:
            raise BridgeRefused("bad-ref", "'recommended_domain_id' does not belong to this ecosystem.")
        recommended_domain_id = dom.id

    recommended_team_id = None
    if body.get("recommended_team_id"):
        try:
            recommended_team_id = uuid.UUID(str(body["recommended_team_id"]))
        except (ValueError, TypeError):
            raise BridgeRefused("bad-ref", "'recommended_team_id' must be a valid UUID.") from None

    starter_draft_payload = body.get("starter_draft_payload")
    if starter_draft_payload is not None and not isinstance(starter_draft_payload, dict):
        raise BridgeRefused("body", "'starter_draft_payload' must be a JSON object.")

    ttl_hours = DEFAULT_HANDOFF_TTL_HOURS
    if body.get("ttl_hours") is not None:
        try:
            ttl_hours = int(body["ttl_hours"])
        except (ValueError, TypeError):
            raise BridgeRefused("body", "'ttl_hours' must be an integer.") from None
        ttl_hours = max(1, min(ttl_hours, MAX_HANDOFF_TTL_HOURS))

    raw_token = secrets.token_urlsafe(32)
    handoff = BridgeOnboardingHandoff(
        id=uuid.uuid4(),
        ecosystem_id=link.ecosystem_id,
        room_id=room_id,
        token_hash=hash_token(raw_token),
        bound_pubkey_thumbprint=bound_pubkey_thumbprint,
        pin_hash=pin_hash,
        expected_did=expected_did,
        recommended_domain_id=recommended_domain_id,
        recommended_team_id=recommended_team_id,
        starter_draft_payload=starter_draft_payload,
        human_only=True,
        expires_at=_utcnow() + timedelta(hours=ttl_hours),
    )
    session.add(handoff)
    await session.flush()
    return handoff, raw_token


def handoff_url(raw_token: str) -> str:
    return f"{base_url()}/welcome/bridge?token={raw_token}"


def canonical_handoff_claim_message(raw_token: str) -> str:
    """Canonical domain-separated message signed by a device key to prove possession during handoff claim."""
    return f"neos:bridge-handoff-claim:{raw_token.strip()}"


async def _user_owned_did_keys(session, user: User) -> list[str]:
    """Return all active did:key identifiers owned by `user` (active UserDeviceKeys + user.did)."""
    rows = (
        await session.scalars(
            select(UserDeviceKey.key_did).where(
                UserDeviceKey.user_id == user.id,
                UserDeviceKey.revoked_at.is_(None),
            )
        )
    ).all()
    owned: list[str] = []
    seen: set[str] = set()
    for did in list(rows) + ([user.did] if user.did else []):
        text = (did or "").strip()
        if text.startswith("did:key:") and text not in seen:
            seen.add(text)
            owned.append(text)
    return owned


async def claim_onboarding_handoff(
    session,
    *,
    user: User,
    raw_token: str,
    key_did: str | None = None,
    key_proof_signature: str | None = None,
    pin: str | None = None,
    display_name: str | None = None,
) -> dict[str, Any]:
    """Claim a single-use key/PIN-bound `BridgeOnboardingHandoff` and place the member via `place_member(..., public_only=False)`."""
    token = (raw_token or "").strip()
    if not token:
        raise ApiError(400, "Handoff token is required.")

    candidate_hash = hash_token(token)
    handoff = await session.scalar(
        select(BridgeOnboardingHandoff)
        .where(BridgeOnboardingHandoff.token_hash == candidate_hash)
        .with_for_update()
    )
    if handoff is None or not hmac.compare_digest(
        handoff.token_hash.encode("utf-8"), candidate_hash.encode("utf-8")
    ):
        raise ApiError(404, "Onboarding handoff not found.")

    if handoff.claimed_at is not None:
        raise ApiError(409, "This onboarding handoff has already been claimed.", {"code": "HANDOFF_ALREADY_CLAIMED"})

    now = _utcnow()
    if handoff.expires_at <= now:
        raise ApiError(410, "This onboarding handoff has expired.", {"code": "HANDOFF_EXPIRED"})

    # Verify cryptographic key ownership + live proof-of-possession signature
    if handoff.bound_pubkey_thumbprint:
        expected_tp = handoff.bound_pubkey_thumbprint.strip()
        owned_dids = await _user_owned_did_keys(session, user)
        requested_did = (key_did or "").strip()
        if requested_did:
            owned_dids = [d for d in owned_dids if d == requested_did]

        matched_dids: list[str] = []
        for candidate_did in owned_dids:
            try:
                tp = did_key_jwk_thumbprint(candidate_did)
            except ValueError:
                continue
            if hmac.compare_digest(expected_tp.encode("utf-8"), tp.encode("utf-8")):
                matched_dids.append(candidate_did)

        if not matched_dids:
            raise ApiError(
                403,
                "Authenticated account does not own the device key bound to this onboarding handoff.",
                {"code": "HANDOFF_KEY_MISMATCH"},
            )

        sig_hex = (key_proof_signature or "").strip()
        claim_msg = canonical_handoff_claim_message(token)
        if not sig_hex or not any(
            verify_did_signature(did, claim_msg, sig_hex) for did in matched_dids
        ):
            raise ApiError(
                403,
                "Valid cryptographic proof-of-possession signature is required for this key-bound handoff.",
                {"code": "HANDOFF_KEY_PROOF_INVALID"},
            )
    if handoff.pin_hash:
        given_pin = (pin or "").strip()
        if not given_pin or not hmac.compare_digest(
            handoff.pin_hash.encode("utf-8"), hash_token(given_pin).encode("utf-8")
        ):
            raise ApiError(
                403,
                "PIN does not match this onboarding handoff.",
                {"code": "HANDOFF_PIN_MISMATCH"},
            )
    if handoff.expected_did and user.did != handoff.expected_did:
        raise ApiError(
            403,
            "Authenticated identity does not match the expected DID for this handoff.",
            {"code": "HANDOFF_DID_MISMATCH"},
        )

    ecosystem = await session.get(Ecosystem, handoff.ecosystem_id)
    if ecosystem is None:
        raise ApiError(404, "Target ecosystem no longer exists.")

    chosen_name = (display_name or user.display_name or "New Member").strip()[:255]
    placement = await place_member(
        session,
        user_id=user.id,
        ecosystem=ecosystem,
        display_name=chosen_name,
        member_key=f"MEM-{uuid.uuid4().hex[:8].upper()}",
        trigger="bridge_handoff",
        public_only=False,
    )

    handoff.claimed_by_user_id = user.id
    handoff.claimed_at = now
    await session.flush()

    return {
        "handoff_id": str(handoff.id),
        "ecosystem_id": str(ecosystem.id),
        "ecosystem_name": ecosystem.name,
        "member_id": str(placement.member.id),
        "current_status": placement.member.current_status,
        "trigger": placement.outcome,
        "required_agreements": [agreement_brief(a) for a in placement.missing],
        "join_gates": placement.join_gates,
        "recommended_domain_id": str(handoff.recommended_domain_id) if handoff.recommended_domain_id else None,
        "recommended_team_id": str(handoff.recommended_team_id) if handoff.recommended_team_id else None,
        "starter_draft_payload": handoff.starter_draft_payload,
    }
