"""Governance Calendar, External iCal Feed, Event Alerts, Join Events, and Automation Rules API."""
from __future__ import annotations

import datetime as _dt
from typing import Any
import uuid

from sanic import Blueprint, Request, json, text
from sqlalchemy import select

from neos_agent.api.errors import ApiError
from neos_agent.api.guards import caller_in
from neos_agent.api.helpers import parse_json_object, require_auth_user, str_field
from neos_agent.api.policy import can_administer_ecosystem, is_active_member_in
from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import (
    Agreement,
    AutomationRule,
    CalendarFeedToken,
    Ecosystem,
    EventAlert,
    EventRsvp,
    GovernanceEvent,
    GovernanceHealthAudit,
    Member,
    Proposal,
    QuizAssignment,
)
from neos_agent.services import dates as _dates
from neos_agent.services.automations import (
    ALERT_CHANNELS,
    ALERT_SOURCE_KINDS,
    AUTOMATION_ACTIONS,
    AUTOMATION_SCOPES,
    AUTOMATION_TRIGGERS,
    preview_automation_rule,
    serialize_alert,
    serialize_rule,
)
from neos_agent.services.calendar import (
    EVENT_STATUSES,
    EVENT_TYPES,
    EVENT_VISIBILITIES,
    JOIN_STAGES,
    RSVP_STATUSES,
    generate_feed_token,
    list_calendar_items,
    list_ecosystem_join_events,
    render_ical_feed,
    resolve_feed_token,
    serialize_event,
)

calendar_api_bp = Blueprint("calendar_api", url_prefix="/api/v1/calendar")
automations_api_bp = Blueprint("automations_api", url_prefix="/api/v1/automations")


async def _validate_rule_action_config(
    db,
    user_id: uuid.UUID,
    scope: str,
    ecosystem_id: uuid.UUID | None,
    action_type: str,
    action_config: dict[str, Any],
) -> None:
    if action_type != "outbound_webhook":
        return
    raw_id = action_config.get("webhook_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ApiError(400, "'action_config.webhook_id' is required for outbound_webhook rules")
    try:
        webhook_uuid = uuid.UUID(raw_id.strip())
    except ValueError:
        raise ApiError(400, "Invalid action_config.webhook_id") from None

    from neos_agent.db.models.webhooks import OutboundWebhook

    hook = await db.scalar(
        select(OutboundWebhook).where(
            OutboundWebhook.id == webhook_uuid,
            OutboundWebhook.owner_user_id == user_id,
            OutboundWebhook.scope == scope,
        )
    )
    if hook is None or (scope == "ecosystem" and hook.ecosystem_id != ecosystem_id):
        raise ApiError(400, "Selected webhook does not match this rule's owner and scope")
    action_config["webhook_id"] = str(webhook_uuid)


def _parse_iso_dt(value: str | None, field: str) -> _dt.datetime:
    if not value or not isinstance(value, str):
        raise ApiError(400, f"'{field}' is required (ISO-8601 datetime)")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(400, f"Invalid '{field}' datetime format") from None
    return _dates.naive_utc(parsed)


def _optional_uuid_field(body: dict[str, Any], key: str) -> uuid.UUID | None:
    """Parse an optional UUID field (`None`/"" -> None; non-string or invalid -> 400)."""
    raw = body.get(key)
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ApiError(400, f"Invalid {key}")
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ApiError(400, f"Invalid {key}") from None


def _public_base_url(request: Request) -> str:
    settings = getattr(request.app.ctx, "settings", None)
    return str(
        getattr(settings, "ENGAGEMENT_PUBLIC_URL", None)
        or getattr(settings, "FRONTEND_URL", None)
        or ""
    ).rstrip("/")


def _api_base_url(request: Request) -> str:
    settings = getattr(request.app.ctx, "settings", None)
    configured = getattr(settings, "ENGAGEMENT_API_PUBLIC_URL", None)
    if configured:
        return str(configured).rstrip("/")
    return f"{request.scheme}://{request.host}"


# ---------------------------------------------------------------------------
# Unified Calendar Items & Events
# ---------------------------------------------------------------------------

@calendar_api_bp.get("/items")
async def get_calendar_items(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    now = _dates.utc_now()
    start_raw = request.args.get("start")
    end_raw = request.args.get("end")
    start = _parse_iso_dt(start_raw, "start") if start_raw else (now - _dt.timedelta(days=14))
    end = _parse_iso_dt(end_raw, "end") if end_raw else (now + _dt.timedelta(days=90))
    if end < start:
        raise ApiError(400, "'end' must be on or after 'start'")

    eco_param = request.args.get("ecosystem_id")
    eco_ids = None
    if eco_param:
        try:
            eco_ids = [uuid.UUID(eco_param)]
        except ValueError:
            raise ApiError(400, "Invalid ecosystem_id") from None

    include_events = request.args.get("include_events", "true").lower() != "false"
    include_commitments = request.args.get("include_commitments", "true").lower() != "false"

    async with request.app.ctx.db() as db:
        items = await list_calendar_items(
            db,
            user_id=user.id,
            start=start,
            end=end,
            ecosystem_ids=eco_ids,
            include_events=include_events,
            include_commitments=include_commitments,
        )
    return json({"items": items, "start": start.isoformat() + "Z", "end": end.isoformat() + "Z"})


@calendar_api_bp.post("/events")
async def create_governance_event(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    title = str_field(body, "title")
    if not title or len(title) > 255:
        raise ApiError(400, "'title' is required (1-255 characters)")

    raw_eco = str_field(body, "ecosystem_id")
    try:
        ecosystem_id = uuid.UUID(raw_eco)
    except ValueError:
        raise ApiError(400, "Valid 'ecosystem_id' is required") from None

    start_at = _parse_iso_dt(body.get("start_at"), "start_at")
    end_raw = body.get("end_at")
    end_at = _parse_iso_dt(end_raw, "end_at") if end_raw else (start_at + _dt.timedelta(hours=1))
    if end_at <= start_at:
        raise ApiError(400, "'end_at' must be after 'start_at'")

    event_type = (str_field(body, "event_type") or "community_call").lower()
    if event_type not in EVENT_TYPES:
        raise ApiError(400, f"Unsupported event_type: {event_type}")

    visibility = (str_field(body, "visibility") or "ecosystem").lower()
    if visibility not in EVENT_VISIBILITIES:
        raise ApiError(400, f"Unsupported visibility: {visibility}")

    is_join_event = bool(body.get("is_join_event", False))
    join_stage = (str_field(body, "join_stage") or "optional").lower()
    if join_stage not in JOIN_STAGES:
        raise ApiError(400, f"Unsupported join_stage: {join_stage}")

    domain_id = _optional_uuid_field(body, "domain_id")
    linked_record_id = _optional_uuid_field(body, "linked_record_id")
    description = str_field(body, "description") or None
    timezone_val = (str_field(body, "timezone") or "UTC")[:80]
    location = str_field(body, "location")[:255] or None
    meeting_url = str_field(body, "meeting_url")[:500] or None
    linked_record_kind = str_field(body, "linked_record_kind")[:30] or None

    async with request.app.ctx.db() as db:
        caller = await caller_in(db, request, ecosystem_id)
        if not is_active_member_in(caller, ecosystem_id):
            raise ApiError(403, "Only active members of this ecosystem can schedule governance events")
        if is_join_event and not can_administer_ecosystem(caller, ecosystem_id):
            raise ApiError(403, "Only ecosystem stewards can configure ecosystem join events")

        eco = await db.get(Ecosystem, ecosystem_id)
        if eco is None:
            raise ApiError(404, "Ecosystem not found")

        ev = GovernanceEvent(
            id=uuid.uuid4(),
            ecosystem_id=ecosystem_id,
            domain_id=domain_id,
            title=title,
            description=description,
            event_type=event_type,
            start_at=start_at,
            end_at=end_at,
            timezone=timezone_val,
            location=location,
            meeting_url=meeting_url,
            visibility="public" if is_join_event else visibility,
            is_join_event=is_join_event,
            join_stage=join_stage,
            linked_record_kind=linked_record_kind,
            linked_record_id=linked_record_id,
            created_by_member_id=caller.id,
            status="scheduled",
        )
        db.add(ev)
        await db.commit()
        return json(serialize_event(ev, ecosystem_name=eco.name), status=201)


@calendar_api_bp.put("/events/<event_id:uuid>")
async def update_governance_event(request: Request, event_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    async with request.app.ctx.db() as db:
        ev = await db.get(GovernanceEvent, event_id)
        if ev is None:
            raise ApiError(404, "Event not found")
        caller = await caller_in(db, request, ev.ecosystem_id)
        is_steward = can_administer_ecosystem(caller, ev.ecosystem_id)
        if not is_steward and (caller is None or ev.created_by_member_id != caller.id):
            raise ApiError(403, "Only the event creator or an ecosystem steward can edit this event")

        if "title" in body:
            title = str_field(body, "title")
            if not title:
                raise ApiError(400, "'title' cannot be empty")
            ev.title = title[:255]
        if "description" in body:
            ev.description = str_field(body, "description") or None
        if "event_type" in body:
            et = str_field(body, "event_type").lower()
            if et not in EVENT_TYPES:
                raise ApiError(400, f"Unsupported event_type: {et}")
            ev.event_type = et
        if "start_at" in body:
            ev.start_at = _parse_iso_dt(body["start_at"], "start_at")
        if "end_at" in body:
            ev.end_at = _parse_iso_dt(body["end_at"], "end_at")
        if ev.end_at <= ev.start_at:
            raise ApiError(400, "'end_at' must be after 'start_at'")
        if "location" in body:
            ev.location = str_field(body, "location")[:255] or None
        if "meeting_url" in body:
            ev.meeting_url = str_field(body, "meeting_url")[:500] or None
        if "is_join_event" in body:
            if bool(body["is_join_event"]) and not is_steward:
                raise ApiError(403, "Only ecosystem stewards can configure ecosystem join events")
            ev.is_join_event = bool(body["is_join_event"])
        if "join_stage" in body:
            js = str_field(body, "join_stage").lower()
            if js not in JOIN_STAGES:
                raise ApiError(400, f"Unsupported join_stage: {js}")
            ev.join_stage = js
        if "status" in body:
            st = str_field(body, "status").lower()
            if st not in EVENT_STATUSES:
                raise ApiError(400, f"Unsupported status: {st}")
            ev.status = st

        eco = await db.get(Ecosystem, ev.ecosystem_id)
        await db.commit()
        return json(serialize_event(ev, ecosystem_name=eco.name if eco else None))


@calendar_api_bp.delete("/events/<event_id:uuid>")
async def delete_governance_event(request: Request, event_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        ev = await db.get(GovernanceEvent, event_id)
        if ev is None:
            raise ApiError(404, "Event not found")
        caller = await caller_in(db, request, ev.ecosystem_id)
        if not can_administer_ecosystem(caller, ev.ecosystem_id) and (caller is None or ev.created_by_member_id != caller.id):
            raise ApiError(403, "Only the event creator or an ecosystem steward can cancel this event")
        ev.status = "cancelled"
        await db.commit()
    return json({"deleted": True, "id": str(event_id)})


@calendar_api_bp.post("/events/<event_id:uuid>/rsvp")
async def rsvp_governance_event(request: Request, event_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    status_val = (str_field(body, "status") or "going").lower()
    if status_val not in RSVP_STATUSES:
        raise ApiError(400, f"Unsupported RSVP status: {status_val}")

    raw_reminders = body.get("reminder_minutes")
    reminders: list[int] = []
    if raw_reminders is not None:
        if not isinstance(raw_reminders, list):
            raise ApiError(400, "'reminder_minutes' must be a list of non-negative integers")
        for m in raw_reminders:
            if isinstance(m, bool):
                raise ApiError(400, "Invalid reminder_minutes value")
            try:
                val = int(m)
            except (TypeError, ValueError):
                raise ApiError(400, "Invalid reminder_minutes value") from None
            if val < 0 or val > 43200:
                raise ApiError(400, "reminder_minutes must be between 0 and 43200")
            reminders.append(val)
        reminders = sorted(set(reminders))

    async with request.app.ctx.db() as db:
        ev = await db.get(GovernanceEvent, event_id)
        if ev is None or ev.status == "cancelled":
            raise ApiError(404, "Event not found")
        member = await db.scalar(
            select(Member).where(
                Member.user_id == user.id,
                Member.ecosystem_id == ev.ecosystem_id,
                Member.current_status.in_(("active", "pending_consent")),
            )
        )
        if member is None and ev.visibility != "public":
            raise ApiError(403, "You do not have access to RSVP to this event")

        rsvp = await db.scalar(
            select(EventRsvp).where(EventRsvp.event_id == event_id, EventRsvp.user_id == user.id)
        )
        if rsvp is None:
            rsvp = EventRsvp(
                id=uuid.uuid4(),
                event_id=event_id,
                user_id=user.id,
                member_id=member.id if member else None,
                status=status_val,
                reminder_minutes=reminders,
            )
            db.add(rsvp)
        else:
            rsvp.status = status_val
            if raw_reminders is not None:
                rsvp.reminder_minutes = reminders

        # Sync EventAlert rows for requested reminders when going/maybe
        if raw_reminders is not None and status_val in {"going", "maybe"}:
            for mins in reminders:
                fire_at = ev.start_at - _dt.timedelta(minutes=mins)
                existing_alert = await db.scalar(
                    select(EventAlert).where(
                        EventAlert.user_id == user.id,
                        EventAlert.source_kind == "event",
                        EventAlert.source_id == ev.id,
                        EventAlert.remind_before_minutes == mins,
                    )
                )
                if existing_alert is None:
                    db.add(
                        EventAlert(
                            id=uuid.uuid4(),
                            user_id=user.id,
                            ecosystem_id=ev.ecosystem_id,
                            source_kind="event",
                            source_id=ev.id,
                            title=ev.title,
                            remind_before_minutes=mins,
                            channels=["in_app"],
                            fire_at=fire_at,
                            status="pending",
                        )
                    )
        await db.commit()
        return json({
            "event_id": str(event_id),
            "status": rsvp.status,
            "reminder_minutes": rsvp.reminder_minutes,
        })


@calendar_api_bp.get("/events/<event_id:uuid>/ics")
async def download_single_event_ics(request: Request, event_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        ev = await db.get(GovernanceEvent, event_id)
        if ev is None:
            raise ApiError(404, "Event not found")
        member = await db.scalar(
            select(Member).where(
                Member.user_id == user.id,
                Member.ecosystem_id == ev.ecosystem_id,
                Member.current_status.in_(("active", "pending_consent")),
            )
        )
        if member is None and ev.visibility != "public":
            raise ApiError(403, "Access denied")
        eco = await db.get(Ecosystem, ev.ecosystem_id)
        rsvp = await db.scalar(
            select(EventRsvp).where(EventRsvp.event_id == event_id, EventRsvp.user_id == user.id)
        )
        payload = serialize_event(ev, ecosystem_name=eco.name if eco else None, rsvp=rsvp)
        ics = render_ical_feed([payload], calendar_name=ev.title, public_base_url=_public_base_url(request))
    return text(
        ics,
        content_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="neos-event-{event_id}.ics"'},
    )


@calendar_api_bp.get("/ecosystems/<ecosystem_id:uuid>/join-events")
async def get_ecosystem_join_events(request: Request, ecosystem_id: uuid.UUID):
    include_past = request.args.get("include_past", "false").lower() == "true"
    async with request.app.ctx.db() as db:
        eco = await db.get(Ecosystem, ecosystem_id)
        if eco is None:
            raise ApiError(404, "Ecosystem not found")
        if eco.visibility != "public":
            user = getattr(request.ctx, "user", None)
            if user is None:
                raise ApiError(404, "Ecosystem not found")
            member = await db.scalar(
                select(Member).where(
                    Member.user_id == user.id,
                    Member.ecosystem_id == ecosystem_id,
                    Member.current_status.in_(("active", "pending_consent")),
                )
            )
            if member is None:
                raise ApiError(404, "Ecosystem not found")
        events = await list_ecosystem_join_events(db, ecosystem_id=ecosystem_id, include_past=include_past)
    return json({"ecosystem_id": str(ecosystem_id), "events": events})


# ---------------------------------------------------------------------------
# External Calendar Feed Tokens (iCalendar .ics subscription)
# ---------------------------------------------------------------------------

@calendar_api_bp.get("/feed-tokens")
async def list_feed_tokens(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        rows = (
            await db.execute(
                select(CalendarFeedToken)
                .where(CalendarFeedToken.user_id == user.id, CalendarFeedToken.revoked_at.is_(None))
                .order_by(CalendarFeedToken.created_at.desc())
            )
        ).scalars().all()
    return json({
        "tokens": [
            {
                "id": str(t.id),
                "label": t.label,
                "include_commitments": bool(t.include_commitments),
                "include_events": bool(t.include_events),
                "ecosystem_ids": t.ecosystem_ids,
                "last_used_at": (_dates.naive_utc(t.last_used_at).isoformat() + "Z") if t.last_used_at else None,
                "created_at": (_dates.naive_utc(t.created_at).isoformat() + "Z") if t.created_at else None,
            }
            for t in rows
        ]
    })


@calendar_api_bp.post("/feed-tokens")
async def create_feed_token(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    label = (str_field(body, "label") or "Personal calendar feed")[:120]
    include_commitments = bool(body.get("include_commitments", True))
    include_events = bool(body.get("include_events", True))
    eco_ids_raw = body.get("ecosystem_ids")
    eco_ids = None
    if eco_ids_raw is not None:
        if not isinstance(eco_ids_raw, list) or not all(isinstance(eid, str) for eid in eco_ids_raw):
            raise ApiError(400, "'ecosystem_ids' must be a list of UUIDs")
        try:
            eco_ids = [str(uuid.UUID(eid)) for eid in eco_ids_raw]
        except (ValueError, TypeError):
            raise ApiError(400, "'ecosystem_ids' must be a list of UUIDs") from None

    raw_token, token_hash = generate_feed_token()
    async with request.app.ctx.db() as db:
        if eco_ids is not None:
            member_ecos = set(
                (
                    await db.scalars(
                        select(Member.ecosystem_id).where(
                            Member.user_id == user.id,
                            Member.current_status.in_(("active", "pending_consent")),
                        )
                    )
                ).all()
            )
            for eid in eco_ids:
                if uuid.UUID(eid) not in member_ecos:
                    raise ApiError(403, "You can only scope calendar feeds to ecosystems you belong to")
        row = CalendarFeedToken(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=token_hash,
            label=label,
            include_commitments=include_commitments,
            include_events=include_events,
            ecosystem_ids=eco_ids,
        )
        db.add(row)
        await db.commit()

    feed_path = f"/api/v1/calendar/feed/{raw_token}.ics"
    api_base = _api_base_url(request)
    feed_url = f"{api_base}{feed_path}"
    return json(
        {
            "id": str(row.id),
            "label": row.label,
            "include_commitments": row.include_commitments,
            "include_events": row.include_events,
            "ecosystem_ids": row.ecosystem_ids,
            "token": raw_token,
            "feed_path": feed_path,
            "feed_url": feed_url,
        },
        status=201,
    )


@calendar_api_bp.delete("/feed-tokens/<token_id:uuid>")
async def revoke_feed_token(request: Request, token_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        row = await db.scalar(
            select(CalendarFeedToken).where(
                CalendarFeedToken.id == token_id,
                CalendarFeedToken.user_id == user.id,
            )
        )
        if row is None:
            raise ApiError(404, "Feed token not found")
        row.revoked_at = _dates.utc_now()
        await db.commit()
    return json({"revoked": True, "id": str(token_id)})


@calendar_api_bp.get("/feed/<token_ics:str>")
async def get_ical_feed(request: Request, token_ics: str):
    if not token_ics.endswith(".ics"):
        raise ApiError(404, "Calendar feed not found")
    token = token_ics[:-4]
    async with request.app.ctx.db() as db:
        feed_token = await resolve_feed_token(db, token)
        if feed_token is None:
            raise ApiError(404, "Calendar feed not found")
        now = _dates.utc_now()
        eco_ids = [uuid.UUID(eid) for eid in feed_token.ecosystem_ids] if feed_token.ecosystem_ids else None
        items = await list_calendar_items(
            db,
            user_id=feed_token.user_id,
            start=now - _dt.timedelta(days=30),
            end=now + _dt.timedelta(days=180),
            ecosystem_ids=eco_ids,
            include_events=bool(feed_token.include_events),
            include_commitments=bool(feed_token.include_commitments),
        )
        await db.commit()
        ics = render_ical_feed(
            items,
            calendar_name=feed_token.label or "NEOS Governance Calendar",
            public_base_url=_public_base_url(request),
            now=now,
        )
    return text(
        ics,
        content_type="text/calendar; charset=utf-8",
        headers={"Cache-Control": "private, max-age=300"},
    )


# ---------------------------------------------------------------------------
# Event & Commitment Alerts
# ---------------------------------------------------------------------------

@calendar_api_bp.get("/alerts")
async def list_event_alerts(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        rows = (
            await db.execute(
                select(EventAlert)
                .where(EventAlert.user_id == user.id, EventAlert.status != "cancelled")
                .order_by(EventAlert.fire_at.asc())
            )
        ).scalars().all()
    return json({"alerts": [serialize_alert(r) for r in rows]})


@calendar_api_bp.post("/alerts")
async def create_event_alert(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    source_kind = str_field(body, "source_kind").lower()
    if source_kind not in ALERT_SOURCE_KINDS:
        raise ApiError(400, f"Unsupported source_kind: {source_kind}")
    raw_source_id = str_field(body, "source_id")
    try:
        source_id = uuid.UUID(raw_source_id)
    except ValueError:
        raise ApiError(400, "Valid 'source_id' is required") from None

    raw_remind = body.get("remind_before_minutes", 60)
    if isinstance(raw_remind, bool):
        raise ApiError(400, "'remind_before_minutes' must be an integer")
    try:
        remind_before = int(raw_remind)
    except (TypeError, ValueError):
        raise ApiError(400, "'remind_before_minutes' must be an integer") from None
    if remind_before < 0 or remind_before > 43200:
        raise ApiError(400, "'remind_before_minutes' must be between 0 and 43200")

    raw_channels = body.get("channels") or ["in_app"]
    if not isinstance(raw_channels, list) or not raw_channels:
        raise ApiError(400, "'channels' must be a non-empty list")
    if not all(isinstance(c, str) for c in raw_channels):
        raise ApiError(400, "'channels' must contain strings")
    channels = list(dict.fromkeys(c.strip().lower() for c in raw_channels))
    invalid_ch = set(channels) - ALERT_CHANNELS
    if invalid_ch:
        raise ApiError(400, f"Unsupported alert channels: {', '.join(sorted(invalid_ch))}")

    title = str_field(body, "title")
    ecosystem_id = _optional_uuid_field(body, "ecosystem_id")

    async with request.app.ctx.db() as db:
        member_rows = list(
            (
                await db.scalars(
                    select(Member).where(
                        Member.user_id == user.id,
                        Member.current_status.in_(("active", "pending_consent")),
                    )
                )
            ).all()
        )
        active_ecos = {m.ecosystem_id for m in member_rows if m.current_status == "active"}
        participating_ecos = {m.ecosystem_id for m in member_rows}
        active_member_ids = {m.id for m in member_rows if m.current_status == "active"}

        if ecosystem_id is not None and ecosystem_id not in participating_ecos:
            # Allow public join event alerts only when source_kind == 'event' and both event & ecosystem are public.
            if source_kind != "event":
                raise ApiError(403, "You are not a member of the specified ecosystem")

        fire_at: _dt.datetime | None = None
        if source_kind == "event":
            ev = await db.get(GovernanceEvent, source_id)
            if ev is None or ev.status == "cancelled":
                raise ApiError(404, "Event not found")
            if ecosystem_id is not None and ecosystem_id != ev.ecosystem_id:
                raise ApiError(403, "Specified ecosystem_id does not match the event ecosystem")
            if ev.ecosystem_id not in participating_ecos:
                eco = await db.get(Ecosystem, ev.ecosystem_id)
                if not (ev.visibility == "public" and eco is not None and eco.visibility == "public"):
                    raise ApiError(403, "You do not have access to set alerts on this event")
            title = title or ev.title
            ecosystem_id = ev.ecosystem_id
            fire_at = ev.start_at - _dt.timedelta(minutes=remind_before)
        else:
            if ecosystem_id is not None and ecosystem_id not in active_ecos:
                raise ApiError(403, "You are not an active member of the specified ecosystem")
            scoped_ecos = [ecosystem_id] if ecosystem_id is not None else list(active_ecos)
            source_models = {
                "proposal": Proposal,
                "agreement": Agreement,
                "audit": GovernanceHealthAudit,
                "quiz_assignment": QuizAssignment,
            }
            source_model = source_models[source_kind]
            if source_kind == "quiz_assignment":
                source_row = await db.scalar(
                    select(QuizAssignment).where(
                        QuizAssignment.id == source_id,
                        QuizAssignment.member_id.in_(list(active_member_ids)) if active_member_ids else False,
                    )
                )
            else:
                include_shared = source_kind in {"proposal", "agreement"}
                stmt = restrict_to_ecosystems(
                    select(source_model).where(source_model.id == source_id),
                    source_model,
                    scoped_ecos,
                    include_shared=include_shared,
                )
                source_row = (await db.execute(stmt)).scalar_one_or_none()
            if source_row is None:
                raise ApiError(404, f"{source_kind.replace('_', ' ').capitalize()} not found")
            ecosystem_id = ecosystem_id or getattr(source_row, "ecosystem_id", None)
            raw_target = str_field(body, "target_at")
            if not raw_target:
                raise ApiError(400, "'target_at' (ISO datetime or YYYY-MM-DD) is required for commitment alerts")
            target_dt = _parse_iso_dt(
                f"{raw_target}T09:00:00" if len(raw_target) == 10 else raw_target,
                "target_at",
            )
            fire_at = target_dt - _dt.timedelta(minutes=remind_before)
            if not title:
                title = getattr(source_row, "title", None) or f"Governance {source_kind} reminder"

        existing = await db.scalar(
            select(EventAlert).where(
                EventAlert.user_id == user.id,
                EventAlert.source_kind == source_kind,
                EventAlert.source_id == source_id,
                EventAlert.remind_before_minutes == remind_before,
            )
        )
        if existing is not None:
            existing.channels = channels
            existing.fire_at = fire_at
            existing.title = title[:255]
            existing.status = "pending"
            existing.fired_at = None
            alert = existing
        else:
            alert = EventAlert(
                id=uuid.uuid4(),
                user_id=user.id,
                ecosystem_id=ecosystem_id,
                source_kind=source_kind,
                source_id=source_id,
                title=title[:255],
                remind_before_minutes=remind_before,
                channels=channels,
                fire_at=fire_at,
                status="pending",
            )
            db.add(alert)
        await db.commit()
        return json(serialize_alert(alert), status=201)


@calendar_api_bp.delete("/alerts/<alert_id:uuid>")
async def delete_event_alert(request: Request, alert_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        alert = await db.scalar(
            select(EventAlert).where(EventAlert.id == alert_id, EventAlert.user_id == user.id)
        )
        if alert is None:
            raise ApiError(404, "Alert not found")
        alert.status = "cancelled"
        await db.commit()
    return json({"deleted": True, "id": str(alert_id)})


# ---------------------------------------------------------------------------
# Automation Rules
# ---------------------------------------------------------------------------

@automations_api_bp.get("/")
async def list_automation_rules(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        rows = (
            await db.execute(
                select(AutomationRule)
                .where(AutomationRule.owner_user_id == user.id)
                .order_by(AutomationRule.created_at.desc())
            )
        ).scalars().all()
    return json({"rules": [serialize_rule(r) for r in rows]})


@automations_api_bp.post("/")
async def create_automation_rule(request: Request):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    name = str_field(body, "name")
    if not name or len(name) > 160:
        raise ApiError(400, "'name' is required (1-160 characters)")

    scope = (str_field(body, "scope") or "personal").lower()
    if scope not in AUTOMATION_SCOPES:
        raise ApiError(400, f"Unsupported scope: {scope}")

    trigger_type = str_field(body, "trigger_type").lower()
    if trigger_type not in AUTOMATION_TRIGGERS:
        raise ApiError(400, f"Unsupported trigger_type: {trigger_type}")

    action_type = str_field(body, "action_type").lower()
    if action_type not in AUTOMATION_ACTIONS:
        raise ApiError(400, f"Unsupported action_type: {action_type}")

    ecosystem_id = _optional_uuid_field(body, "ecosystem_id")
    description = str_field(body, "description") or None

    async with request.app.ctx.db() as db:
        if scope == "ecosystem":
            if ecosystem_id is None:
                raise ApiError(400, "'ecosystem_id' is required for ecosystem-scoped automation rules")
            caller = await caller_in(db, request, ecosystem_id)
            if not can_administer_ecosystem(caller, ecosystem_id):
                raise ApiError(403, "Only ecosystem stewards can create ecosystem-scoped automation rules")
        elif ecosystem_id is not None:
            caller = await caller_in(db, request, ecosystem_id)
            if not is_active_member_in(caller, ecosystem_id):
                raise ApiError(403, "You can only scope personal automation rules to ecosystems where you are an active member")

        raw_trigger = body.get("trigger_config")
        if raw_trigger is not None and not isinstance(raw_trigger, dict):
            raise ApiError(400, "'trigger_config' must be an object")
        raw_action = body.get("action_config")
        if raw_action is not None and not isinstance(raw_action, dict):
            raise ApiError(400, "'action_config' must be an object")
        resolved_action = dict(raw_action or {"channels": ["in_app"]})
        await _validate_rule_action_config(db, user.id, scope, ecosystem_id, action_type, resolved_action)

        rule = AutomationRule(
            id=uuid.uuid4(),
            owner_user_id=user.id,
            ecosystem_id=ecosystem_id,
            scope=scope,
            name=name,
            description=description,
            trigger_type=trigger_type,
            trigger_config=dict(raw_trigger or {}),
            action_type=action_type,
            action_config=resolved_action,
            enabled=bool(body.get("enabled", True)),
        )
        db.add(rule)
        await db.commit()
        return json(serialize_rule(rule), status=201)


@automations_api_bp.put("/<rule_id:uuid>")
async def update_automation_rule(request: Request, rule_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    body = parse_json_object(request)
    async with request.app.ctx.db() as db:
        rule = await db.scalar(
            select(AutomationRule).where(AutomationRule.id == rule_id, AutomationRule.owner_user_id == user.id)
        )
        if rule is None:
            raise ApiError(404, "Automation rule not found")

        if "scope" in body:
            sc = str_field(body, "scope").lower()
            if sc not in AUTOMATION_SCOPES:
                raise ApiError(400, f"Unsupported scope: {sc}")
            rule.scope = sc
        if "ecosystem_id" in body:
            rule.ecosystem_id = _optional_uuid_field(body, "ecosystem_id")
        if rule.scope == "ecosystem":
            if rule.ecosystem_id is None:
                raise ApiError(400, "'ecosystem_id' is required for ecosystem-scoped automation rules")
            caller = await caller_in(db, request, rule.ecosystem_id)
            if not can_administer_ecosystem(caller, rule.ecosystem_id):
                raise ApiError(403, "Only ecosystem stewards can manage ecosystem-scoped automation rules")
        elif rule.ecosystem_id is not None:
            caller = await caller_in(db, request, rule.ecosystem_id)
            if not is_active_member_in(caller, rule.ecosystem_id):
                raise ApiError(403, "You can only scope personal automation rules to ecosystems where you are an active member")

        if "name" in body:
            name = str_field(body, "name")
            if not name:
                raise ApiError(400, "'name' cannot be empty")
            rule.name = name[:160]
        if "description" in body:
            rule.description = str_field(body, "description") or None
        if "trigger_type" in body:
            tt = str_field(body, "trigger_type").lower()
            if tt not in AUTOMATION_TRIGGERS:
                raise ApiError(400, f"Unsupported trigger_type: {tt}")
            rule.trigger_type = tt
        if "trigger_config" in body:
            if not isinstance(body["trigger_config"], dict):
                raise ApiError(400, "'trigger_config' must be an object")
            rule.trigger_config = dict(body["trigger_config"])
        if "action_type" in body:
            at = str_field(body, "action_type").lower()
            if at not in AUTOMATION_ACTIONS:
                raise ApiError(400, f"Unsupported action_type: {at}")
            rule.action_type = at
        if "action_config" in body:
            if not isinstance(body["action_config"], dict):
                raise ApiError(400, "'action_config' must be an object")
            rule.action_config = dict(body["action_config"])
        if "enabled" in body:
            rule.enabled = bool(body["enabled"])

        await _validate_rule_action_config(
            db, user.id, rule.scope, rule.ecosystem_id, rule.action_type, dict(rule.action_config or {})
        )

        await db.commit()
        return json(serialize_rule(rule))


@automations_api_bp.delete("/<rule_id:uuid>")
async def delete_automation_rule(request: Request, rule_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        rule = await db.scalar(
            select(AutomationRule).where(AutomationRule.id == rule_id, AutomationRule.owner_user_id == user.id)
        )
        if rule is None:
            raise ApiError(404, "Automation rule not found")
        if rule.scope == "ecosystem" and rule.ecosystem_id is not None:
            caller = await caller_in(db, request, rule.ecosystem_id)
            if not can_administer_ecosystem(caller, rule.ecosystem_id):
                raise ApiError(403, "Only ecosystem stewards can manage ecosystem-scoped automation rules")
        await db.delete(rule)
        await db.commit()
    return json({"deleted": True, "id": str(rule_id)})


@automations_api_bp.post("/<rule_id:uuid>/test")
async def test_automation_rule(request: Request, rule_id: uuid.UUID):
    user, error = require_auth_user(request)
    if error:
        return error

    async with request.app.ctx.db() as db:
        rule = await db.scalar(
            select(AutomationRule).where(AutomationRule.id == rule_id, AutomationRule.owner_user_id == user.id)
        )
        if rule is None:
            raise ApiError(404, "Automation rule not found")
        if rule.scope == "ecosystem":
            if rule.ecosystem_id is None:
                raise ApiError(400, "'ecosystem_id' is required for ecosystem-scoped automation rules")
            caller = await caller_in(db, request, rule.ecosystem_id)
            if not can_administer_ecosystem(caller, rule.ecosystem_id):
                raise ApiError(403, "Only ecosystem stewards can manage ecosystem-scoped automation rules")
        elif rule.ecosystem_id is not None:
            caller = await caller_in(db, request, rule.ecosystem_id)
            if not is_active_member_in(caller, rule.ecosystem_id):
                raise ApiError(403, "You can only scope personal automation rules to ecosystems where you are an active member")
        result = await preview_automation_rule(db, rule)
    return json(result)
