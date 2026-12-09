"""Governance calendar projection, RFC 5545 iCalendar serialization, feed tokens, and join events."""
from __future__ import annotations

import datetime as _dt
import hashlib
import secrets
import uuid
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.db.course_models import Quiz
from neos_agent.db.models import (
    Agreement,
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

EVENT_TYPES = frozenset({
    "advice_circle",
    "consent_ceremony",
    "orientation_session",
    "onboarding_call",
    "review_session",
    "community_call",
    "custom",
})
JOIN_STAGES = frozenset({"before_join", "after_join", "optional"})
EVENT_VISIBILITIES = frozenset({"ecosystem", "public"})
EVENT_STATUSES = frozenset({"scheduled", "cancelled", "completed"})
RSVP_STATUSES = frozenset({"going", "maybe", "declined"})


def hash_feed_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_feed_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_feed_token(raw)


def _escape_ics_text(value: str | None) -> str:
    if not value:
        return ""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _fold_ics_line(line: str) -> str:
    """Fold RFC 5545 content lines to <=75 octets."""
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    chunks: list[str] = []
    buf = ""
    limit = 75
    for ch in line:
        if len((buf + ch).encode("utf-8")) > limit:
            chunks.append(buf)
            buf = " " + ch
            limit = 75
        else:
            buf += ch
    if buf:
        chunks.append(buf)
    return "\r\n".join(chunks)


def _format_ics_utc(dt: _dt.datetime) -> str:
    naive = _dates.naive_utc(dt)
    return naive.strftime("%Y%m%dT%H%M%SZ")


def _format_ics_date(day: _dt.date) -> str:
    return day.strftime("%Y%m%d")


def render_ical_feed(
    items: Iterable[dict],
    *,
    calendar_name: str = "NEOS Governance Calendar",
    public_base_url: str = "",
    now: _dt.datetime | None = None,
) -> str:
    """Serialize calendar items (events + commitments) to RFC 5545 iCalendar text."""
    stamp = _format_ics_utc(now or _dates.utc_now())
    base = public_base_url.rstrip("/")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//NEOS//Governance Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape_ics_text(calendar_name)}",
    ]

    for item in items:
        uid = f"{item['kind']}-{item['id']}@neos.governance"
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{_escape_ics_text(uid)}")
        lines.append(f"DTSTAMP:{stamp}")

        if item.get("all_day"):
            start_day = _dt.date.fromisoformat(str(item["start_at"])[:10])
            end_day = start_day + _dt.timedelta(days=1)
            lines.append(f"DTSTART;VALUE=DATE:{_format_ics_date(start_day)}")
            lines.append(f"DTEND;VALUE=DATE:{_format_ics_date(end_day)}")
        else:
            start_dt = _dt.datetime.fromisoformat(str(item["start_at"]).replace("Z", "+00:00"))
            end_raw = item.get("end_at")
            end_dt = (
                _dt.datetime.fromisoformat(str(end_raw).replace("Z", "+00:00"))
                if end_raw
                else start_dt + _dt.timedelta(hours=1)
            )
            lines.append(f"DTSTART:{_format_ics_utc(start_dt)}")
            lines.append(f"DTEND:{_format_ics_utc(end_dt)}")

        lines.append(f"SUMMARY:{_escape_ics_text(item.get('title') or 'Governance item')}")
        desc_parts = []
        if item.get("ecosystem_name"):
            desc_parts.append(f"Ecosystem: {item['ecosystem_name']}")
        if item.get("description"):
            desc_parts.append(str(item["description"]))
        if item.get("meeting_url"):
            desc_parts.append(f"Meeting: {item['meeting_url']}")
        link = item.get("link") or ""
        full_url = f"{base}{link}" if base and link.startswith("/") else link
        if full_url:
            desc_parts.append(f"NEOS: {full_url}")
            lines.append(f"URL:{full_url}")
        if desc_parts:
            lines.append(f"DESCRIPTION:{_escape_ics_text(chr(10).join(desc_parts))}")
        if item.get("location"):
            lines.append(f"LOCATION:{_escape_ics_text(item['location'])}")
        if item.get("status") == "cancelled":
            lines.append("STATUS:CANCELLED")
        else:
            lines.append("STATUS:CONFIRMED")

        for minutes in sorted({int(m) for m in (item.get("reminder_minutes") or []) if int(m) >= 0}):
            lines.append("BEGIN:VALARM")
            lines.append("ACTION:DISPLAY")
            lines.append(f"TRIGGER:-PT{minutes}M")
            lines.append(f"DESCRIPTION:{_escape_ics_text(item.get('title') or 'Governance reminder')}")
            lines.append("END:VALARM")

        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_ics_line(line) for line in lines) + "\r\n"


def serialize_event(
    event: GovernanceEvent,
    *,
    ecosystem_name: str | None = None,
    rsvp: EventRsvp | None = None,
    rsvp_counts: dict[str, int] | None = None,
    alert_minutes: list[int] | None = None,
) -> dict:
    reminders = list(alert_minutes or [])
    if rsvp and rsvp.reminder_minutes:
        reminders = sorted({*reminders, *[int(m) for m in rsvp.reminder_minutes]})
    return {
        "id": str(event.id),
        "kind": "event",
        "event_type": event.event_type,
        "ecosystem_id": str(event.ecosystem_id),
        "ecosystem_name": ecosystem_name,
        "domain_id": str(event.domain_id) if event.domain_id else None,
        "title": event.title,
        "description": event.description,
        "start_at": _dates.naive_utc(event.start_at).isoformat() + "Z",
        "end_at": _dates.naive_utc(event.end_at).isoformat() + "Z",
        "all_day": False,
        "timezone": event.timezone,
        "location": event.location,
        "meeting_url": event.meeting_url,
        "visibility": event.visibility,
        "is_join_event": bool(event.is_join_event),
        "join_stage": event.join_stage,
        "linked_record_kind": event.linked_record_kind,
        "linked_record_id": str(event.linked_record_id) if event.linked_record_id else None,
        "status": event.status,
        "link": f"/calendar?event={event.id}",
        "my_rsvp": rsvp.status if rsvp else None,
        "rsvp_counts": rsvp_counts or {"going": 0, "maybe": 0, "declined": 0},
        "reminder_minutes": reminders,
    }


async def list_calendar_items(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    start: _dt.datetime,
    end: _dt.datetime,
    ecosystem_ids: list[uuid.UUID] | None = None,
    include_events: bool = True,
    include_commitments: bool = True,
) -> list[dict]:
    """Return unified chronological governance events + commitments for a user."""
    member_rows = (
        await session.execute(
            select(Member).where(
                Member.user_id == user_id,
                Member.current_status.in_(("active", "pending_consent")),
            )
        )
    ).scalars().all()
    if not member_rows:
        return []

    active_eco_ids = {m.ecosystem_id for m in member_rows if m.current_status == "active"}
    pending_eco_ids = {m.ecosystem_id for m in member_rows if m.current_status == "pending_consent"}
    allowed_ecos = active_eco_ids | pending_eco_ids
    if ecosystem_ids is not None:
        allowed_ecos &= set(ecosystem_ids)
    if not allowed_ecos:
        return []

    eco_names = dict(
        (await session.execute(select(Ecosystem.id, Ecosystem.name).where(Ecosystem.id.in_(allowed_ecos)))).all()
    )
    member_ids = [m.id for m in member_rows if m.ecosystem_id in allowed_ecos]

    # User's pending alerts keyed by (source_kind, source_id)
    alert_rows = (
        await session.execute(
            select(EventAlert).where(
                EventAlert.user_id == user_id,
                EventAlert.status != "cancelled",
            )
        )
    ).scalars().all()
    alerts_by_target: dict[tuple[str, uuid.UUID], list[int]] = {}
    for alert in alert_rows:
        alerts_by_target.setdefault((alert.source_kind, alert.source_id), []).append(alert.remind_before_minutes)

    items: list[dict] = []
    start_naive = _dates.naive_utc(start)
    end_naive = _dates.naive_utc(end)
    start_day = start_naive.date()
    end_day = end_naive.date()

    if include_events:
        events = (
            await session.execute(
                select(GovernanceEvent)
                .where(
                    GovernanceEvent.ecosystem_id.in_(allowed_ecos),
                    GovernanceEvent.status != "cancelled",
                    GovernanceEvent.start_at <= end_naive,
                    GovernanceEvent.end_at >= start_naive,
                )
                .order_by(GovernanceEvent.start_at.asc())
            )
        ).scalars().all()

        event_ids = [ev.id for ev in events]
        rsvps_by_event: dict[uuid.UUID, EventRsvp] = {}
        counts_by_event: dict[uuid.UUID, dict[str, int]] = {}
        if event_ids:
            all_rsvps = (
                await session.execute(select(EventRsvp).where(EventRsvp.event_id.in_(event_ids)))
            ).scalars().all()
            for r in all_rsvps:
                bucket = counts_by_event.setdefault(r.event_id, {"going": 0, "maybe": 0, "declined": 0})
                if r.status in bucket:
                    bucket[r.status] += 1
                if r.user_id == user_id:
                    rsvps_by_event[r.event_id] = r

        for ev in events:
            # Pending members only see join events or public events in their pending ecosystem
            if ev.ecosystem_id not in active_eco_ids and not (ev.is_join_event or ev.visibility == "public"):
                continue
            items.append(
                serialize_event(
                    ev,
                    ecosystem_name=eco_names.get(ev.ecosystem_id),
                    rsvp=rsvps_by_event.get(ev.id),
                    rsvp_counts=counts_by_event.get(ev.id),
                    alert_minutes=alerts_by_target.get(("event", ev.id)),
                )
            )

    if include_commitments and active_eco_ids:
        target_active = active_eco_ids & allowed_ecos
        if target_active:
            # 1. Proposals with advice or consent deadlines
            proposals = (
                await session.execute(
                    select(Proposal).where(
                        Proposal.ecosystem_id.in_(target_active),
                        Proposal.status.in_(("advice", "consent", "test")),
                    )
                )
            ).scalars().all()
            for prop in proposals:
                if prop.advice_deadline and start_day <= prop.advice_deadline <= end_day:
                    items.append({
                        "id": str(prop.id),
                        "kind": "proposal",
                        "event_type": "advice_deadline",
                        "ecosystem_id": str(prop.ecosystem_id),
                        "ecosystem_name": eco_names.get(prop.ecosystem_id),
                        "title": f"Advice deadline: {prop.title}",
                        "description": f"Proposal {prop.proposal_id} advice phase deadline.",
                        "start_at": prop.advice_deadline.isoformat(),
                        "end_at": prop.advice_deadline.isoformat(),
                        "all_day": True,
                        "status": prop.status,
                        "link": f"/proposals/{prop.id}",
                        "reminder_minutes": sorted(set(alerts_by_target.get(("proposal", prop.id), []))),
                    })
                if prop.consent_deadline and start_day <= prop.consent_deadline <= end_day:
                    items.append({
                        "id": str(prop.id),
                        "kind": "proposal",
                        "event_type": "consent_deadline",
                        "ecosystem_id": str(prop.ecosystem_id),
                        "ecosystem_name": eco_names.get(prop.ecosystem_id),
                        "title": f"Consent deadline: {prop.title}",
                        "description": f"Proposal {prop.proposal_id} consent round deadline.",
                        "start_at": prop.consent_deadline.isoformat(),
                        "end_at": prop.consent_deadline.isoformat(),
                        "all_day": True,
                        "status": prop.status,
                        "link": f"/proposals/{prop.id}",
                        "reminder_minutes": sorted(set(alerts_by_target.get(("proposal", prop.id), []))),
                    })

            # 2. Agreements with review or sunset dates
            agreements = (
                await session.execute(
                    select(Agreement).where(
                        Agreement.ecosystem_id.in_(target_active),
                        Agreement.status.in_(("active", "under_review", "sunset")),
                    )
                )
            ).scalars().all()
            for agr in agreements:
                if agr.review_date and start_day <= agr.review_date <= end_day:
                    items.append({
                        "id": str(agr.id),
                        "kind": "agreement",
                        "event_type": "agreement_review",
                        "ecosystem_id": str(agr.ecosystem_id),
                        "ecosystem_name": eco_names.get(agr.ecosystem_id),
                        "title": f"Agreement review: {agr.title}",
                        "description": f"Scheduled review for {agr.agreement_id}.",
                        "start_at": agr.review_date.isoformat(),
                        "end_at": agr.review_date.isoformat(),
                        "all_day": True,
                        "status": agr.status,
                        "link": f"/agreements/{agr.id}",
                        "reminder_minutes": sorted(set(alerts_by_target.get(("agreement", agr.id), []))),
                    })
                if agr.sunset_date and start_day <= agr.sunset_date <= end_day:
                    items.append({
                        "id": str(agr.id),
                        "kind": "agreement",
                        "event_type": "agreement_sunset",
                        "ecosystem_id": str(agr.ecosystem_id),
                        "ecosystem_name": eco_names.get(agr.ecosystem_id),
                        "title": f"Agreement sunset: {agr.title}",
                        "description": f"Sunset date for {agr.agreement_id}.",
                        "start_at": agr.sunset_date.isoformat(),
                        "end_at": agr.sunset_date.isoformat(),
                        "all_day": True,
                        "status": agr.status,
                        "link": f"/agreements/{agr.id}",
                        "reminder_minutes": sorted(set(alerts_by_target.get(("agreement", agr.id), []))),
                    })

            # 3. Health audits due
            audits = (
                await session.execute(
                    select(GovernanceHealthAudit).where(
                        GovernanceHealthAudit.ecosystem_id.in_(target_active),
                        GovernanceHealthAudit.next_audit_date.is_not(None),
                        GovernanceHealthAudit.next_audit_date >= start_day,
                        GovernanceHealthAudit.next_audit_date <= end_day,
                    )
                )
            ).scalars().all()
            for audit in audits:
                items.append({
                    "id": str(audit.id),
                    "kind": "audit",
                    "event_type": "health_audit",
                    "ecosystem_id": str(audit.ecosystem_id),
                    "ecosystem_name": eco_names.get(audit.ecosystem_id),
                    "title": f"Governance health audit due ({eco_names.get(audit.ecosystem_id) or 'Ecosystem'})",
                    "description": f"Audit {audit.audit_id} scheduled review.",
                    "start_at": audit.next_audit_date.isoformat(),
                    "end_at": audit.next_audit_date.isoformat(),
                    "all_day": True,
                    "status": audit.status,
                    "link": f"/safeguards/audits/{audit.id}",
                    "reminder_minutes": sorted(set(alerts_by_target.get(("audit", audit.id), []))),
                })

            # 4. Assigned quiz due dates
            if member_ids:
                quiz_rows = (
                    await session.execute(
                        select(QuizAssignment, Quiz)
                        .join(Quiz, Quiz.id == QuizAssignment.quiz_id)
                        .where(
                            QuizAssignment.member_id.in_(member_ids),
                            QuizAssignment.status == "assigned",
                            QuizAssignment.due_date.is_not(None),
                        )
                    )
                ).all()
                for assignment, quiz in quiz_rows:
                    due_day = (
                        assignment.due_date.date()
                        if isinstance(assignment.due_date, _dt.datetime)
                        else assignment.due_date
                    )
                    if due_day and start_day <= due_day <= end_day:
                        items.append({
                            "id": str(assignment.id),
                            "kind": "quiz_assignment",
                            "event_type": "quiz_due",
                            "ecosystem_id": str(assignment.ecosystem_id),
                            "ecosystem_name": eco_names.get(assignment.ecosystem_id),
                            "title": f"Quiz due: {quiz.title}",
                            "description": "Assigned learning check.",
                            "start_at": due_day.isoformat(),
                            "end_at": due_day.isoformat(),
                            "all_day": True,
                            "status": assignment.status,
                            "link": f"/quiz/take/{quiz.id}?returnTo=%2Fcalendar&ecosystem={assignment.ecosystem_id}",
                            "reminder_minutes": sorted(set(alerts_by_target.get(("quiz_assignment", assignment.id), []))),
                        })

    items.sort(key=lambda item: (str(item["start_at"]), item["title"]))
    return items


async def list_ecosystem_join_events(
    session: AsyncSession,
    *,
    ecosystem_id: uuid.UUID,
    include_past: bool = False,
) -> list[dict]:
    """List scheduled join/onboarding events configured for an ecosystem."""
    eco = await session.get(Ecosystem, ecosystem_id)
    if eco is None:
        return []
    stmt = (
        select(GovernanceEvent)
        .where(
            GovernanceEvent.ecosystem_id == ecosystem_id,
            GovernanceEvent.is_join_event.is_(True),
            GovernanceEvent.status == "scheduled",
        )
        .order_by(GovernanceEvent.start_at.asc())
    )
    if not include_past:
        stmt = stmt.where(GovernanceEvent.end_at >= _dates.utc_now())
    events = (await session.execute(stmt)).scalars().all()
    return [serialize_event(ev, ecosystem_name=eco.name) for ev in events]


async def resolve_feed_token(session: AsyncSession, raw_token: str) -> CalendarFeedToken | None:
    token_hash = hash_feed_token(raw_token)
    token = await session.scalar(
        select(CalendarFeedToken).where(
            CalendarFeedToken.token_hash == token_hash,
            CalendarFeedToken.revoked_at.is_(None),
        )
    )
    if token is not None:
        token.last_used_at = _dates.utc_now()
    return token
