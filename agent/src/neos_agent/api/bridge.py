"""Authenticated member & steward API for Bridge Rooms (`/api/v1/bridge/*`)."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.api.guards import authenticated, caller_in, caller_user_id
from neos_agent.api.helpers import parse_json_object, str_field
from neos_agent.api.policy import is_proposal_author, is_steward_in
from neos_agent.db.models import (
    BridgeDraftConfirmation,
    Ecosystem,
    EcosystemBridgeLink,
    Member,
    MemberBridgeLink,
    Proposal,
    User,
)
from neos_agent.services.act_gates import TransitionRefused, normalize_act_policy, transition_proposal
from neos_agent.services.bridge_link import (
    _proposal_notice_payload,
    enqueue_bridge_notice,
    generate_bridge_secret,
    generate_signing_secret,
    hash_token,
    mint_pair_code,
    set_member_room_consent,
)
from neos_agent.services.bridge_onboarding import claim_onboarding_handoff

logger = logging.getLogger(__name__)

bridge_api_bp = Blueprint("bridge_api", url_prefix="/api/v1/bridge")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _serialize_eco_link(link: EcosystemBridgeLink) -> dict:
    return {
        "id": str(link.id),
        "ecosystem_id": str(link.ecosystem_id),
        "name": link.name,
        "bridge_api_url": link.bridge_api_url,
        "notice_url": link.notice_url,
        "key_custody_mode": link.key_custody_mode,
        "is_active": link.is_active,
        "created_at": link.created_at.isoformat() if link.created_at else None,
    }


def _serialize_member_link(mlink: MemberBridgeLink) -> dict:
    return {
        "id": str(mlink.id),
        "ecosystem_id": str(mlink.ecosystem_id),
        "member_id": str(mlink.member_id),
        "room_actor_ref": mlink.room_actor_ref,
        "allow_room_drafts": mlink.allow_room_drafts_at is not None and mlink.revoked_at is None,
        "allow_room_drafts_at": mlink.allow_room_drafts_at.isoformat() if mlink.allow_room_drafts_at else None,
        "bridge_room_id": mlink.bridge_room_id,
        "revoked_at": mlink.revoked_at.isoformat() if mlink.revoked_at else None,
    }


def _serialize_draft(prop: Proposal) -> dict:
    return {
        "id": str(prop.id),
        "proposal_id": prop.proposal_id,
        "ecosystem_id": str(prop.ecosystem_id),
        "title": prop.title,
        "type": prop.type,
        "decision_type": prop.decision_type,
        "status": prop.status,
        "proposed_change": prop.proposed_change,
        "rationale": prop.rationale,
        "affected_domain": prop.affected_domain,
        "from_room": prop.from_room,
        "room_ref": prop.room_ref,
        "room_thread_id": prop.room_thread_id,
        "room_about": prop.room_about,
        "room_accepted_at": prop.room_accepted_at.isoformat() if prop.room_accepted_at else None,
        "created_at": prop.created_at.isoformat() if prop.created_at else None,
    }


def _serialize_confirmation(conf: BridgeDraftConfirmation) -> dict:
    return {
        "id": str(conf.id),
        "ecosystem_id": str(conf.ecosystem_id),
        "room_id": conf.room_id,
        "thread_id": conf.thread_id,
        "title": conf.title,
        "action_kind": conf.action_kind,
        "payload": conf.payload_json,
        "draft_sha256": conf.draft_sha256,
        "status": conf.status,
        "expires_at": conf.expires_at.isoformat() if conf.expires_at else None,
        "approved_at": conf.approved_at.isoformat() if conf.approved_at else None,
        "executed_at": conf.executed_at.isoformat() if conf.executed_at else None,
        "bridge_response_ref": conf.bridge_response_ref,
    }


# ---------------------------------------------------------------------------
# Steward link management: GET/POST/DELETE /ecosystems/<eco_id>/links
# ---------------------------------------------------------------------------


@bridge_api_bp.get("/ecosystems/<eco_id:uuid>/links")
@authenticated
async def list_ecosystem_bridge_links(request: Request, eco_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, eco_id)
        if not is_steward_in(caller, eco_id):
            raise ApiError(403, "Only stewards of this ecosystem may manage Bridge links.")
        links = (await session.execute(
            select(EcosystemBridgeLink)
            .where(EcosystemBridgeLink.ecosystem_id == eco_id)
            .order_by(EcosystemBridgeLink.created_at.desc())
        )).scalars().all()
    return json({"items": [_serialize_eco_link(link) for link in links]})


@bridge_api_bp.post("/ecosystems/<eco_id:uuid>/links")
@authenticated
async def create_ecosystem_bridge_link(request: Request, eco_id: uuid.UUID):
    body = parse_json_object(request)
    name = str_field(body, "name")
    bridge_api_url = str_field(body, "bridge_api_url")
    notice_url = str_field(body, "notice_url") or None
    key_custody_mode = str_field(body, "key_custody_mode") or "direct_only"
    if not name or not bridge_api_url:
        raise ApiError(400, "'name' and 'bridge_api_url' are required.")
    if key_custody_mode not in ("direct_only", "session_escrow"):
        raise ApiError(400, "'key_custody_mode' must be 'direct_only' or 'session_escrow'.")

    async with request.app.ctx.db() as session:
        if await session.get(Ecosystem, eco_id) is None:
            raise ApiError(404, "Ecosystem not found.")
        caller = await caller_in(session, request, eco_id)
        if not is_steward_in(caller, eco_id):
            raise ApiError(403, "Only stewards of this ecosystem may create Bridge links.")

        inbound_token = generate_bridge_secret()
        signing_secret = generate_signing_secret()
        link = EcosystemBridgeLink(
            id=uuid.uuid4(),
            ecosystem_id=eco_id,
            name=name[:255],
            bridge_api_url=bridge_api_url[:500],
            inbound_token_hash=hash_token(inbound_token),
            outbound_signing_secret=signing_secret,
            notice_url=notice_url[:500] if notice_url else None,
            key_custody_mode=key_custody_mode,
            is_active=True,
            created_by_member_id=caller.id,
        )
        session.add(link)
        await session.commit()
        await session.refresh(link)

    return json(
        {
            **_serialize_eco_link(link),
            "inbound_token": inbound_token,
            "outbound_signing_secret": signing_secret,
        },
        status=201,
    )


@bridge_api_bp.delete("/ecosystems/<eco_id:uuid>/links/<link_id:uuid>")
@authenticated
async def delete_ecosystem_bridge_link(request: Request, eco_id: uuid.UUID, link_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, eco_id)
        if not is_steward_in(caller, eco_id):
            raise ApiError(403, "Only stewards of this ecosystem may remove Bridge links.")
        link = await session.scalar(
            select(EcosystemBridgeLink).where(
                EcosystemBridgeLink.id == link_id,
                EcosystemBridgeLink.ecosystem_id == eco_id,
            )
        )
        if link is None:
            raise ApiError(404, "Bridge link not found.")
        link.is_active = False
        await session.commit()
    return json({"id": str(link_id), "is_active": False})


# ---------------------------------------------------------------------------
# Member opt-in & zero-PII pairing code
# ---------------------------------------------------------------------------


def _parse_eco_uuid(raw) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw).strip())
    except (ValueError, TypeError, AttributeError):
        raise ApiError(400, "A valid 'ecosystem_id' UUID is required.") from None


@bridge_api_bp.get("/me/consent")
@authenticated
async def get_my_bridge_consent(request: Request):
    uid = caller_user_id(request)
    eco_param = request.args.get("ecosystem_id")
    async with request.app.ctx.db() as session:
        stmt = select(MemberBridgeLink).where(MemberBridgeLink.user_id == uid)
        if eco_param:
            stmt = stmt.where(MemberBridgeLink.ecosystem_id == _parse_eco_uuid(eco_param))
        rows = (await session.execute(stmt.order_by(MemberBridgeLink.created_at.desc()))).scalars().all()
    return json({"items": [_serialize_member_link(r) for r in rows]})


@bridge_api_bp.put("/me/consent")
@authenticated
async def update_my_bridge_consent(request: Request):
    body = parse_json_object(request)
    eco_id = _parse_eco_uuid(body.get("ecosystem_id"))
    allow = body.get("allow_room_drafts")
    if not isinstance(allow, bool):
        raise ApiError(400, "'allow_room_drafts' must be a boolean.")

    async with request.app.ctx.db() as session:
        member = await caller_in(session, request, eco_id)
        if member is None or member.current_status != "active":
            raise ApiError(403, "Only active members of this ecosystem may opt in to Bridge room drafts.")
        mlink = await set_member_room_consent(session, member, allow)
        await session.commit()
        await session.refresh(mlink)
    return json(_serialize_member_link(mlink))


@bridge_api_bp.post("/me/pair-code")
@authenticated
async def create_my_pair_code(request: Request):
    body = parse_json_object(request)
    eco_id = _parse_eco_uuid(body.get("ecosystem_id"))
    async with request.app.ctx.db() as session:
        member = await caller_in(session, request, eco_id)
        if member is None or member.current_status != "active":
            raise ApiError(403, "Only active members of this ecosystem may generate a Bridge pairing code.")
        mlink, raw_code, expires_at = await mint_pair_code(session, member)
        await session.commit()
    return json(
        {
            "ecosystem_id": str(eco_id),
            "pair_code": raw_code,
            "room_actor_ref": mlink.room_actor_ref,
            "expires_at": expires_at.isoformat(),
        },
        status=201,
    )


# ---------------------------------------------------------------------------
# Author quarantined room-draft inbox
# ---------------------------------------------------------------------------


@bridge_api_bp.get("/me/drafts")
@authenticated
async def list_my_room_drafts(request: Request):
    uid = caller_user_id(request)
    async with request.app.ctx.db() as session:
        member_ids = list((await session.scalars(
            select(Member.id).where(Member.user_id == uid)
        )).all())
        if not member_ids:
            return json({"items": []})
        drafts = (await session.execute(
            select(Proposal)
            .where(
                Proposal.from_room.is_(True),
                Proposal.room_accepted_at.is_(None),
                Proposal.status == "draft",
                Proposal.proposer_member_id.in_(member_ids),
            )
            .order_by(Proposal.created_at.desc())
        )).scalars().all()
    return json({"items": [_serialize_draft(p) for p in drafts]})


@bridge_api_bp.post("/me/drafts/<proposal_id:uuid>/accept")
@authenticated
async def accept_my_room_draft(request: Request, proposal_id: uuid.UUID):
    body = parse_json_object(request)
    open_advice = bool(body.get("open_advice", False))

    async with request.app.ctx.db() as session:
        proposal = await session.get(Proposal, proposal_id)
        if proposal is None or not proposal.from_room or proposal.room_accepted_at is not None:
            raise ApiError(404, "Quarantined room draft not found.")
        caller = await caller_in(session, request, proposal.ecosystem_id)
        if not is_proposal_author(caller, proposal):
            raise ApiError(404, "Quarantined room draft not found.")
        if proposal.status != "draft":
            raise ApiError(409, f"Cannot accept room draft in status '{proposal.status}'.")

        # Allow author to refine structured fields before accepting
        for field in ("title", "proposed_change", "rationale", "affected_domain", "decision_type"):
            if isinstance(body.get(field), str) and body[field].strip():
                setattr(proposal, field, body[field].strip())
        if isinstance(body.get("act_policy"), dict):
            proposal.act_policy = normalize_act_policy(body["act_policy"])

        proposal.room_accepted_at = _utcnow()
        outcome = None
        if open_advice:
            try:
                outcome = await transition_proposal(session, proposal, to="advice", caller=caller)
            except TransitionRefused as refusal:
                await session.rollback()
                raise ApiError(refusal.status, refusal.message, refusal.extra) from None

        await session.commit()
        await session.refresh(proposal)

    payload = _serialize_draft(proposal)
    if outcome is not None:
        payload["auto_transitions"] = outcome.auto_transitions
    return json(payload)


@bridge_api_bp.delete("/me/drafts/<proposal_id:uuid>")
@authenticated
async def discard_my_room_draft(request: Request, proposal_id: uuid.UUID):
    async with request.app.ctx.db() as session:
        proposal = await session.get(Proposal, proposal_id)
        if proposal is None or not proposal.from_room or proposal.room_accepted_at is not None:
            raise ApiError(404, "Quarantined room draft not found.")
        caller = await caller_in(session, request, proposal.ecosystem_id)
        if not is_proposal_author(caller, proposal):
            raise ApiError(404, "Quarantined room draft not found.")
        if proposal.status != "draft":
            raise ApiError(409, f"Cannot withdraw room draft in status '{proposal.status}'.")

        proposal.status = "withdrawn"
        await enqueue_bridge_notice(
            session,
            ecosystem_id=proposal.ecosystem_id,
            event="withdrawn",
            event_key=f"withdrawn:proposal:{proposal.id}",
            payload=_proposal_notice_payload(proposal, "withdrawn"),
        )
        await session.commit()
    return json({"id": str(proposal_id), "status": "withdrawn"})


# ---------------------------------------------------------------------------
# Out-of-band human approval for staged MCP outbound posts
# ---------------------------------------------------------------------------


@bridge_api_bp.get("/me/pending-posts")
@authenticated
async def list_my_pending_bridge_posts(request: Request):
    uid = caller_user_id(request)
    now = _utcnow()
    async with request.app.ctx.db() as session:
        rows = (await session.execute(
            select(BridgeDraftConfirmation)
            .where(
                BridgeDraftConfirmation.user_id == uid,
                BridgeDraftConfirmation.status == "pending",
                BridgeDraftConfirmation.expires_at > now,
            )
            .order_by(BridgeDraftConfirmation.created_at.desc())
        )).scalars().all()
    return json({"items": [_serialize_confirmation(r) for r in rows]})


@bridge_api_bp.post("/me/pending-posts/<confirmation_id:uuid>/approve")
@authenticated
async def approve_my_pending_bridge_post(request: Request, confirmation_id: uuid.UUID):
    uid = caller_user_id(request)
    body = parse_json_object(request)
    reject = bool(body.get("reject", False))
    now = _utcnow()

    async with request.app.ctx.db() as session:
        conf = await session.scalar(
            select(BridgeDraftConfirmation)
            .where(
                BridgeDraftConfirmation.id == confirmation_id,
                BridgeDraftConfirmation.user_id == uid,
            )
            .with_for_update()
        )
        if conf is None:
            raise ApiError(404, "Pending bridge post not found.")
        if conf.status != "pending":
            raise ApiError(409, f"Bridge draft is already '{conf.status}'.")
        if conf.expires_at <= now:
            conf.status = "expired"
            await session.commit()
            raise ApiError(410, "This pending bridge post has expired.")

        if reject:
            conf.status = "rejected"
        else:
            conf.status = "approved"
            conf.approved_at = now
        await session.commit()
        await session.refresh(conf)

    return json(_serialize_confirmation(conf))


# ---------------------------------------------------------------------------
# Key/PIN-verified onboarding handoff claim
# ---------------------------------------------------------------------------


@bridge_api_bp.post("/onboarding/claim")
async def claim_bridge_onboarding(request: Request):
    uid = caller_user_id(request)
    if uid is None:
        raise ApiError(401, "Authentication required.")
    body = parse_json_object(request)
    raw_token = str_field(body, "token")
    key_did = str_field(body, "key_did") or None
    key_proof_signature = str_field(body, "key_proof_signature") or None
    pin = str_field(body, "pin") or None
    display_name = str_field(body, "display_name") or None
    async with request.app.ctx.db() as session:
        user = await session.get(User, uid)
        if user is None or user.disabled_at is not None:
            raise ApiError(401, "Authentication required.")
        result = await claim_onboarding_handoff(
            session,
            user=user,
            raw_token=raw_token,
            key_did=key_did,
            key_proof_signature=key_proof_signature,
            pin=pin,
            display_name=display_name,
        )
        await session.commit()
    return json(result)
