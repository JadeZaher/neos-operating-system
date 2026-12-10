"""JSON API blueprint for Graduated Engagement (Tier -1 -> Tier 0) device journeys.

Blueprint: device_journey_api_bp, url_prefix="/api/v1/journey-device"

Public endpoints (proof-of-possession verified, zero PII):
  - POST /api/v1/journey-device/touch     (Tier -1 micro-actions: thumbs_up, bookmarks, orientation)
  - POST /api/v1/journey-device/challenge (issue short-lived AuthChallenge for any Ed25519 or P-256 did:key)
  - POST /api/v1/journey-device/claim     (promote Tier -1 DeviceGuestJourney -> Tier 0 User + UserDeviceKey + session)
  - POST /api/v1/journey-device/login     (mint standard neos_session from any active non-revoked UserDeviceKey)

Authenticated endpoints (requires neos_session):
  - GET    /api/v1/journey-device/keys
  - POST   /api/v1/journey-device/keys    (register backup device key with KeyLinkageAttestation prev_key_digest)
  - DELETE /api/v1/journey-device/keys/<key_id:uuid>
"""

from __future__ import annotations

import uuid
import datetime as _dt

from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.api.helpers import parse_json_object, require_auth_user, str_field
from neos_agent.auth.middleware import make_session_cookie
from neos_agent.db.models import AuthSession, UserDeviceKey
from neos_agent.services.device_journey import (
    add_linked_device_key,
    authenticate_device_key_login,
    claim_device_journey,
    issue_device_challenge,
    record_guest_touch,
    revoke_device_key,
    serialize_device_key,
    serialize_journey,
)

device_journey_api_bp = Blueprint("device_journey_api", url_prefix="/api/v1/journey-device")


def _set_session_cookie(response, request: Request, session_id: uuid.UUID) -> None:
    settings = request.app.ctx.settings
    cookie_value = make_session_cookie(str(session_id), settings.SESSION_SECRET)
    response.add_cookie(
        "neos_session",
        cookie_value,
        httponly=True,
        secure=True,
        samesite="Lax",
        max_age=settings.SESSION_MAX_AGE_HOURS * 3600,
        path="/",
    )


def _parse_optional_uuid(raw, field_name: str) -> uuid.UUID | None:
    if raw in (None, ""):
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        raise ApiError(400, f"Invalid UUID for '{field_name}'") from None


@device_journey_api_bp.post("/touch")
async def guest_touch(request: Request):
    """POST /api/v1/journey-device/touch -- Zero-account Tier -1 micro-action."""
    body = parse_json_object(request)
    ecosystem_id = _parse_optional_uuid(body.get("ecosystem_id"), "ecosystem_id")

    async with request.app.ctx.db() as session:
        journey = await record_guest_touch(
            session,
            pubkey_did=body.get("pubkey_did", ""),
            action_kind=body.get("action_kind", ""),
            target_id=body.get("target_id", ""),
            timestamp=body.get("timestamp"),
            signature_hex=body.get("signature", ""),
            ecosystem_id=ecosystem_id,
            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
        )
        await session.commit()
        payload = serialize_journey(journey)

    return json({"journey": payload}, status=201)


@device_journey_api_bp.post("/challenge")
async def device_challenge(request: Request):
    """POST /api/v1/journey-device/challenge -- Issue a short-lived challenge for an Ed25519 or P-256 did:key."""
    body = parse_json_object(request)
    did = str_field(body, "did") or str_field(body, "pubkey_did")
    if not did:
        raise ApiError(400, "did is required")

    async with request.app.ctx.db() as session:
        challenge = await issue_device_challenge(session, did)
        await session.commit()
        challenge_hex = challenge.challenge

    return json({"challenge": challenge_hex}, status=200)


@device_journey_api_bp.post("/claim")
async def claim_journey(request: Request):
    """POST /api/v1/journey-device/claim -- Promote a Tier -1 DeviceGuestJourney into a Tier 0 User + UserDeviceKey."""
    body = parse_json_object(request)
    settings = request.app.ctx.settings

    async with request.app.ctx.db() as session:
        user, device_key, journey = await claim_device_journey(
            session,
            pubkey_did=body.get("pubkey_did") or body.get("did") or "",
            challenge_hex=body.get("challenge", ""),
            signature_hex=body.get("signature", ""),
            display_name=body.get("display_name", ""),
            label=body.get("label", "Primary device"),
            is_non_extractable=body.get("is_non_extractable"),
        )
        auth_session = AuthSession(
            id=uuid.uuid4(),
            user_id=user.id,
            expires_at=_dt.datetime.now(_dt.UTC) + _dt.timedelta(hours=settings.SESSION_MAX_AGE_HOURS),
            user_agent=(request.headers.get("user-agent") or "")[:500] or None,
            ip_address=(request.remote_addr or "")[:50] or None,
        )
        session.add(auth_session)
        await session.commit()

        payload = {
            "user": {
                "id": str(user.id),
                "did": user.did,
                "display_name": user.display_name,
            },
            "device_key": serialize_device_key(device_key),
            "journey": serialize_journey(journey) if journey is not None else None,
            "session_id": str(auth_session.id),
        }

    response = json(payload, status=201)
    _set_session_cookie(response, request, auth_session.id)
    return response


@device_journey_api_bp.post("/login")
async def device_key_login(request: Request):
    """POST /api/v1/journey-device/login -- Mint a standard neos_session from any active non-revoked UserDeviceKey."""
    body = parse_json_object(request)
    settings = request.app.ctx.settings

    async with request.app.ctx.db() as session:
        user, device_key, auth_session = await authenticate_device_key_login(
            session,
            did=body.get("did") or body.get("pubkey_did") or "",
            challenge_hex=body.get("challenge", ""),
            signature_hex=body.get("signature", ""),
            session_max_age_hours=settings.SESSION_MAX_AGE_HOURS,
            user_agent=request.headers.get("user-agent"),
            ip_address=request.remote_addr,
        )
        await session.commit()

        payload = {
            "success": True,
            "user": {
                "id": str(user.id),
                "did": user.did,
                "display_name": user.display_name,
            },
            "device_key": serialize_device_key(device_key) if device_key is not None else None,
            "session_id": str(auth_session.id),
        }

    response = json(payload, status=200)
    _set_session_cookie(response, request, auth_session.id)
    return response


@device_journey_api_bp.get("/keys")
async def list_device_keys(request: Request):
    """GET /api/v1/journey-device/keys -- List all device keys registered to the authenticated user."""
    user, unauth = require_auth_user(request)
    if unauth is not None:
        return unauth
    async with request.app.ctx.db() as session:
        keys = (await session.execute(
            select(UserDeviceKey)
            .where(UserDeviceKey.user_id == user.id)
            .order_by(UserDeviceKey.created_at.asc())
        )).scalars().all()
        items = [serialize_device_key(k) for k in keys]

    return json({"items": items, "total": len(items)}, status=200)


@device_journey_api_bp.post("/keys")
async def add_device_key(request: Request):
    """POST /api/v1/journey-device/keys -- Link a backup device key with signed KeyLinkageAttestation lineage."""
    user, unauth = require_auth_user(request)
    if unauth is not None:
        return unauth
    body = parse_json_object(request)

    async with request.app.ctx.db() as session:
        device_key = await add_linked_device_key(
            session,
            user=user,
            new_key_did=body.get("new_key_did", ""),
            prev_key_did=body.get("prev_key_did", ""),
            linkage_signature_hex=body.get("linkage_signature", ""),
            new_key_proof_signature_hex=body.get("new_key_proof_signature"),
            label=body.get("label", "Backup device"),
            is_non_extractable=body.get("is_non_extractable"),
        )
        await session.commit()
        payload = serialize_device_key(device_key)

    return json({"device_key": payload}, status=201)


@device_journey_api_bp.delete("/keys/<key_id:uuid>")
async def delete_device_key(request: Request, key_id: uuid.UUID):
    """DELETE /api/v1/journey-device/keys/:id -- Revoke a device key (refuses to revoke the last active key)."""
    user, unauth = require_auth_user(request)
    if unauth is not None:
        return unauth

    async with request.app.ctx.db() as session:
        key = await revoke_device_key(session, user=user, key_id=key_id)
        await session.commit()
        payload = serialize_device_key(key)

    return json({"device_key": payload}, status=200)
