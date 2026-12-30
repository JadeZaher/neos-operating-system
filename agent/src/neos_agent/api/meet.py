"""LiveKit meeting rooms, transcript persistence, ecosystem events, and audited A2A MCP governance.

Blueprint: meet_api_bp, url_prefix="/api/v1/meet"
"""
from __future__ import annotations

import hmac
import json as json_lib
import logging
import uuid
from datetime import timedelta

from sanic import Blueprint, json, raw
from sanic.request import Request
from sqlalchemy import func, select

from neos_agent.auth.middleware import verify_session_cookie
from neos_agent.config import get_settings
from neos_agent.db.models import (
    AppSetting,
    GovernanceEvent,
    MeetingActionDraft,
    MeetingSession,
    MeetingTranscriptSegment,
    Member,
)
from neos_agent.db.models._base import naive_utc_now
from neos_agent.services.engagement_events import source_event
from neos_agent.services.meet_mail import (
    render_event_ics_invite,
    resolve_meeting_url,
    send_event_ics_invite_emails,
    send_meeting_recap_emails,
)
from neos_agent.services.meet_mcp import (
    ALLOWED_MEETING_TOOLS,
    AUTO_LOG_TOOLS,
    CONFIRM_REQUIRED_TOOLS,
    classify_tool_tier,
    execute_a2a_governance_action,
)

from .helpers import parse_json_object, require_auth_user, str_field

logger = logging.getLogger(__name__)

meet_api_bp = Blueprint("meet_api", url_prefix="/api/v1/meet")


def _serialize_session(ms: MeetingSession) -> dict:
    return {
        "id": str(ms.id),
        "event_id": str(ms.event_id),
        "ecosystem_id": str(ms.ecosystem_id),
        "livekit_room_name": ms.livekit_room_name,
        "status": ms.status,
        "transcript_enabled": ms.transcript_enabled,
        "execution_mode": ms.execution_mode,
        "started_by_user_id": str(ms.started_by_user_id) if ms.started_by_user_id else None,
        "started_at": ms.started_at.isoformat() if ms.started_at else None,
        "ended_at": ms.ended_at.isoformat() if ms.ended_at else None,
    }


def _serialize_segment(seg: MeetingTranscriptSegment) -> dict:
    return {
        "id": str(seg.id),
        "meeting_session_id": str(seg.meeting_session_id),
        "sequence_num": seg.sequence_num,
        "user_id": str(seg.user_id) if seg.user_id else None,
        "member_id": str(seg.member_id) if seg.member_id else None,
        "speaker_name": seg.speaker_name,
        "text": seg.text,
        "started_ms": seg.started_ms,
        "ended_ms": seg.ended_ms,
        "created_at": seg.created_at.isoformat() if seg.created_at else None,
    }


def _serialize_draft(draft: MeetingActionDraft, *, viewer_user_id: uuid.UUID | None = None) -> dict:
    hide_result = (
        draft.mcp_tool_name == "node_operator_inspect_resource"
        and viewer_user_id is not None
        and viewer_user_id != draft.target_user_id
    )
    return {
        "id": str(draft.id),
        "meeting_session_id": str(draft.meeting_session_id),
        "ecosystem_id": str(draft.ecosystem_id),
        "target_user_id": str(draft.target_user_id),
        "target_member_id": str(draft.target_member_id) if draft.target_member_id else None,
        "tier": draft.tier,
        "mcp_tool_name": draft.mcp_tool_name,
        "mcp_arguments": draft.mcp_arguments,
        "summary": draft.summary,
        "source_segment_ids": draft.source_segment_ids,
        "status": draft.status,
        "result_payload": None if hide_result else draft.result_payload,
        "error_message": draft.error_message,
        "confirmed_by_user_id": str(draft.confirmed_by_user_id) if draft.confirmed_by_user_id else None,
        "executed_at": draft.executed_at.isoformat() if draft.executed_at else None,
        "created_at": draft.created_at.isoformat() if draft.created_at else None,
    }


def _extract_mcp_error(mcp_result: dict) -> str | None:
    if mcp_result.get("needs_confirmation"):
        return str(mcp_result["needs_confirmation"])
    for item in mcp_result.get("content") or []:
        if isinstance(item, dict) and item.get("text"):
            return str(item["text"])[:500]
        if isinstance(item, str) and item.strip():
            return item.strip()[:500]
    return "MCP tool execution failed"


def _verify_worker_auth(request: Request) -> bool:
    secret = (get_settings().NEOS_MEET_WORKER_SECRET or "").strip()
    if not secret:
        return False
    auth = request.headers.get("authorization") or ""
    if not auth.startswith("Bearer "):
        return False
    provided = auth[len("Bearer "):].strip()
    return hmac.compare_digest(provided, secret)


LIVEKIT_SETTING_KEY = "livekit_config"


async def _resolve_livekit_config(session) -> dict:
    """Resolve LiveKit URL/key/secret from AppSetting('livekit_config') with env fallback."""
    settings = get_settings()
    row = await session.scalar(select(AppSetting).where(AppSetting.key == LIVEKIT_SETTING_KEY))
    stored = row.value if (row and isinstance(row.value, dict)) else {}
    url = (stored.get("livekit_url") or settings.LIVEKIT_URL or "wss://neos-25pkcq7u.livekit.cloud").strip()
    api_key = (stored.get("api_key") or settings.LIVEKIT_API_KEY or "").strip()
    api_secret = (stored.get("api_secret") or settings.LIVEKIT_API_SECRET or "").strip()
    return {
        "livekit_url": url,
        "api_key": api_key,
        "api_secret": api_secret,
        "has_livekit_keys": bool(url and api_key and api_secret),
        "api_key_preview": f"{api_key[:4]}…{api_key[-4:]}" if len(api_key) >= 8 else ("configured" if api_key else ""),
    }


def _mint_livekit_jwt(
    *,
    room_name: str,
    user_id: uuid.UUID,
    display_name: str,
    metadata: dict,
    api_key: str,
    api_secret: str,
) -> str:
    if not api_key or not api_secret:
        raise RuntimeError("LIVEKIT_API_KEY and LIVEKIT_API_SECRET must be configured")

    from livekit.api import AccessToken, VideoGrants

    token = (
        AccessToken(api_key, api_secret)
        .with_identity(str(user_id))
        .with_name(display_name)
        .with_metadata(json_lib.dumps(metadata))
        .with_ttl(timedelta(hours=4))
        .with_grants(
            VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
    )
    return token.to_jwt()


@meet_api_bp.get("/.well-known/agent.json")
async def a2a_agent_card(request: Request):
    """GET /api/v1/meet/.well-known/agent.json -- A2A Agent Card for NEOS Meeting Governance."""
    return json(
        {
            "name": "neos-meeting-governance-agent",
            "description": (
                "Audited NEOS A2A governance agent. Receives live meeting governance tasks, "
                "enforces tiered confirmation (auto-log advice; 1-tap confirm proposals/consent/agreements/shares), "
                "executes via NEOS FastMCP under an audited NodeAdmin system user, and emits ecosystem notifications."
            ),
            "version": "1.0.0",
            "url": "/api/v1/meet/a2a",
            "capabilities": {
                "streaming": False,
                "pushNotifications": True,
                "stateTransitionHistory": True,
            },
            "authentication": {"schemes": ["Bearer"]},
            "skills": [
                {
                    "id": "tiered-governance-dispatch",
                    "name": "Tiered Governance MCP Dispatch",
                    "description": "Stage or execute allowlisted NEOS governance MCP tools with NodeAdmin audit trail.",
                    "autoLogTools": sorted(AUTO_LOG_TOOLS),
                    "confirmRequiredTools": sorted(CONFIRM_REQUIRED_TOOLS),
                }
            ],
        }
    )


@meet_api_bp.post("/a2a")
async def a2a_jsonrpc(request: Request):
    """POST /api/v1/meet/a2a -- A2A JSON-RPC 2.0 endpoint (`tasks/send`) for meeting governance."""
    if not _verify_worker_auth(request):
        return json({"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}}, status=401)

    body = parse_json_object(request)
    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    if method != "tasks/send":
        return json(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported method: {method}"}},
            status=400,
        )

    session_id_raw = params.get("meeting_session_id")
    tool_name = params.get("mcp_tool_name")
    target_user_raw = params.get("target_user_id")
    arguments = params.get("mcp_arguments")
    summary = (params.get("summary") or "").strip()[:500]
    source_segment_ids = params.get("source_segment_ids") or []
    correlation_id = params.get("task_id") or str(uuid.uuid4())

    if not session_id_raw or not tool_name or not target_user_raw or not isinstance(arguments, dict):
        return json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32602,
                    "message": "meeting_session_id, mcp_tool_name, target_user_id, and mcp_arguments are required",
                },
            },
            status=400,
        )

    if tool_name not in ALLOWED_MEETING_TOOLS:
        return json(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Disallowed tool: {tool_name}"}},
            status=400,
        )

    async with request.app.ctx.db() as session:
        draft, err_msg, err_status = await _stage_and_maybe_execute_draft(
            session,
            session_id=uuid.UUID(str(session_id_raw)),
            target_user_id=uuid.UUID(str(target_user_raw)),
            tool_name=tool_name,
            arguments=arguments,
            summary=summary or tool_name,
            source_segment_ids=source_segment_ids,
            correlation_id=str(correlation_id),
        )
        if err_msg:
            return json(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": err_msg}},
                status=err_status,
            )

        a2a_state = "completed" if draft.status == "executed" else "input-required" if draft.status == "pending" else "failed"
        return json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "id": str(correlation_id),
                    "status": {"state": a2a_state},
                    "draft": _serialize_draft(draft),
                },
            },
            status=200,
        )


async def _stage_and_maybe_execute_draft(
    session,
    *,
    session_id: uuid.UUID,
    target_user_id: uuid.UUID,
    tool_name: str,
    arguments: dict,
    summary: str,
    source_segment_ids: list,
    correlation_id: str | None = None,
):
    tier = classify_tool_tier(tool_name)
    ms = await session.get(MeetingSession, session_id)
    if ms is None:
        return None, "Meeting session not found", 404
    if ms.status != "live":
        return None, "Meeting session has already ended", 409

    # Enforce ecosystem_id scope match to prevent cross-ecosystem spoofing
    if "ecosystem_id" in arguments and str(arguments["ecosystem_id"]) != str(ms.ecosystem_id):
        return None, "Tool arguments ecosystem_id does not match this meeting's ecosystem", 403

    member = await session.scalar(
        select(Member).where(Member.user_id == target_user_id, Member.ecosystem_id == ms.ecosystem_id)
    )
    event = await session.get(GovernanceEvent, ms.event_id)
    is_onboarding_allowed = bool(event and event.is_join_event and tool_name == "join_ecosystem")
    if member is None and not is_onboarding_allowed:
        return None, "Speaker is not a member of this ecosystem", 403

    draft = MeetingActionDraft(
        id=uuid.uuid4(),
        meeting_session_id=ms.id,
        ecosystem_id=ms.ecosystem_id,
        target_user_id=target_user_id,
        target_member_id=member.id if member else None,
        tier=tier,
        mcp_tool_name=tool_name,
        mcp_arguments=arguments,
        summary=summary,
        source_segment_ids=source_segment_ids,
        status="pending",
    )
    session.add(draft)
    await session.flush()

    if ms.execution_mode == "tiered" and tier == "auto_log":
        await session.commit()
        try:
            mcp_result = await execute_a2a_governance_action(
                session,
                ecosystem_id=ms.ecosystem_id,
                draft_id=draft.id,
                on_behalf_of_user_id=target_user_id,
                on_behalf_of_auth_session_id=None,
                tool_name=tool_name,
                arguments=arguments,
                tier=tier,
                explicit_confirm=False,
                correlation_id=correlation_id,
            )
            draft.status = "failed" if mcp_result.get("is_error") else "executed"
            draft.result_payload = mcp_result
            if draft.status == "failed":
                draft.error_message = _extract_mcp_error(mcp_result)
            draft.executed_at = naive_utc_now()
            if draft.status == "executed":
                await source_event(
                    session,
                    draft,
                    kind="meeting_draft",
                    family="governance",
                    action="action_executed",
                    actor_user_id=target_user_id,
                )
        except Exception as exc:
            logger.warning("Tier-1 audited A2A auto-log failed for draft %s: %s", draft.id, exc)
            draft.status = "failed"
            draft.error_message = str(exc)
        await session.commit()
    else:
        await source_event(
            session,
            draft,
            kind="meeting_draft",
            family="governance",
            action="draft_staged",
            actor_user_id=target_user_id,
        )
        await session.commit()

    return draft, None, 200


@meet_api_bp.get("/live-config")
async def get_live_config(request: Request):
    """GET /api/v1/meet/live-config -- LiveKit environment status + live ecosystem meetings for header panel."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        lk = await _resolve_livekit_config(session)
        eco_ids = list(
            (
                await session.scalars(
                    select(Member.ecosystem_id).where(Member.user_id == user.id)
                )
            ).all()
        )
        can_configure = bool(
            await session.scalar(
                select(Member.id).where(
                    Member.user_id == user.id,
                    Member.role.in_(("admin", "owner")),
                )
            )
        )
        live_rows = []
        if eco_ids:
            rows = (
                await session.execute(
                    select(MeetingSession, GovernanceEvent)
                    .join(GovernanceEvent, GovernanceEvent.id == MeetingSession.event_id)
                    .where(
                        MeetingSession.ecosystem_id.in_(eco_ids),
                        MeetingSession.status == "live",
                    )
                    .order_by(MeetingSession.started_at.desc())
                )
            ).all()
            for ms, ev in rows:
                live_rows.append(
                    {
                        "session_id": str(ms.id),
                        "event_id": str(ev.id),
                        "title": ev.title,
                        "ecosystem_id": str(ms.ecosystem_id),
                        "livekit_room_name": ms.livekit_room_name,
                        "started_at": ms.started_at.isoformat() if ms.started_at else None,
                    }
                )

    return json(
        {
            "livekit_url": lk["livekit_url"],
            "has_livekit_keys": lk["has_livekit_keys"],
            "api_key_preview": lk["api_key_preview"],
            "can_configure": can_configure,
            "media_mode": "livekit" if lk["has_livekit_keys"] else "workspace_only",
            "provider": "livekit",
            "active_sessions": live_rows,
        }
    )


@meet_api_bp.put("/live-config")
async def update_live_config(request: Request):
    """PUT /api/v1/meet/live-config -- Save LiveKit URL, API Key, and API Secret (admin only)."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    livekit_url = (str_field(body, "livekit_url") or "").strip()
    api_key = (str_field(body, "api_key") or "").strip()
    api_secret = (str_field(body, "api_secret") or "").strip()

    if livekit_url and not (livekit_url.startswith("wss://") or livekit_url.startswith("ws://")):
        return json({"error": "livekit_url must start with wss:// or ws://"}, status=400)

    async with request.app.ctx.db() as session:
        from neos_agent.services.node_admin import is_node_admin

        is_admin = await is_node_admin(session, user.id) or bool(
            await session.scalar(
                select(Member.id).where(
                    Member.user_id == user.id,
                    Member.role.in_(("admin", "owner")),
                )
            )
        )
        if not is_admin:
            return json({"error": "Admin access required to configure LiveKit credentials"}, status=403)

        row = await session.scalar(select(AppSetting).where(AppSetting.key == LIVEKIT_SETTING_KEY))
        existing = dict(row.value) if (row and isinstance(row.value, dict)) else {}
        if livekit_url:
            existing["livekit_url"] = livekit_url
        if api_key:
            existing["api_key"] = api_key
        if api_secret:
            existing["api_secret"] = api_secret

        if row is None:
            session.add(AppSetting(id=uuid.uuid4(), key=LIVEKIT_SETTING_KEY, value=existing))
        else:
            row.value = existing
        await session.commit()

        lk = await _resolve_livekit_config(session)
        return json(
            {
                "livekit_url": lk["livekit_url"],
                "has_livekit_keys": lk["has_livekit_keys"],
                "api_key_preview": lk["api_key_preview"],
                "media_mode": "livekit" if lk["has_livekit_keys"] else "workspace_only",
            }
        )


@meet_api_bp.get("/events/<event_id:uuid>/invite.ics")
async def download_event_ics_invite(request: Request, event_id: uuid.UUID):
    """GET /api/v1/meet/events/:event_id/invite.ics -- Download acceptable RFC 5545 .ics calendar invite."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        event = await session.get(GovernanceEvent, event_id)
        if event is None:
            return json({"error": "Governance event not found"}, status=404)
        member = await session.scalar(
            select(Member).where(Member.user_id == user.id, Member.ecosystem_id == event.ecosystem_id)
        )
        if member is None and not event.is_join_event:
            return json({"error": "Ecosystem membership required"}, status=403)

        origin = f"{request.scheme}://{request.host}" if request.host else ""
        meeting_url = resolve_meeting_url(event.id, request_origin=origin)
        settings = get_settings()
        ics_body = render_event_ics_invite(
            event,
            meeting_url=meeting_url,
            organizer_email=settings.RESEND_FROM or "noreply@neos.governance",
        )

    return raw(
        ics_body.encode("utf-8"),
        status=200,
        content_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="neos-meeting-{str(event.id)[:8]}.ics"',
        },
    )


@meet_api_bp.post("/events/<event_id:uuid>/send-invite")
async def email_event_ics_invite(request: Request, event_id: uuid.UUID):
    """POST /api/v1/meet/events/:event_id/send-invite -- Email .ics invite with LiveKit link to attendees."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        event = await session.get(GovernanceEvent, event_id)
        if event is None:
            return json({"error": "Governance event not found"}, status=404)
        member = await session.scalar(
            select(Member).where(Member.user_id == user.id, Member.ecosystem_id == event.ecosystem_id)
        )
        if member is None and not event.is_join_event:
            return json({"error": "Ecosystem membership required"}, status=403)

        from neos_agent.db.models import EventRsvp

        if member is None:
            recipients = {user.id}
        else:
            rsvp_uids = list(
                (
                    await session.scalars(
                        select(EventRsvp.user_id).where(
                            EventRsvp.event_id == event.id,
                            EventRsvp.status.in_(("going", "maybe")),
                        )
                    )
                ).all()
            )
            recipients = set(rsvp_uids) | {user.id}
        origin = f"{request.scheme}://{request.host}" if request.host else ""
        meeting_url = resolve_meeting_url(event.id, request_origin=origin)
        delivery = await send_event_ics_invite_emails(
            session,
            event,
            recipient_user_ids=recipients,
            meeting_url=meeting_url,
        )
        safe_delivery = {k: v for k, v in delivery.items() if k != "recipients"}
        return json({"invite": safe_delivery, "meeting_url": meeting_url})


@meet_api_bp.post("/events/<event_id:uuid>/join")
async def join_event_meeting(request: Request, event_id: uuid.UUID):
    """POST /api/v1/meet/events/:event_id/join -- Mint LiveKit room JWT and emit meeting.started."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    transcript_opt_in = body.get("transcript_enabled")

    async with request.app.ctx.db() as session:
        event = await session.get(GovernanceEvent, event_id)
        if event is None:
            return json({"error": "Governance event not found"}, status=404)

        member = await session.scalar(
            select(Member).where(
                Member.user_id == user.id,
                Member.ecosystem_id == event.ecosystem_id,
            )
        )
        if member is None and not event.is_join_event:
            return json({"error": "Ecosystem membership required to join this meeting"}, status=403)

        ms = await session.scalar(
            select(MeetingSession).where(
                MeetingSession.event_id == event.id,
                MeetingSession.status == "live",
            )
        )
        if ms is None:
            room_name = f"neos-{str(event.ecosystem_id)[:8]}-{str(event.id)[:8]}-{uuid.uuid4().hex[:6]}"
            ms = MeetingSession(
                id=uuid.uuid4(),
                event_id=event.id,
                ecosystem_id=event.ecosystem_id,
                livekit_room_name=room_name,
                status="live",
                transcript_enabled=bool(transcript_opt_in) if isinstance(transcript_opt_in, bool) else True,
                execution_mode="tiered",
                started_by_user_id=user.id,
            )
            session.add(ms)
            await session.flush()
            # Notify ecosystem subscribers, inbox, push/email/SMS, and outbound webhooks
            await source_event(
                session,
                ms,
                kind="meeting",
                family="governance",
                action="started",
                actor_user_id=user.id,
            )
            await session.commit()

        lk = await _resolve_livekit_config(session)
        display_name = getattr(member, "display_name", None) or getattr(user, "display_name", None) or getattr(user, "username", None) or str(user.id)
        metadata = {
            "neos_user_id": str(user.id),
            "member_id": str(member.id) if member else None,
            "is_onboarding_guest": member is None,
            "is_join_event": bool(event.is_join_event),
            "ecosystem_id": str(event.ecosystem_id),
            "event_id": str(event.id),
            "meeting_session_id": str(ms.id),
            "linked_record_kind": event.linked_record_kind,
            "linked_record_id": str(event.linked_record_id) if event.linked_record_id else None,
        }
        media_mode = "livekit"
        room_jwt: str | None = None
        if lk["has_livekit_keys"]:
            try:
                room_jwt = _mint_livekit_jwt(
                    room_name=ms.livekit_room_name,
                    user_id=user.id,
                    display_name=display_name,
                    metadata=metadata,
                    api_key=lk["api_key"],
                    api_secret=lk["api_secret"],
                )
            except Exception as exc:
                logger.warning("LiveKit JWT minting unavailable; falling back to workspace_only: %s", exc)
                media_mode = "workspace_only"
        else:
            media_mode = "workspace_only"

        return json(
            {
                "livekit_url": lk["livekit_url"],
                "token": room_jwt,
                "media_mode": media_mode,
                "event": {
                    "id": str(event.id),
                    "title": event.title,
                    "description": event.description,
                    "ecosystem_id": str(event.ecosystem_id),
                    "event_type": event.event_type,
                    "is_join_event": bool(event.is_join_event),
                    "is_onboarding_guest": member is None,
                    "start_at": event.start_at.isoformat() if event.start_at else None,
                    "end_at": event.end_at.isoformat() if event.end_at else None,
                    "linked_record_kind": event.linked_record_kind,
                    "linked_record_id": str(event.linked_record_id) if event.linked_record_id else None,
                },
                "session": _serialize_session(ms),
            },
            status=200,
        )


@meet_api_bp.get("/sessions/<session_id:uuid>")
async def get_meeting_session(request: Request, session_id: uuid.UUID):
    """GET /api/v1/meet/sessions/:session_id -- Fetch session, transcript segments, and action drafts."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        ms = await session.get(MeetingSession, session_id)
        if ms is None:
            return json({"error": "Meeting session not found"}, status=404)

        member = await session.scalar(
            select(Member).where(Member.user_id == user.id, Member.ecosystem_id == ms.ecosystem_id)
        )
        event = await session.get(GovernanceEvent, ms.event_id)
        if member is None and not (event and event.is_join_event):
            return json({"error": "Ecosystem membership required"}, status=403)

        seg_rows = (
            await session.execute(
                select(MeetingTranscriptSegment)
                .where(MeetingTranscriptSegment.meeting_session_id == ms.id)
                .order_by(MeetingTranscriptSegment.sequence_num.asc())
            )
        ).scalars().all()

        draft_rows = (
            await session.execute(
                select(MeetingActionDraft)
                .where(MeetingActionDraft.meeting_session_id == ms.id)
                .order_by(MeetingActionDraft.created_at.desc())
            )
        ).scalars().all()

        visible_drafts = [d for d in draft_rows if member is not None or d.target_user_id == user.id]
        return json(
            {
                "session": _serialize_session(ms),
                "segments": [_serialize_segment(s) for s in seg_rows],
                "drafts": [_serialize_draft(d, viewer_user_id=user.id) for d in visible_drafts],
            }
        )


@meet_api_bp.patch("/sessions/<session_id:uuid>")
async def update_meeting_session(request: Request, session_id: uuid.UUID):
    """PATCH /api/v1/meet/sessions/:session_id -- Toggle transcript opt-in or end session."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    async with request.app.ctx.db() as session:
        ms = await session.get(MeetingSession, session_id)
        if ms is None:
            return json({"error": "Meeting session not found"}, status=404)

        member = await session.scalar(
            select(Member).where(Member.user_id == user.id, Member.ecosystem_id == ms.ecosystem_id)
        )
        if member is None:
            return json({"error": "Ecosystem membership required to manage meeting settings"}, status=403)
        from neos_agent.api.policy import can_administer_ecosystem

        if ms.started_by_user_id != user.id and not can_administer_ecosystem(member, ms.ecosystem_id):
            return json({"error": "Meeting host or ecosystem steward required"}, status=403)

        if isinstance(body.get("transcript_enabled"), bool):
            ms.transcript_enabled = body["transcript_enabled"]

        recap_email = None
        if body.get("status") == "ended" and ms.status != "ended":
            ms.status = "ended"
            ms.ended_at = naive_utc_now()
            await source_event(
                session,
                ms,
                kind="meeting",
                family="events" if False else "governance",
                action="ended",
                actor_user_id=user.id,
            )
            await session.commit()
            origin = f"{request.scheme}://{request.host}" if request.host else ""
            recap_email = await send_meeting_recap_emails(
                session,
                ms,
                meeting_url=resolve_meeting_url(ms.event_id, request_origin=origin),
            )
        else:
            await session.commit()
        return json({"session": _serialize_session(ms), "recap_email": recap_email})


@meet_api_bp.post("/sessions/<session_id:uuid>/segments")
async def append_member_segment(request: Request, session_id: uuid.UUID):
    """POST /api/v1/meet/sessions/:session_id/segments -- Authenticated member adds a live transcript note."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    text_val = (str_field(body, "text") or "").strip()
    if not text_val:
        return json({"error": "text is required"}, status=400)

    async with request.app.ctx.db() as session:
        ms = await session.get(MeetingSession, session_id)
        if ms is None:
            return json({"error": "Meeting session not found"}, status=404)
        member = await session.scalar(
            select(Member).where(Member.user_id == user.id, Member.ecosystem_id == ms.ecosystem_id)
        )
        event = await session.get(GovernanceEvent, ms.event_id)
        if member is None and not (event and event.is_join_event):
            return json({"error": "Ecosystem membership required"}, status=403)
        if ms.status != "live":
            return json({"error": "Meeting session has already ended"}, status=409)
        if not ms.transcript_enabled:
            return json({"persisted": False, "reason": "transcript_disabled"}, status=200)

        max_seq = await session.scalar(
            select(func.coalesce(func.max(MeetingTranscriptSegment.sequence_num), 0)).where(
                MeetingTranscriptSegment.meeting_session_id == ms.id
            )
        )
        speaker_name = getattr(member, "display_name", None) or getattr(user, "display_name", None) or getattr(user, "username", None) or str(user.id)
        seg = MeetingTranscriptSegment(
            id=uuid.uuid4(),
            meeting_session_id=ms.id,
            sequence_num=int(max_seq or 0) + 1,
            user_id=user.id,
            member_id=member.id if member else None,
            speaker_name=speaker_name[:200],
            text=text_val,
        )
        session.add(seg)
        await session.commit()
        return json({"persisted": True, "segment": _serialize_segment(seg)}, status=201)


@meet_api_bp.post("/sessions/<session_id:uuid>/drafts")
async def stage_member_draft(request: Request, session_id: uuid.UUID):
    """POST /api/v1/meet/sessions/:session_id/drafts -- Authenticated member stages a tiered governance draft."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    tool_name = str_field(body, "mcp_tool_name")
    summary = (str_field(body, "summary") or "").strip()[:500]
    arguments = body.get("mcp_arguments")
    source_segment_ids = body.get("source_segment_ids") or []

    if not tool_name or not isinstance(arguments, dict):
        return json({"error": "mcp_tool_name and mcp_arguments are required"}, status=400)

    try:
        classify_tool_tier(tool_name)
    except ValueError as exc:
        return json({"error": str(exc)}, status=400)

    async with request.app.ctx.db() as session:
        draft, err_msg, err_status = await _stage_and_maybe_execute_draft(
            session,
            session_id=session_id,
            target_user_id=user.id,
            tool_name=tool_name,
            arguments=arguments,
            summary=summary or tool_name,
            source_segment_ids=source_segment_ids,
        )
        if err_msg:
            return json({"error": err_msg}, status=err_status)
        return json({"draft": _serialize_draft(draft)}, status=201)


@meet_api_bp.post("/sessions/<session_id:uuid>/voice-command")
async def handle_voice_command(request: Request, session_id: uuid.UUID):
    """POST /api/v1/meet/sessions/:session_id/voice-command -- Drive the NEOS agent by voice.

    1. Persists the speaker-attributed transcript segment (when transcript_enabled=True).
    2. Parses governance, domain, onboarding, or NodeAdmin operator intents (fast-path + LiteLLM).
    3. Stages Tier 2 actions for 1-tap Confirm or auto-runs Tier 1 read/advice via audited A2A/MCP.
    4. Returns a concise spoken confirmation (`agent_reply`) for optional TTS feedback.
    """
    from neos_agent.services.meet_voice import parse_voice_utterance

    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    text_val = (str_field(body, "text") or "").strip()
    if not text_val:
        return json({"error": "text is required"}, status=400)

    async with request.app.ctx.db() as session:
        ms = await session.get(MeetingSession, session_id)
        if ms is None:
            return json({"error": "Meeting session not found"}, status=404)
        if ms.status != "live":
            return json({"error": "Meeting session has already ended"}, status=409)
        event = await session.get(GovernanceEvent, ms.event_id)
        member = await session.scalar(
            select(Member).where(Member.user_id == user.id, Member.ecosystem_id == ms.ecosystem_id)
        )
        if member is None and not (event and event.is_join_event):
            return json({"error": "Ecosystem membership required"}, status=403)

        speaker_name = (
            getattr(member, "display_name", None)
            or getattr(user, "display_name", None)
            or getattr(user, "username", None)
            or str(user.id)
        )

        seg_data = None
        seg_ids: list[str] = []
        if ms.transcript_enabled:
            max_seq = await session.scalar(
                select(func.coalesce(func.max(MeetingTranscriptSegment.sequence_num), 0)).where(
                    MeetingTranscriptSegment.meeting_session_id == ms.id
                )
            )
            seg = MeetingTranscriptSegment(
                id=uuid.uuid4(),
                meeting_session_id=ms.id,
                sequence_num=int(max_seq or 0) + 1,
                user_id=user.id,
                member_id=member.id if member else None,
                speaker_name=speaker_name[:200],
                text=text_val,
            )
            session.add(seg)
            await session.commit()
            seg_data = _serialize_segment(seg)
            seg_ids = [str(seg.id)]

        recent_rows = (
            await session.scalars(
                select(MeetingTranscriptSegment)
                .where(MeetingTranscriptSegment.meeting_session_id == ms.id)
                .order_by(MeetingTranscriptSegment.sequence_num.desc())
                .limit(6)
            )
        ).all()
        recent_context = [f"{r.speaker_name}: {r.text}" for r in reversed(recent_rows)]

        speaker_ctx = {
            "neos_user_id": str(user.id),
            "member_id": str(member.id) if member else None,
            "ecosystem_id": str(ms.ecosystem_id),
            "meeting_session_id": str(ms.id),
            "linked_record_kind": event.linked_record_kind if event else None,
            "linked_record_id": str(event.linked_record_id) if (event and event.linked_record_id) else None,
            "speaker_name": speaker_name,
        }
        actions = await parse_voice_utterance(
            text=text_val,
            speaker=speaker_ctx,
            recent_context=recent_context,
        )

        staged_drafts: list[dict] = []
        for action in actions:
            tool_name = action.get("mcp_tool_name")
            arguments = action.get("mcp_arguments")
            if not tool_name or not isinstance(arguments, dict):
                continue
            try:
                classify_tool_tier(tool_name)
            except ValueError:
                continue
            draft, err_msg, _ = await _stage_and_maybe_execute_draft(
                session,
                session_id=ms.id,
                target_user_id=user.id,
                tool_name=tool_name,
                arguments=arguments,
                summary=str(action.get("summary") or tool_name)[:500],
                source_segment_ids=seg_ids,
            )
            if draft is not None and not err_msg:
                staged_drafts.append(_serialize_draft(draft))

        if staged_drafts:
            first = staged_drafts[0]
            if first["status"] == "executed":
                agent_reply = f"Done — {first['summary']}."
            elif first["status"] == "failed":
                agent_reply = f"Could not execute {first['summary']}: {first.get('error_message') or 'permission or gate check failed'}."
            else:
                agent_reply = f"Staged {first['summary']}. Tap Confirm to execute."
        else:
            agent_reply = "Logged to transcript." if seg_data else "Heard."

        return json(
            {
                "segment": seg_data,
                "drafts": staged_drafts,
                "agent_reply": agent_reply,
            },
            status=200,
        )


@meet_api_bp.post("/drafts/<draft_id:uuid>/confirm")
async def confirm_meeting_draft(request: Request, draft_id: uuid.UUID):
    """POST /api/v1/meet/drafts/:draft_id/confirm -- Speaker 1-tap confirms and executes audited A2A MCP action."""
    user, err = require_auth_user(request)
    if err:
        return err

    cookie = request.cookies.get("neos_session")
    sid = verify_session_cookie(cookie, get_settings().SESSION_SECRET) if cookie else None
    auth_session_id = uuid.UUID(sid) if sid else None

    async with request.app.ctx.db() as session:
        draft = await session.get(MeetingActionDraft, draft_id)
        if draft is None:
            return json({"error": "Action draft not found"}, status=404)
        if draft.target_user_id != user.id:
            return json({"error": "Only the attributed speaker may confirm this action"}, status=403)
        if draft.status != "pending":
            return json({"error": f"Draft is already {draft.status}"}, status=409)

        try:
            mcp_result = await execute_a2a_governance_action(
                session,
                ecosystem_id=draft.ecosystem_id,
                draft_id=draft.id,
                on_behalf_of_user_id=user.id,
                on_behalf_of_auth_session_id=auth_session_id,
                tool_name=draft.mcp_tool_name,
                arguments=draft.mcp_arguments,
                tier=draft.tier,
                explicit_confirm=True,
            )
            draft.status = "failed" if mcp_result.get("is_error") else "executed"
            draft.result_payload = mcp_result
            if draft.status == "failed":
                draft.error_message = _extract_mcp_error(mcp_result)
            draft.confirmed_by_user_id = user.id
            draft.executed_at = naive_utc_now()
            if draft.status == "executed":
                await source_event(
                    session,
                    draft,
                    kind="meeting_draft",
                    family="governance",
                    action="action_executed",
                    actor_user_id=user.id,
                )
        except Exception as exc:
            logger.exception("Failed executing confirmed A2A meeting draft %s", draft_id)
            draft.status = "failed"
            draft.error_message = str(exc)

        await session.commit()
        return json({"draft": _serialize_draft(draft)}, status=200 if draft.status == "executed" else 502)


@meet_api_bp.post("/drafts/<draft_id:uuid>/dismiss")
async def dismiss_meeting_draft(request: Request, draft_id: uuid.UUID):
    """POST /api/v1/meet/drafts/:draft_id/dismiss -- Speaker dismisses an AI-staged draft."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        draft = await session.get(MeetingActionDraft, draft_id)
        if draft is None:
            return json({"error": "Action draft not found"}, status=404)
        if draft.target_user_id != user.id:
            return json({"error": "Only the attributed speaker may dismiss this action"}, status=403)
        if draft.status != "pending":
            return json({"error": f"Draft is already {draft.status}"}, status=409)

        draft.status = "dismissed"
        await session.commit()
        return json({"draft": _serialize_draft(draft)})


@meet_api_bp.post("/internal/sessions/<session_id:uuid>/segments")
async def internal_append_segment(request: Request, session_id: uuid.UUID):
    """Worker-only endpoint: persist a speaker-attributed transcript segment when opt-in is enabled."""
    if not _verify_worker_auth(request):
        return json({"error": "Unauthorized worker"}, status=401)

    body = parse_json_object(request)
    text_val = (str_field(body, "text") or "").strip()
    if not text_val:
        return json({"error": "text is required"}, status=400)

    async with request.app.ctx.db() as session:
        ms = await session.get(MeetingSession, session_id)
        if ms is None:
            return json({"error": "Meeting session not found"}, status=404)
        if ms.status != "live":
            return json({"error": "Meeting session has already ended"}, status=409)
        if not ms.transcript_enabled:
            return json({"persisted": False, "reason": "transcript_disabled"}, status=200)

        max_seq = await session.scalar(
            select(func.coalesce(func.max(MeetingTranscriptSegment.sequence_num), 0)).where(
                MeetingTranscriptSegment.meeting_session_id == ms.id
            )
        )
        raw_uid = str_field(body, "user_id")
        raw_mid = str_field(body, "member_id")
        seg = MeetingTranscriptSegment(
            id=uuid.uuid4(),
            meeting_session_id=ms.id,
            sequence_num=int(max_seq or 0) + 1,
            user_id=uuid.UUID(raw_uid) if raw_uid else None,
            member_id=uuid.UUID(raw_mid) if raw_mid else None,
            speaker_name=(str_field(body, "speaker_name") or "Participant")[:200],
            text=text_val,
            started_ms=body.get("started_ms"),
            ended_ms=body.get("ended_ms"),
        )
        session.add(seg)
        await session.commit()
        return json({"persisted": True, "segment": _serialize_segment(seg)}, status=201)


@meet_api_bp.post("/internal/sessions/<session_id:uuid>/drafts")
async def internal_stage_draft(request: Request, session_id: uuid.UUID):
    """Worker-only endpoint: stage an AI-extracted MCP action (auto-logs Tier 1 via audited A2A)."""
    if not _verify_worker_auth(request):
        return json({"error": "Unauthorized worker"}, status=401)

    body = parse_json_object(request)
    tool_name = str_field(body, "mcp_tool_name")
    raw_uid = str_field(body, "target_user_id")
    summary = (str_field(body, "summary") or "").strip()[:500]
    arguments = body.get("mcp_arguments")
    source_segment_ids = body.get("source_segment_ids") or []

    if not tool_name or not raw_uid or not isinstance(arguments, dict):
        return json({"error": "mcp_tool_name, target_user_id, and mcp_arguments are required"}, status=400)

    try:
        classify_tool_tier(tool_name)
    except ValueError as exc:
        return json({"error": str(exc)}, status=400)

    async with request.app.ctx.db() as session:
        draft, err_msg, err_status = await _stage_and_maybe_execute_draft(
            session,
            session_id=session_id,
            target_user_id=uuid.UUID(raw_uid),
            tool_name=tool_name,
            arguments=arguments,
            summary=summary or tool_name,
            source_segment_ids=source_segment_ids,
        )
        if err_msg:
            return json({"error": err_msg}, status=err_status)
        return json({"draft": _serialize_draft(draft)}, status=201)

