"""Event alerts and declarative automation rules evaluated deterministically."""
from __future__ import annotations

import datetime as _dt
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.course_models import Quiz
from neos_agent.db.models import (
    AutomationRule,
    Ecosystem,
    EngagementEvent,
    EngagementInboxItem,
    EventAlert,
    GovernanceEvent,
    Member,
    Proposal,
    QuizAssignment,
)
from neos_agent.services import dates as _dates

ALERT_SOURCE_KINDS = frozenset({"event", "proposal", "agreement", "audit", "quiz_assignment"})
ALERT_CHANNELS = frozenset({"in_app", "email", "push"})

AUTOMATION_SCOPES = frozenset({"personal", "ecosystem"})
AUTOMATION_TRIGGERS = frozenset({
    "event_starting_soon",
    "commitment_due_soon",
    "proposal_entered_consent",
    "newcomer_joined",
    "quiz_assigned",
})
AUTOMATION_ACTIONS = frozenset({
    "send_notification",
    "create_event_alert",
    "digest_highlight",
    "outbound_webhook",
})


def serialize_alert(alert: EventAlert) -> dict:
    return {
        "id": str(alert.id),
        "user_id": str(alert.user_id),
        "ecosystem_id": str(alert.ecosystem_id) if alert.ecosystem_id else None,
        "source_kind": alert.source_kind,
        "source_id": str(alert.source_id),
        "title": alert.title,
        "remind_before_minutes": alert.remind_before_minutes,
        "channels": list(alert.channels or ["in_app"]),
        "fire_at": _dates.naive_utc(alert.fire_at).isoformat() + "Z",
        "fired_at": (_dates.naive_utc(alert.fired_at).isoformat() + "Z") if alert.fired_at else None,
        "status": alert.status,
    }


def serialize_rule(rule: AutomationRule) -> dict:
    return {
        "id": str(rule.id),
        "owner_user_id": str(rule.owner_user_id),
        "ecosystem_id": str(rule.ecosystem_id) if rule.ecosystem_id else None,
        "scope": rule.scope,
        "name": rule.name,
        "description": rule.description,
        "trigger_type": rule.trigger_type,
        "trigger_config": dict(rule.trigger_config or {}),
        "action_type": rule.action_type,
        "action_config": dict(rule.action_config or {}),
        "enabled": bool(rule.enabled),
        "last_triggered_at": (
            _dates.naive_utc(rule.last_triggered_at).isoformat() + "Z"
            if rule.last_triggered_at
            else None
        ),
        "trigger_count": int(rule.trigger_count or 0),
    }


async def _emit_inbox_notification(
    session: AsyncSession,
    *,
    event_key: str,
    user_id: uuid.UUID,
    ecosystem_id: uuid.UUID | None,
    source_kind: str,
    source_id: uuid.UUID,
    event_type: str,
    reason_code: str,
    now: _dt.datetime,
) -> bool:
    """Idempotently record an EngagementEvent + EngagementInboxItem for a user.

    Leaves ``fanout_complete=False`` and ``actor_user_id=None`` so the durable
    engagement worker can also queue external email/push deliveries without
    self-actor suppression.
    """
    existing = await session.scalar(
        select(EngagementEvent.id).where(EngagementEvent.event_key == event_key)
    )
    if existing is not None:
        return False

    ev = EngagementEvent(
        id=uuid.uuid4(),
        event_key=event_key,
        family="governance",
        event_type=event_type,
        actor_user_id=None,
        ecosystem_id=ecosystem_id,
        source_kind=source_kind,
        source_id=source_id,
        audience_user_ids=[str(user_id)],
        occurred_at=now,
        fanout_complete=False,
    )
    session.add(ev)
    await session.flush()

    inbox = EngagementInboxItem(
        id=uuid.uuid4(),
        user_id=user_id,
        event_id=ev.id,
        reason_code=reason_code,
        in_app_visible=True,
        created_at=now,
    )
    session.add(inbox)
    return True


async def _owner_active_ecosystems(session: AsyncSession, user_id: uuid.UUID) -> list[Member]:
    return list(
        (
            await session.scalars(
                select(Member).where(
                    Member.user_id == user_id,
                    Member.current_status == "active",
                )
            )
        ).all()
    )


async def preview_automation_rule(
    session: AsyncSession,
    rule: AutomationRule,
    *,
    now: _dt.datetime | None = None,
) -> dict:
    """Dry-run an automation rule against current upcoming events/commitments without writing.

    Fail-closed on multi-tenancy: restricts queries strictly to ecosystems where
    ``rule.owner_user_id`` is an active member (and for ``scope == 'ecosystem'``,
    additionally to ``rule.ecosystem_id``).
    """
    current = _dates.naive_utc(now or _dates.utc_now())
    lead_minutes = int((rule.trigger_config or {}).get("lead_minutes", 1440))
    window_end = current + _dt.timedelta(minutes=max(15, min(lead_minutes, 43200)))
    matches: list[dict] = []

    owner_members = await _owner_active_ecosystems(session, rule.owner_user_id)
    owner_eco_ids = {m.ecosystem_id for m in owner_members}
    if rule.ecosystem_id is not None:
        scoped_eco_ids = [rule.ecosystem_id] if rule.ecosystem_id in owner_eco_ids else []
    elif rule.scope == "ecosystem":
        scoped_eco_ids = []
    else:
        scoped_eco_ids = list(owner_eco_ids)

    if rule.trigger_type == "event_starting_soon":
        stmt = select(GovernanceEvent).where(
            GovernanceEvent.status == "scheduled",
            GovernanceEvent.start_at >= current,
            GovernanceEvent.start_at <= window_end,
        )
        stmt = restrict_to_ecosystems(stmt, GovernanceEvent, scoped_eco_ids, include_shared=False)
        allowed_types = (rule.trigger_config or {}).get("event_types")
        if allowed_types:
            stmt = stmt.where(GovernanceEvent.event_type.in_(allowed_types))
        for ev in (await session.execute(stmt.order_by(GovernanceEvent.start_at.asc()).limit(20))).scalars():
            matches.append({
                "source_kind": "event",
                "source_id": str(ev.id),
                "title": ev.title,
                "when": _dates.naive_utc(ev.start_at).isoformat() + "Z",
            })
    elif rule.trigger_type in {"commitment_due_soon", "proposal_entered_consent"}:
        stmt = select(Proposal).where(Proposal.status.in_(("advice", "consent")))
        stmt = restrict_to_ecosystems(stmt, Proposal, scoped_eco_ids)
        if rule.trigger_type == "proposal_entered_consent":
            stmt = stmt.where(Proposal.status == "consent")
        end_day = window_end.date()
        for prop in (await session.execute(stmt.limit(20))).scalars():
            due = prop.consent_deadline if prop.status == "consent" else prop.advice_deadline
            if rule.trigger_type == "proposal_entered_consent" or (due and current.date() <= due <= end_day):
                matches.append({
                    "source_kind": "proposal",
                    "source_id": str(prop.id),
                    "title": prop.title,
                    "when": due.isoformat() if due else current.date().isoformat(),
                })
    elif rule.trigger_type == "newcomer_joined":
        since = current - _dt.timedelta(minutes=max(60, lead_minutes))
        stmt = select(Member).where(
            Member.created_at >= since,
            Member.current_status.in_(("pending_consent", "active")),
        )
        stmt = restrict_to_ecosystems(stmt, Member, scoped_eco_ids, include_shared=False)
        for member in (await session.execute(stmt.limit(20))).scalars():
            matches.append({
                "source_kind": "member",
                "source_id": str(member.id),
                "title": f"{member.display_name} ({member.current_status})",
                "when": _dates.naive_utc(member.created_at).isoformat() + "Z" if member.created_at else current.isoformat() + "Z",
            })
    elif rule.trigger_type == "quiz_assigned":
        allowed_member_ids = [m.id for m in owner_members if m.ecosystem_id in set(scoped_eco_ids)]
        if allowed_member_ids:
            rows = (
                await session.execute(
                    select(QuizAssignment, Quiz)
                    .join(Quiz, Quiz.id == QuizAssignment.quiz_id)
                    .where(
                        QuizAssignment.member_id.in_(allowed_member_ids),
                        QuizAssignment.status == "assigned",
                    )
                    .limit(20)
                )
            ).all()
            for assignment, quiz in rows:
                matches.append({
                    "source_kind": "quiz_assignment",
                    "source_id": str(assignment.id),
                    "title": quiz.title,
                    "when": assignment.due_date.isoformat() if assignment.due_date else current.date().isoformat(),
                })

    return {
        "rule_id": str(rule.id),
        "rule_name": rule.name,
        "trigger_type": rule.trigger_type,
        "action_type": rule.action_type,
        "match_count": len(matches),
        "matches": matches,
    }


async def _user_can_receive_alert(session: AsyncSession, alert: EventAlert) -> bool:
    """Verify the alert owner is still authorized for the alert's ecosystem/source."""
    if alert.ecosystem_id is None:
        return True
    has_membership = await session.scalar(
        select(Member.id)
        .where(
            Member.user_id == alert.user_id,
            Member.ecosystem_id == alert.ecosystem_id,
            Member.current_status.in_(("active", "pending_consent")),
        )
        .limit(1)
    )
    if has_membership is not None:
        return True
    if alert.source_kind == "event":
        ev = await session.get(GovernanceEvent, alert.source_id)
        eco = await session.get(Ecosystem, alert.ecosystem_id)
        if ev is not None and ev.status != "cancelled" and ev.visibility == "public" and eco is not None and eco.visibility == "public":
            return True
    return False


async def evaluate_due_alerts_and_rules(
    session: AsyncSession,
    *,
    now: _dt.datetime | None = None,
) -> dict:
    """Fire due EventAlerts and evaluate enabled AutomationRules idempotently."""
    current = _dates.naive_utc(now or _dates.utc_now())
    fired_alerts = 0
    fired_rules = 0

    # 1. Fire pending EventAlerts whose fire_at <= now
    due_alerts = (
        await session.execute(
            select(EventAlert).where(
                EventAlert.status == "pending",
                EventAlert.fire_at <= current,
            )
        )
    ).scalars().all()
    for alert in due_alerts:
        if not await _user_can_receive_alert(session, alert):
            alert.status = "cancelled"
            continue
        emitted = await _emit_inbox_notification(
            session,
            event_key=f"calendar-alert:{alert.id}",
            user_id=alert.user_id,
            ecosystem_id=alert.ecosystem_id,
            source_kind=alert.source_kind,
            source_id=alert.source_id,
            event_type="calendar_alert_due",
            reason_code=f"alert:{alert.source_kind}:{alert.remind_before_minutes}m",
            now=current,
        )
        alert.status = "fired"
        alert.fired_at = current
        if emitted:
            fired_alerts += 1

    # 2. Evaluate enabled AutomationRules
    rules = (
        await session.execute(select(AutomationRule).where(AutomationRule.enabled.is_(True)))
    ).scalars().all()
    for rule in rules:
        preview = await preview_automation_rule(session, rule, now=current)
        if not preview["matches"]:
            continue
        rule_fired = False
        for match in preview["matches"]:
            emitted = await _emit_inbox_notification(
                session,
                event_key=f"automation:{rule.id}:{match['source_kind']}:{match['source_id']}",
                user_id=rule.owner_user_id,
                ecosystem_id=rule.ecosystem_id,
                source_kind=match["source_kind"],
                source_id=uuid.UUID(match["source_id"]),
                event_type=f"automation_{rule.trigger_type}",
                reason_code=f"automation:{rule.action_type}",
                now=current,
            )
            if emitted:
                rule_fired = True
                fired_rules += 1
        if rule_fired:
            rule.last_triggered_at = current
            rule.trigger_count = int(rule.trigger_count or 0) + 1
            if rule.action_type == "outbound_webhook":
                from neos_agent.db.models.webhooks import OutboundWebhook
                from neos_agent.services.outbound_webhooks import stage_webhook_deliveries

                raw_webhook_id = (rule.action_config or {}).get("webhook_id")
                if not raw_webhook_id or not isinstance(raw_webhook_id, str):
                    # Fail closed: outbound_webhook rules must bind an explicit webhook_id.
                    continue
                try:
                    parsed_wid = uuid.UUID(raw_webhook_id)
                except ValueError:
                    continue

                hook_stmt = select(OutboundWebhook).where(
                    OutboundWebhook.id == parsed_wid,
                    OutboundWebhook.owner_user_id == rule.owner_user_id,
                    OutboundWebhook.scope == rule.scope,
                )
                if rule.scope == "ecosystem":
                    hook_stmt = hook_stmt.where(OutboundWebhook.ecosystem_id == rule.ecosystem_id)
                owned_hook = await session.scalar(hook_stmt)
                if owned_hook is None:
                    continue

                await stage_webhook_deliveries(
                    session,
                    scope=rule.scope,
                    event_id=f"automation:{rule.id}:{current.isoformat()}",
                    event_type="automation.triggered",
                    payload={
                        "event": "automation.triggered",
                        "rule_id": str(rule.id),
                        "rule_name": rule.name,
                        "trigger_type": rule.trigger_type,
                        "ecosystem_id": str(rule.ecosystem_id) if rule.ecosystem_id else None,
                        "matches": preview["matches"][:10],
                        "triggered_at": current.isoformat() + "Z",
                    },
                    owner_user_id=rule.owner_user_id,
                    ecosystem_id=rule.ecosystem_id if rule.scope == "ecosystem" else None,
                    webhook_id=owned_hook.id,
                )

    return {"fired_alerts": fired_alerts, "fired_rules": fired_rules}
