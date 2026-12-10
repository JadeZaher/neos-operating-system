"""Background cron jobs for governance deadlines and maintenance."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


# Cron interval in seconds. Kept as a constant so tests / staging can
# override it. "Due" (reviews, audits, deadlines) is derived per request by
# services/next_steps, never by a job: the log-only deadline and compliance
# scans were deleted (G-Maint); only maintenance and the emergency sweep run.
CRON_INTERVAL_SECONDS = 3600
ALERT_EVAL_INTERVAL_SECONDS = 60


async def _evaluate_due_alerts(app):
    """Evaluate due calendar alerts and automation rules on a responsive sub-loop."""
    from neos_agent.services.automations import evaluate_due_alerts_and_rules

    try:
        async with app.ctx.db() as session:
            await evaluate_due_alerts_and_rules(session)
            await session.commit()
    except Exception as exc:
        logger.warning("Calendar alert/automation evaluation failed (%s)", type(exc).__name__)


async def _drain_bridge_notices(app):
    """Deliver due Bridge notice outbox rows on the responsive sub-loop."""
    from neos_agent.services.bridge_link import drain_bridge_notice_outbox

    try:
        async with app.ctx.db() as session:
            counts = await drain_bridge_notice_outbox(session)
            await session.commit()
            if counts.get("sent") or counts.get("failed"):
                logger.info("Bridge notice outbox drained: %s", counts)
    except Exception as exc:
        logger.warning("Bridge notice outbox drain failed (%s)", type(exc).__name__)


async def _drain_azoa_outbox(app):
    """Deliver pending opt-in AZOA enforcement outbox rows when globally enabled."""
    settings = getattr(app.ctx, "settings", None)
    if not getattr(settings, "AZOA_ENFORCEMENT_ENABLED", False):
        return
    from neos_agent.integrations.azoa import drain_azoa_outbox

    try:
        async with app.ctx.db() as session:
            stats = await drain_azoa_outbox(session)
            await session.commit()
            if stats.get("applied") or stats.get("failed"):
                logger.info("AZOA outbox drained: %s", stats)
    except Exception as exc:
        logger.warning("AZOA outbox drain failed (%s)", type(exc).__name__)


async def _advance_expired_rough_consensus(app):
    """Advance rough-consensus proposals whose confirmation window has expired."""
    from sqlalchemy import select
    from neos_agent.db.models import Proposal
    from neos_agent.services.act_gates import transition_proposal

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        async with app.ctx.db() as session:
            candidates = (await session.execute(
                select(Proposal).where(
                    Proposal.status == "consent",
                    Proposal.rough_consensus_confirm_ends_at.is_not(None),
                    Proposal.rough_consensus_confirm_ends_at <= now,
                )
            )).scalars().all()
            if not candidates:
                return
            advanced = 0
            for prop in candidates:
                prev_status = prop.status
                await transition_proposal(session, prop, to=None, caller=None)
                if prop.status != prev_status:
                    advanced += 1
            if advanced:
                await session.commit()
                logger.info("Advanced %d expired rough-consensus proposals", advanced)
    except Exception as exc:
        logger.warning("Expired rough-consensus check failed (%s)", type(exc).__name__)


async def run_cron_loop(app):
    """Main cron loop -- runs due alerts and outbox drains every 60s and maintenance hourly."""
    logger.info("Cron service started")
    elapsed = 0.0
    while True:
        try:
            tick = min(float(CRON_INTERVAL_SECONDS), float(ALERT_EVAL_INTERVAL_SECONDS))
            await asyncio.sleep(tick)
            elapsed += tick
            await _evaluate_due_alerts(app)
            await _drain_bridge_notices(app)
            await _drain_azoa_outbox(app)
            await _advance_expired_rough_consensus(app)
            if elapsed >= float(CRON_INTERVAL_SECONDS):
                elapsed = 0.0
                await _cleanup_expired_sessions(app)
                await _auto_revert_emergencies(app)
                from neos_agent.services.matching import cleanup_private_discovery
                await cleanup_private_discovery(app.ctx.db)
        except asyncio.CancelledError:
            logger.info("Cron service stopping")
            break
        except Exception as exc:
            logger.warning("Cron job error (%s)", type(exc).__name__)


async def _cleanup_expired_sessions(app):
    """Remove expired auth sessions and challenges."""
    from sqlalchemy import delete, exists, select
    from neos_agent.db.models import AgentToken, AuthSession, AuthChallenge
    now = datetime.now(timezone.utc)
    try:
        async with app.ctx.db() as session:
            # A session an agent token points to stays as that token's history (the token already died with it).
            referenced = exists(select(AgentToken.id).where(AgentToken.auth_session_id == AuthSession.id))
            result = await session.execute(
                delete(AuthSession).where(AuthSession.expires_at < now, ~referenced)
            )
            if result.rowcount:
                logger.info("Cleaned up %d expired sessions", result.rowcount)
            result = await session.execute(
                delete(AuthChallenge).where(
                    (AuthChallenge.expires_at < now) | (AuthChallenge.used.is_(True))
                )
            )
            if result.rowcount:
                logger.info("Cleaned up %d expired challenges", result.rowcount)
            await session.commit()
    except Exception as exc:
        logger.warning("Session cleanup failed (%s)", type(exc).__name__)


async def _auto_revert_emergencies(app):
    """Emergency sweep: expired timers open -> half_open (Recovery); unsigned declarations lapse after the co-sign window.

    Recovery never auto-closes: past its window the API reports "review overdue" to stewards.
    Rationale and locking: api/AGENTS.md "Emergency and exit".
    """
    from sqlalchemy import or_, and_, select
    from neos_agent.db.models import EmergencyState
    # Local import to avoid the API layer pulling in cron at startup.
    from neos_agent.api.emergency import (
        COSIGN_WINDOW_HOURS, STATE_OPEN, STATE_PENDING,
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        async with app.ctx.db() as session:
            scan_stmt = select(EmergencyState.id).where(or_(
                and_(
                    EmergencyState.state == STATE_OPEN,
                    EmergencyState.auto_revert_at.is_not(None),
                    EmergencyState.auto_revert_at < now,
                ),
                and_(
                    EmergencyState.state == STATE_PENDING,
                    EmergencyState.declared_at < now - timedelta(hours=COSIGN_WINDOW_HOURS),
                ),
            ))
            candidate_ids = [row[0] for row in (await session.execute(scan_stmt)).all()]
            changed = 0
            for eid in candidate_ids:
                if await _lock_and_revert(session, eid, now):
                    changed += 1
            if changed:
                await session.commit()
                logger.info("Emergency sweep moved %d emergencies", changed)
    except Exception as exc:
        logger.warning("Emergency auto-revert check failed (%s)", type(exc).__name__)


async def _lock_and_revert(session, emergency_id, now) -> bool:
    """Row-lock one emergency (SKIP LOCKED), re-check it, and apply the timed move; False when nothing was due."""
    from sqlalchemy import select
    from neos_agent.db.models import EmergencyState
    from neos_agent.api.emergency import STATE_OPEN, begin_recovery, expire_if_stale, naive_utc
    try:
        stmt = (
            select(EmergencyState)
            .where(EmergencyState.id == emergency_id)
            .with_for_update(skip_locked=True)
        )
        emergency = (await session.execute(stmt)).scalar_one_or_none()
        if emergency is None:
            return False
        if expire_if_stale(emergency, now):
            logger.info("Emergency %s lapsed without a co-signer", emergency.id)
            return True
        revert_at = naive_utc(emergency.auto_revert_at)
        if emergency.state != STATE_OPEN or revert_at is None or revert_at >= now:
            return False
        begin_recovery(emergency, now, trigger="auto_revert_timer")
        logger.info("Emergency %s auto-reverted open->half_open (timer expired at %s)", emergency.id, revert_at)
        return True
    except Exception as exc:
        logger.warning("Auto-revert lock-and-transition failed for %s (%s)", emergency_id, type(exc).__name__)
        return False
