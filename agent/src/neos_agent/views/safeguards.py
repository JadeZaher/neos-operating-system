"""Governance safeguards & health monitoring views (Layer VII).

Blueprint: safeguards_bp, url_prefix="/dashboard/safeguards"

AI-powered capture risk detection, governance health metrics,
and audit trail viewing.
"""

from __future__ import annotations

import logging
import uuid
from sanic import Blueprint, html
from sanic.request import Request
from sqlalchemy import select, func

from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import GovernanceHealthAudit
from neos_agent.services.health import AUDIT_PUBLISHED
from neos_agent.views._rendering import render, parse_pagination, get_selected_ecosystem_ids, get_scoped_entity, retired_write

logger = logging.getLogger(__name__)

safeguards_bp = Blueprint("safeguards", url_prefix="/dashboard/safeguards")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _apply_filters(stmt, request: Request, eco_ids=None):
    """Scope to the selected ecosystems; none selected means no rows (fails closed, as the API)."""
    return restrict_to_ecosystems(stmt, GovernanceHealthAudit, eco_ids or [])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@safeguards_bp.get("/")
async def dashboard(request: Request):
    """GET /dashboard/safeguards -- safeguards overview with health metrics."""
    eco_ids = get_selected_ecosystem_ids(request)
    try:
        async with request.app.ctx.db() as session:
            # Get the latest audit
            latest_stmt = select(GovernanceHealthAudit).where(
                GovernanceHealthAudit.status == AUDIT_PUBLISHED  # a draft is never "the latest audit"
            ).order_by(GovernanceHealthAudit.audit_date.desc())
            latest_stmt = _apply_filters(latest_stmt, request, eco_ids)
            latest_stmt = latest_stmt.limit(1)
            latest_result = await session.execute(latest_stmt)
            latest_audit = latest_result.scalar_one_or_none()

            # Get recent audits for trend
            recent_stmt = select(GovernanceHealthAudit).order_by(
                GovernanceHealthAudit.audit_date.desc()
            )
            recent_stmt = _apply_filters(recent_stmt, request, eco_ids)
            recent_stmt = recent_stmt.limit(10)
            recent_result = await session.execute(recent_stmt)
            recent_audits = recent_result.scalars().all()

            # Total audits count
            count_base = select(func.count()).select_from(GovernanceHealthAudit)
            count_base = _apply_filters(count_base, request, eco_ids)
            total = await session.scalar(count_base) or 0
    except Exception as exc:
        logger.warning("Failed to load safeguards dashboard (%s)", type(exc).__name__)
        latest_audit = None
        recent_audits = []
        total = 0

    content = await render(
        "dashboard/safeguards/dashboard.html",
        request=request,
        latest_audit=latest_audit,
        recent_audits=recent_audits,
        total=total,
        active_page="safeguards",
    )
    return html(content)


@safeguards_bp.get("/audits")
async def list_audits(request: Request):
    """GET /dashboard/safeguards/audits -- list all governance health audits."""
    eco_ids = get_selected_ecosystem_ids(request)
    offset, limit = parse_pagination(request)
    try:
        async with request.app.ctx.db() as session:
            stmt = select(GovernanceHealthAudit).order_by(
                GovernanceHealthAudit.audit_date.desc()
            )
            stmt = _apply_filters(stmt, request, eco_ids)
            count_stmt = select(func.count()).select_from(stmt.subquery())
            total = await session.scalar(count_stmt) or 0

            stmt = stmt.offset(offset).limit(limit)
            result = await session.execute(stmt)
            audits = result.scalars().all()
    except Exception as exc:
        logger.warning("Failed to load audits list (%s)", type(exc).__name__)
        audits = []
        total = 0

    content = await render(
        "dashboard/safeguards/audits.html",
        request=request,
        audits=audits,
        total=total,
        offset=offset,
        limit=limit,
        active_page="safeguards",
    )
    return html(content)


@safeguards_bp.get("/audits/<audit_id:uuid>")
async def audit_detail(request: Request, audit_id: uuid.UUID):
    """GET /dashboard/safeguards/audits/{id} -- audit detail."""
    try:
        async with request.app.ctx.db() as session:
            audit = await get_scoped_entity(session, GovernanceHealthAudit, audit_id, request)
            if audit is None:
                content = await render(
                    "dashboard/safeguards/dashboard.html",
                    request=request,
                    latest_audit=None,
                    recent_audits=[],
                    error="Audit not found.",
                    active_page="safeguards",
                )
                return html(content, status=404)
    except Exception as exc:
        logger.warning("Failed to load audit detail (%s)", type(exc).__name__)
        content = await render(
            "dashboard/safeguards/dashboard.html",
            request=request,
            latest_audit=None,
            recent_audits=[],
            error="Failed to load audit.",
            active_page="safeguards",
        )
        return html(content, status=500)

    content = await render(
        "dashboard/safeguards/audit_detail.html",
        request=request,
        audit=audit,
        active_page="safeguards",
    )
    return html(content)


@safeguards_bp.post("/audits")
async def request_audit(request: Request):
    """POST /dashboard/safeguards/audits -- retired (410): writes happen in the app."""
    return retired_write(request, "/safeguards/audits")
