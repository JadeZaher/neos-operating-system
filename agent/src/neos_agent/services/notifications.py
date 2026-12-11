"""Push notification service using Web Push (VAPID)."""
import asyncio
import json
import logging

from neos_agent.config import get_settings
from neos_agent.services.engagement_providers import (
    NoRedirectSession,
    validate_push_destination,
)

logger = logging.getLogger(__name__)


def _vapid_sub(subject_or_email: str | None) -> str:
    """Normalize a VAPID `sub` claim without double-prefixing `mailto:`."""
    cleaned = (subject_or_email or "").strip()
    if not cleaned:
        return "mailto:neos@example.com"
    lowered = cleaned.lower()
    if lowered.startswith("mailto:") or lowered.startswith("https://"):
        return cleaned
    return f"mailto:{cleaned}"


async def send_push_notification(
    endpoint: str,
    p256dh_key: str,
    auth_key: str,
    title: str,
    body: str,
    url: str | None = None,
    vapid_private_key: str | None = None,
    vapid_email: str | None = None,
    *,
    resolver=None,
    timeout: float = 15.0,
) -> bool:
    """Validate destination safely and send a Web Push notification. Returns True on success."""
    try:
        from pywebpush import webpush
    except ImportError:
        logger.warning("pywebpush not installed — push notifications disabled")
        return False

    if not vapid_private_key:
        logger.debug("No VAPID_PRIVATE_KEY configured — skipping push")
        return False

    try:
        await validate_push_destination(endpoint, p256dh_key, auth_key, resolver=resolver)
    except (ValueError, OSError):
        logger.warning("Rejected invalid or private Web Push subscription endpoint")
        return False

    subscription_info = {
        "endpoint": endpoint,
        "keys": {"p256dh": p256dh_key, "auth": auth_key},
    }
    payload = json.dumps({"title": title, "body": body, "url": url})
    bounded_timeout = min(20.0, max(1.0, float(timeout)))
    claims = {"sub": _vapid_sub(vapid_email)}

    def _dispatch_sync() -> None:
        transport = NoRedirectSession()
        try:
            webpush(
                subscription_info=subscription_info,
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims=claims,
                timeout=bounded_timeout,
                requests_session=transport,
            )
        finally:
            transport.close()

    try:
        await asyncio.wait_for(asyncio.to_thread(_dispatch_sync), timeout=bounded_timeout + 2.0)
        return True
    except Exception as exc:
        logger.error("Push notification failed (%s)", type(exc).__name__)
        return False


async def notify_members(
    db_session,
    ecosystem_id,
    notification_type: str,
    title: str,
    body: str,
    url: str | None = None,
    *,
    vapid_private_key: str | None = None,
    vapid_email: str | None = None,
    settings=None,
):
    """Send push notifications to all subscribed members in an ecosystem."""
    from sqlalchemy import select
    from neos_agent.db.models import PushSubscription, Member

    cfg = settings if settings is not None else get_settings()
    resolved_key = (
        vapid_private_key
        if vapid_private_key is not None
        else ((getattr(cfg, "VAPID_PRIVATE_KEY", "") or "").strip() or None)
    )
    resolved_subject = (
        vapid_email
        if vapid_email is not None
        else ((getattr(cfg, "VAPID_SUBJECT", "") or "").strip() or None)
    )

    result = await db_session.execute(
        select(PushSubscription)
        .join(Member, PushSubscription.member_id == Member.id)
        .where(
            Member.ecosystem_id == ecosystem_id,
            PushSubscription.enabled.is_(True),
            PushSubscription.revoked_by_admin_at.is_(None),
        )
    )
    subscriptions = result.scalars().all()

    sent = 0
    for sub in subscriptions:
        # Check if member wants this notification type
        types = sub.notification_types or {}
        if not types.get(notification_type, True):  # default to True if not set
            continue
        success = await send_push_notification(
            endpoint=sub.endpoint,
            p256dh_key=sub.p256dh_key,
            auth_key=sub.auth_key,
            title=title,
            body=body,
            url=url,
            vapid_private_key=resolved_key,
            vapid_email=resolved_subject,
        )
        if success:
            sent += 1

    logger.info("Sent %d/%d push notifications for %s", sent, len(subscriptions), notification_type)
    return sent
