"""RFC 5545 .ics calendar invites and post-meeting transcript + governance recap emails."""
from __future__ import annotations

import base64
import html
import logging
import uuid
from datetime import datetime, timezone
from typing import Iterable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.config import get_settings
from neos_agent.db.models import (
    EventRsvp,
    GovernanceEvent,
    MeetingActionDraft,
    MeetingSession,
    MeetingTranscriptSegment,
    NotificationContact,
)

logger = logging.getLogger(__name__)


def _escape_ics(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _fmt_ics_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%SZ")


def resolve_meeting_url(event_id: uuid.UUID, request_origin: str = "") -> str:
    settings = get_settings()
    base = (
        settings.FRONTEND_URL
        or settings.ENGAGEMENT_PUBLIC_URL
        or request_origin
        or "http://localhost:5173"
    ).rstrip("/")
    return f"{base}/meetings/{event_id}"


def render_event_ics_invite(
    event: GovernanceEvent,
    *,
    meeting_url: str,
    organizer_email: str = "noreply@neos.governance",
    organizer_name: str = "NEOS Governance",
    attendee_emails: Iterable[str] = (),
    now: datetime | None = None,
) -> str:
    """Generate an RFC 5545 METHOD:REQUEST .ics calendar invite with LiveKit meeting link."""
    stamp = _fmt_ics_utc(now or datetime.now(timezone.utc))
    uid = f"neos-meeting-{event.id}@neos.governance"
    desc_lines = []
    if event.description:
        desc_lines.append(event.description.strip())
    desc_lines.append(f"Join LiveKit Governance Room: {meeting_url}")
    description = "\n\n".join(desc_lines)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//NEOS//LiveKit Governance Meeting//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:{_escape_ics(uid)}",
        f"DTSTAMP:{stamp}",
        f"DTSTART:{_fmt_ics_utc(event.start_at)}",
        f"DTEND:{_fmt_ics_utc(event.end_at)}",
        f"SUMMARY:{_escape_ics(event.title or 'NEOS Governance Meeting')}",
        f"DESCRIPTION:{_escape_ics(description)}",
        f"LOCATION:{_escape_ics(meeting_url)}",
        f"URL:{meeting_url}",
        f"ORGANIZER;CN={_escape_ics(organizer_name)}:mailto:{organizer_email}",
        "STATUS:CONFIRMED",
        "SEQUENCE:0",
    ]
    for email in sorted({e.strip().lower() for e in attendee_emails if e and "@" in e}):
        lines.append(
            f"ATTENDEE;CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{email}"
        )
    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "\r\n".join(lines) + "\r\n"


async def _verified_emails_for_users(
    session: AsyncSession, user_ids: Iterable[uuid.UUID]
) -> list[str]:
    unique_ids = list({uid for uid in user_ids if uid is not None})
    if not unique_ids:
        return []
    rows = (
        await session.scalars(
            select(NotificationContact.destination).where(
                NotificationContact.user_id.in_(unique_ids),
                NotificationContact.channel == "email",
                NotificationContact.verified_at.is_not(None),
                NotificationContact.suppressed_at.is_(None),
            )
        )
    ).all()
    return sorted({addr.strip().lower() for addr in rows if addr and "@" in addr})


async def _send_via_resend(
    *,
    to_emails: list[str],
    subject: str,
    text_body: str,
    html_body: str,
    idempotency_key: str,
    attachments: list[dict] | None = None,
) -> dict:
    settings = get_settings()
    if not settings.RESEND_API_KEY or not settings.RESEND_FROM:
        return {
            "status": "skipped_unconfigured",
            "recipient_count": len(to_emails),
            "recipients": to_emails,
        }
    if not to_emails:
        return {"status": "no_verified_recipients", "recipient_count": 0, "recipients": []}

    payload: dict = {
        "from": settings.RESEND_FROM,
        "to": to_emails,
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }
    if settings.RESEND_REPLY_TO:
        payload["reply_to"] = settings.RESEND_REPLY_TO
    if attachments:
        payload["attachments"] = attachments

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                json=payload,
                headers={
                    "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                    "Idempotency-Key": idempotency_key,
                },
            )
        if 200 <= resp.status_code < 300:
            return {
                "status": "sent",
                "provider_id": resp.json().get("id"),
                "recipient_count": len(to_emails),
                "recipients": to_emails,
            }
        logger.warning("Resend email delivery returned %s: %s", resp.status_code, resp.text)
        return {
            "status": f"provider_http_{resp.status_code}",
            "recipient_count": len(to_emails),
            "recipients": to_emails,
        }
    except Exception as exc:
        logger.exception("Resend email transport error")
        return {
            "status": "transport_error",
            "error": str(exc),
            "recipient_count": len(to_emails),
            "recipients": to_emails,
        }


async def send_event_ics_invite_emails(
    session: AsyncSession,
    event: GovernanceEvent,
    *,
    recipient_user_ids: Iterable[uuid.UUID],
    meeting_url: str,
) -> dict:
    """Email an acceptable .ics calendar invite with the LiveKit room link to verified recipients."""
    settings = get_settings()
    emails = await _verified_emails_for_users(session, recipient_user_ids)
    organizer = settings.RESEND_FROM or "noreply@neos.governance"
    ics_text = render_event_ics_invite(
        event,
        meeting_url=meeting_url,
        organizer_email=organizer,
        attendee_emails=emails,
    )
    ics_b64 = base64.b64encode(ics_text.encode("utf-8")).decode("ascii")
    subject = f"Invitation: {event.title} (NEOS Governance Meeting)"
    text_body = (
        f"You are invited to {event.title}.\n\n"
        f"Start (UTC): {event.start_at.isoformat()}\n"
        f"End (UTC): {event.end_at.isoformat()}\n"
        f"Join LiveKit Governance Room: {meeting_url}\n\n"
        "Accept the attached invite.ics to add this meeting to your calendar."
    )
    html_body = (
        f"<h2>{html.escape(event.title)}</h2>"
        f"<p><strong>Start (UTC):</strong> {html.escape(event.start_at.isoformat())}<br/>"
        f"<strong>End (UTC):</strong> {html.escape(event.end_at.isoformat())}</p>"
        f'<p><a href="{html.escape(meeting_url)}">Join LiveKit Governance Room</a></p>'
        "<p>Accept the attached <code>invite.ics</code> file to add this meeting to your calendar.</p>"
    )
    return await _send_via_resend(
        to_emails=emails,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        idempotency_key=f"meet-ics-{event.id}-{uuid.uuid4().hex[:8]}",
        attachments=[
            {
                "filename": "invite.ics",
                "content": ics_b64,
                "content_type": "text/calendar; method=REQUEST",
            }
        ],
    )


def build_meeting_recap_email(
    event: GovernanceEvent,
    ms: MeetingSession,
    segments: list[MeetingTranscriptSegment],
    drafts: list[MeetingActionDraft],
    *,
    meeting_url: str,
) -> tuple[str, str, str]:
    """Return (subject, text_body, html_body) with governance actions + speaker-attributed transcript."""
    subject = f"Meeting Recap & Governance Actions: {event.title}"

    action_lines_txt = []
    action_lines_html = []
    for d in drafts:
        audit_id = (d.result_payload or {}).get("audit_event_id") if isinstance(d.result_payload, dict) else None
        audit_suffix = f" [audit: {audit_id}]" if audit_id else ""
        action_lines_txt.append(f"- [{d.status.upper()}] ({d.mcp_tool_name}) {d.summary}{audit_suffix}")
        action_lines_html.append(
            f"<li><strong>[{html.escape(d.status.upper())}]</strong> "
            f"<code>{html.escape(d.mcp_tool_name)}</code> — {html.escape(d.summary)}"
            f"{f' <small>(audit: {html.escape(str(audit_id))})</small>' if audit_id else ''}</li>"
        )
    if not action_lines_txt:
        action_lines_txt.append("- No governance actions recorded during this meeting.")
        action_lines_html.append("<li>No governance actions recorded during this meeting.</li>")

    transcript_lines_txt = []
    transcript_lines_html = []
    if ms.transcript_enabled and segments:
        for seg in segments:
            transcript_lines_txt.append(f"[{seg.sequence_num}] {seg.speaker_name}: {seg.text}")
            transcript_lines_html.append(
                f"<p><strong>{html.escape(seg.speaker_name)}</strong> "
                f"<small>#{seg.sequence_num}</small>: {html.escape(seg.text)}</p>"
            )
    elif not ms.transcript_enabled:
        transcript_lines_txt.append("Transcript recording was disabled for this meeting.")
        transcript_lines_html.append("<p><em>Transcript recording was disabled for this meeting.</em></p>")
    else:
        transcript_lines_txt.append("No transcript segments were recorded.")
        transcript_lines_html.append("<p><em>No transcript segments were recorded.</em></p>")

    text_body = (
        f"Meeting Recap: {event.title}\n"
        f"Room: {ms.livekit_room_name}\n"
        f"Meeting Link: {meeting_url}\n\n"
        "=== Governance Actions ===\n"
        + "\n".join(action_lines_txt)
        + "\n\n=== Transcript ===\n"
        + "\n".join(transcript_lines_txt)
        + "\n"
    )
    html_body = (
        f"<h2>Meeting Recap: {html.escape(event.title)}</h2>"
        f'<p><a href="{html.escape(meeting_url)}">Open NEOS Meeting Record</a></p>'
        "<h3>Governance Actions</h3>"
        f"<ul>{''.join(action_lines_html)}</ul>"
        "<h3>Transcript</h3>"
        f"{''.join(transcript_lines_html)}"
    )
    return subject, text_body, html_body


async def send_meeting_recap_emails(
    session: AsyncSession,
    ms: MeetingSession,
    *,
    meeting_url: str,
) -> dict:
    """Email the meeting transcript + governance actions to all participants when a meeting ends."""
    event = await session.get(GovernanceEvent, ms.event_id)
    if event is None:
        return {"status": "event_missing", "recipient_count": 0, "recipients": []}

    segments = list(
        (
            await session.scalars(
                select(MeetingTranscriptSegment)
                .where(MeetingTranscriptSegment.meeting_session_id == ms.id)
                .order_by(MeetingTranscriptSegment.sequence_num.asc())
            )
        ).all()
    )
    drafts = list(
        (
            await session.scalars(
                select(MeetingActionDraft)
                .where(MeetingActionDraft.meeting_session_id == ms.id)
                .order_by(MeetingActionDraft.created_at.asc())
            )
        ).all()
    )
    rsvp_user_ids = list(
        (
            await session.scalars(
                select(EventRsvp.user_id).where(
                    EventRsvp.event_id == event.id,
                    EventRsvp.status.in_(("going", "maybe")),
                )
            )
        ).all()
    )

    participant_ids: set[uuid.UUID] = set(rsvp_user_ids)
    if ms.started_by_user_id:
        participant_ids.add(ms.started_by_user_id)
    for seg in segments:
        if seg.user_id:
            participant_ids.add(seg.user_id)
    for draft in drafts:
        participant_ids.add(draft.target_user_id)

    emails = await _verified_emails_for_users(session, participant_ids)
    subject, text_body, html_body = build_meeting_recap_email(
        event, ms, segments, drafts, meeting_url=meeting_url
    )
    result = await _send_via_resend(
        to_emails=emails,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        idempotency_key=f"meet-recap-{ms.id}",
    )
    return {
        **result,
        "subject": subject,
        "action_count": len(drafts),
        "segment_count": len(segments),
    }
