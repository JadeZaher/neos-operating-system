"""Dashboard JSON API blueprint.

Blueprint: dashboard_api_bp, url_prefix="/api/v1/dashboard"

Returns structured JSON for the dashboard summary cards and recent
activity feed. Mirrors the query logic from views/dashboard.py but
returns DashboardSummary JSON instead of rendered HTML.
"""

from __future__ import annotations

import logging
import uuid

from sanic import Blueprint
from sanic.request import Request
from sanic.response import JSONResponse, json as json_response
from sqlalchemy import func, select

from neos_agent.db.models import (
    Agreement,
    DecisionRecord,
    Domain,
    Member,
    Proposal,
)
from neos_agent.api.helpers import (
    apply_ecosystem_filter,
    get_ecosystem_ids,
    require_auth,
)
from neos_agent.services.member_lifecycle import counts_as_member
from neos_agent.api.schemas import ActivityItem, DashboardSummary, SummaryCard

logger = logging.getLogger(__name__)

dashboard_api_bp = Blueprint("dashboard_api", url_prefix="/api/v1/dashboard")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------



async def _summary_counts(session, ecosystem_ids=None) -> dict:
    """Gather aggregate counts for the dashboard summary cards."""

    def _eco_filter(stmt, model):
        return apply_ecosystem_filter(stmt, model, ecosystem_ids or [])

    agreement_count = await session.scalar(
        _eco_filter(select(func.count()).select_from(Agreement), Agreement)
    )
    member_count = await session.scalar(
        _eco_filter(select(func.count()).select_from(Member).where(counts_as_member()), Member)
    )
    domain_count = await session.scalar(
        _eco_filter(select(func.count()).select_from(Domain), Domain)
    )
    proposal_count = await session.scalar(
        _eco_filter(select(func.count()).select_from(Proposal), Proposal)
    )
    decision_count = await session.scalar(
        _eco_filter(select(func.count()).select_from(DecisionRecord), DecisionRecord)
    )

    # Proposals grouped by status
    prop_stmt = select(Proposal.status, func.count()).group_by(Proposal.status)
    prop_stmt = _eco_filter(prop_stmt, Proposal)
    proposal_by_status_rows = (await session.execute(prop_stmt)).all()
    proposals_by_status = {row[0]: row[1] for row in proposal_by_status_rows}

    # Agreements grouped by status
    agr_stmt = select(Agreement.status, func.count()).group_by(Agreement.status)
    agr_stmt = _eco_filter(agr_stmt, Agreement)
    agreement_by_status_rows = (await session.execute(agr_stmt)).all()
    agreements_by_status = {row[0]: row[1] for row in agreement_by_status_rows}

    return {
        "agreements": agreement_count or 0,
        "members": member_count or 0,
        "domains": domain_count or 0,
        "proposals": proposal_count or 0,
        "decisions": decision_count or 0,
        "proposals_by_status": proposals_by_status,
        "agreements_by_status": agreements_by_status,
    }


async def _recent_activity(session, ecosystem_ids=None, limit: int = 10) -> list[dict]:
    """Return the most recent governance actions across entity types."""
    activities: list[dict] = []

    # Recent proposals
    prop_stmt = select(Proposal).order_by(Proposal.created_at.desc()).limit(limit)
    prop_stmt = apply_ecosystem_filter(prop_stmt, Proposal, ecosystem_ids or [])
    proposals = (await session.execute(prop_stmt)).scalars().all()
    for p in proposals:
        activities.append({
            "type": "proposal",
            "title": p.title,
            "status": p.status,
            "timestamp": p.created_at,
            "id": str(p.id),
            "label": f"Proposal: {p.title}",
        })

    # Recent agreements
    agr_stmt = select(Agreement).order_by(Agreement.created_at.desc()).limit(limit)
    agr_stmt = apply_ecosystem_filter(agr_stmt, Agreement, ecosystem_ids or [])
    agreements = (await session.execute(agr_stmt)).scalars().all()
    for a in agreements:
        activities.append({
            "type": "agreement",
            "title": a.title,
            "status": a.status,
            "timestamp": a.created_at,
            "id": str(a.id),
            "label": f"Agreement: {a.title}",
        })

    # Recent decisions
    dec_stmt = select(DecisionRecord).order_by(DecisionRecord.created_at.desc()).limit(limit)
    dec_stmt = apply_ecosystem_filter(
        dec_stmt, DecisionRecord, ecosystem_ids or []
    )
    decisions = (await session.execute(dec_stmt)).scalars().all()
    for d in decisions:
        activities.append({
            "type": "decision",
            "title": d.holding or d.record_id,
            "status": d.status,
            "timestamp": d.created_at,
            "id": str(d.id),
            "label": f"Decision: {d.record_id}",
        })

    # Sort by timestamp descending, take first `limit`
    activities.sort(key=lambda a: a["timestamp"], reverse=True)
    return activities[:limit]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@dashboard_api_bp.get("/summary")
async def dashboard_summary(request: Request) -> JSONResponse:
    """GET /api/v1/dashboard/summary -- return DashboardSummary JSON."""
    member, err = require_auth(request)
    if err:
        return err

    ecosystem_ids = get_ecosystem_ids(request)
    if not ecosystem_ids:
        return json_response(
            {"error": "No authorized ecosystem scope was selected"},
            status=403,
        )

    try:
        async with request.app.ctx.db() as session:
            counts = await _summary_counts(session, ecosystem_ids=ecosystem_ids)
            raw_activity = await _recent_activity(session, ecosystem_ids=ecosystem_ids, limit=10)
    except Exception as exc:
        logger.warning("Failed to load dashboard summary data (%s)", type(exc).__name__)
        return json_response(
            {"error": "Dashboard summary is temporarily unavailable"},
            status=500,
        )

    cards = [
        SummaryCard(
            label="Agreements",
            value=counts["agreements"],
            href="/agreements",
            breakdown=counts.get("agreements_by_status"),
        ),
        SummaryCard(
            label="Proposals",
            value=counts["proposals"],
            href="/proposals",
            breakdown=counts.get("proposals_by_status"),
        ),
        SummaryCard(label="Members", value=counts["members"], href="/members"),
        SummaryCard(label="Domains", value=counts["domains"], href="/domains"),
        SummaryCard(label="Decisions", value=counts["decisions"], href="/decisions"),
    ]

    activity_items = [
        ActivityItem(
            id=a["id"],
            type=a["type"],
            title=a["title"],
            status=a["status"],
            timestamp=a["timestamp"],
            label=a["label"],
            href=f"/{a['type']}s/{a['id']}",
        )
        for a in raw_activity
    ]

    summary = DashboardSummary(cards=cards, activity=activity_items)
    return json_response(summary.model_dump(mode="json"))
