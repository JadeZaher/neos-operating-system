"""Machine-to-machine Bridge Rooms connector API (`/api/v1/rooms/*`).

Authenticates every request via constant-time `Authorization: Bearer <secret>`
against `EcosystemBridgeLink.inbound_token_hash` and scopes every query strictly
to `link.ecosystem_id`.
"""
from __future__ import annotations

import logging

from sanic import Blueprint, json
from sanic.request import Request

from neos_agent.api.helpers import parse_json_object, str_field
from neos_agent.services.bridge_link import (
    BridgeRefused,
    authenticate_bridge_link,
    export_ecosystem_agreements,
    export_ecosystem_teams,
    proposal_url,
    receive_room_proposal,
    redeem_pair_code,
)
from neos_agent.services.bridge_onboarding import handoff_url, mint_onboarding_handoff

logger = logging.getLogger(__name__)

rooms_api_bp = Blueprint("rooms_api", url_prefix="/api/v1/rooms")


def _refusal_response(err: BridgeRefused):
    return json({"error": err.reason, "code": err.code}, status=err.status)


@rooms_api_bp.post("/proposals")
async def post_room_proposal(request: Request):
    """POST /api/v1/rooms/proposals -- Receive a quarantined room draft proposal."""
    body = parse_json_object(request)
    async with request.app.ctx.db() as session:
        try:
            link = await authenticate_bridge_link(session, request.headers.get("authorization"))
            proposal, created = await receive_room_proposal(session, link, body)
            await session.commit()
        except BridgeRefused as err:
            await session.rollback()
            return _refusal_response(err)

    return json(
        {
            "proposal_id": str(proposal.id),
            "proposal_key": proposal.proposal_id,
            "ecosystem_id": str(proposal.ecosystem_id),
            "status": proposal.status,
            "quarantined": proposal.room_accepted_at is None,
            "created": created,
            "url": proposal_url(proposal),
        },
        status=201 if created else 200,
    )


@rooms_api_bp.get("/teams")
async def get_room_teams(request: Request):
    """GET /api/v1/rooms/teams -- Export ecosystem-scoped domains/teams and opted-in members (zero raw DIDs)."""
    async with request.app.ctx.db() as session:
        try:
            link = await authenticate_bridge_link(session, request.headers.get("authorization"))
            teams = await export_ecosystem_teams(session, link)
        except BridgeRefused as err:
            return _refusal_response(err)

    return json({"ecosystem_id": str(link.ecosystem_id), "teams": teams})


@rooms_api_bp.get("/agreements")
async def get_room_agreements(request: Request):
    """GET /api/v1/rooms/agreements -- Read-only canonical in-force agreements with version fingerprints."""
    async with request.app.ctx.db() as session:
        try:
            link = await authenticate_bridge_link(session, request.headers.get("authorization"))
            agreements = await export_ecosystem_agreements(session, link)
        except BridgeRefused as err:
            return _refusal_response(err)

    return json({"ecosystem_id": str(link.ecosystem_id), "agreements": agreements})


@rooms_api_bp.post("/onboarding-handoffs")
async def create_onboarding_handoff(request: Request):
    """POST /api/v1/rooms/onboarding-handoffs -- Mint a single-use, human-only, key/PIN-bound onboarding handoff."""
    body = parse_json_object(request)
    async with request.app.ctx.db() as session:
        try:
            link = await authenticate_bridge_link(session, request.headers.get("authorization"))
            handoff, raw_token = await mint_onboarding_handoff(session, link, body)
            await session.commit()
        except BridgeRefused as err:
            await session.rollback()
            return _refusal_response(err)

    return json(
        {
            "handoff_id": str(handoff.id),
            "ecosystem_id": str(handoff.ecosystem_id),
            "room_id": handoff.room_id,
            "token": raw_token,
            "url": handoff_url(raw_token),
            "human_only": handoff.human_only,
            "expires_at": handoff.expires_at.isoformat(),
        },
        status=201,
    )


@rooms_api_bp.post("/pair")
async def redeem_room_pair_code(request: Request):
    """POST /api/v1/rooms/pair -- Redeem a member's short-lived pairing code for a zero-PII `room_actor_ref`."""
    body = parse_json_object(request)
    pair_code = str_field(body, "pair_code")
    bridge_room_id = str_field(body, "bridge_room_id") or None
    async with request.app.ctx.db() as session:
        try:
            link = await authenticate_bridge_link(session, request.headers.get("authorization"))
            mlink = await redeem_pair_code(
                session,
                ecosystem_id=link.ecosystem_id,
                pair_code=pair_code,
                bridge_room_id=bridge_room_id,
            )
            await session.commit()
        except BridgeRefused as err:
            await session.rollback()
            return _refusal_response(err)

    return json(
        {
            "ecosystem_id": str(link.ecosystem_id),
            "room_actor_ref": mlink.room_actor_ref,
            "allow_room_drafts": mlink.allow_room_drafts_at is not None,
        }
    )
