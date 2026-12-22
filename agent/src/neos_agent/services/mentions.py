"""Reusable @mention extraction and notification service for governance records.

Parses `@username` tags in agreements, proposals, shares, needs, and comments,
resolves matching active users, creates in-app EngagementInboxItem notifications,
and optionally dispatches email notifications via Resend when configured.
"""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import logging
import re
import uuid

import httpx
from sqlalchemy import func, select

from neos_agent.db.models import User
from neos_agent.db.models.engagement import EngagementEvent, EngagementInboxItem, NotificationContact
from neos_agent.services.engagement_providers import ProviderTransport, setting

logger = logging.getLogger(__name__)

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_.-]{2,64})")


def extract_mention_handles(text: str | None) -> list[str]:
    """Return deduplicated lowercase usernames tagged with `@handle` (ignoring emails)."""
    if not text:
        return []
    seen: list[str] = []
    for match in _MENTION_RE.finditer(text):
        handle = match.group(1).rstrip(".,;:!?").lower()
        if handle and handle not in seen:
            seen.append(handle)
    return seen


async def notify_mentions(
    session,
    *,
    text: str | None,
    source_kind: str,
    source_id: uuid.UUID,
    title: str,
    ecosystem_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None,
    settings=None,
    link_url: str | None = None,
) -> list[uuid.UUID]:
    """Resolve `@username` tags in `text`, create in-app inbox notifications, and best-effort email.

    Returns the list of notified user UUIDs. Caller is responsible for committing `session`
    (or this function flushes into the active transaction).
    """
    handles = extract_mention_handles(text)
    if not handles:
        return []

    users = (await session.scalars(
        select(User).where(
            User.disabled_at.is_(None),
            func.lower(User.username).in_(handles),
        )
    )).all()
    targets = [u for u in users if actor_user_id is None or u.id != actor_user_id]
    if not targets:
        return []

    target_ids = [u.id for u in targets]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    event = EngagementEvent(
        id=uuid.uuid4(),
        event_key=f"mention:{source_kind}:{source_id}:{uuid.uuid4().hex[:12]}",
        family="governance_mention",
        event_type="member_mentioned",
        actor_user_id=actor_user_id,
        ecosystem_id=ecosystem_id,
        source_kind=source_kind[:30],
        source_id=source_id,
        audience_user_ids=[str(uid) for uid in target_ids],
        occurred_at=now,
        fanout_complete=True,
    )
    session.add(event)
    await session.flush()

    for uid in target_ids:
        session.add(EngagementInboxItem(
            id=uuid.uuid4(),
            user_id=uid,
            event_id=event.id,
            reason_code=f"mentioned_in_{source_kind[:40]}",
            in_app_visible=True,
        ))

    if settings is not None and setting(settings, "RESEND_API_KEY", ""):
        contact_rows = (await session.scalars(
            select(NotificationContact).where(
                NotificationContact.user_id.in_(target_ids),
                NotificationContact.channel == "email",
                NotificationContact.revoked_at.is_(None),
                NotificationContact.suppressed_at.is_(None),
            ).order_by(NotificationContact.generation.desc())
        )).all()
        email_map: dict[uuid.UUID, str] = {}
        for row in contact_rows:
            if row.user_id not in email_map:
                email_map[row.user_id] = row.destination

        if email_map:
            from_addr = setting(settings, "RESEND_FROM", "") or "NEOS <notifications@neos.primusneo.com>"
            subject = f"You were tagged in a NEOS {source_kind}: {title[:120]}"
            body_text = f"You were tagged (@mention) in {source_kind} \"{title}\"." + (f"\n\nView: {link_url}" if link_url else "")
            body_html = (
                f"<div style='font-family:Inter,system-ui,sans-serif;max-width:600px;margin:0 auto;'>"
                f"<h3>You were tagged in NEOS</h3>"
                f"<p>You were mentioned in <strong>{escape(source_kind)}</strong>: {escape(title)}.</p>"
                + (f"<p><a href='{escape(link_url)}'>Open in NEOS</a></p>" if link_url else "")
                + "</div>"
            )
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), follow_redirects=False) as client:
                    transport = ProviderTransport(settings, client)
                    for uid, dest in email_map.items():
                        await transport.send(
                            "email",
                            {"from": from_addr, "to": [dest], "subject": subject, "text": body_text, "html": body_html},
                            f"mention-{event.id.hex}-{uid.hex[:8]}",
                        )
            except Exception:
                logger.warning("Best-effort mention email dispatch failed for %s %s", source_kind, source_id, exc_info=True)

    return target_ids
