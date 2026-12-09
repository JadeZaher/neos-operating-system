"""JSON API blueprint for decision record management.

Blueprint: decisions_api_bp, url_prefix="/api/v1/decisions"

Provides read-only access to the governance decision log including
dissent records, semantic tags, and participant information.
Returns JSON responses only.
"""

from __future__ import annotations

import logging
import re
import uuid
import datetime as _dt
from typing import Optional

from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from neos_agent.db.models import (
    Agreement,
    DecisionDissentRecord,
    DecisionParticipant,
    DecisionRecord,
    DecisionSemanticTag,
    Proposal,
)
from neos_agent.api.helpers import require_auth, get_ecosystem_ids, get_authorized_ecosystem_ids, apply_ecosystem_name_filter, build_search_filter
from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.api.schemas.decisions import (
    DecisionDetail, DecisionListItem, DissentRecordSchema, ParticipantSchema, SemanticTagSchema,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Blueprint
# ---------------------------------------------------------------------------

decisions_api_bp = Blueprint("decisions_api", url_prefix="/api/v1/decisions")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------



def _escape_like(value: str) -> str:
    return re.sub(r"([%_\\])", r"\\\1", value)


def _decision_to_list_item(d: DecisionRecord) -> dict:
    return DecisionListItem(
        id=d.id,
        ecosystem_id=d.ecosystem_id,
        record_id=d.record_id,
        date=d.date,
        holding=d.holding,
        source_skill=d.source_skill,
        source_layer=d.source_layer,
        artifact_type=d.artifact_type,
        domain=d.domain,
        precedent_level=d.precedent_level,
        status=d.status,
        created_at=d.created_at,
    ).model_dump(mode="json")


def _decision_to_detail(d: DecisionRecord) -> dict:
    return DecisionDetail(
        id=d.id,
        record_id=d.record_id,
        date=d.date,
        holding=d.holding,
        source_skill=d.source_skill,
        source_layer=d.source_layer,
        domain=d.domain,
        precedent_level=d.precedent_level,
        status=d.status,
        created_at=d.created_at,
        ecosystem_id=d.ecosystem_id,
        ratio_decidendi=d.ratio_decidendi,
        obiter_dicta=d.obiter_dicta,
        deliberation_summary=d.deliberation_summary,
        artifact_type=d.artifact_type,
        artifact_reference=d.artifact_reference,
        source_proposal_id=d.source_proposal_id,
        source_agreement_id=d.source_agreement_id,
        overruled_by=d.overruled_by,
        superseded_by=d.superseded_by,
        related_records=d.related_records,
        review_date=d.review_date,
        recorder=d.recorder,
        recorder_role=d.recorder_role,
        verification_by=d.verification_by,
        verification_date=d.verification_date,
        updated_at=d.updated_at,
        dissent_records=[
            DissentRecordSchema(
                id=dr.id,
                objector=dr.objector,
                objection=dr.objection,
                resolution=dr.resolution,
                notes=dr.notes,
            )
            for dr in (d.dissent_records or [])
        ],
        participants=[
            ParticipantSchema(
                id=p.id,
                name=p.name,
                role=p.role,
                position=p.position,
            )
            for p in (d.participants or [])
        ],
        semantic_tags=[
            SemanticTagSchema(
                id=t.id,
                topic=t.topic,
                affected_parties=t.affected_parties,
                ecosystem_scope=t.ecosystem_scope,
                urgency_at_time=t.urgency_at_time,
                related_precedents=t.related_precedents,
            )
            for t in (d.semantic_tags or [])
        ],
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@decisions_api_bp.get("/")
async def list_decisions(request: Request):
    """GET /api/v1/decisions -- Paginated decision list with filtering.

    Query params: status, domain, source_layer,
    q (search record_id/holding),
    page (default 1), per_page (default 25, max 100).
    """
    member, err = require_auth(request)
    if err:
        return err

    eco_ids = get_ecosystem_ids(request)

    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = min(100, max(1, int(request.args.get("per_page", 25))))
    except (TypeError, ValueError):
        return json({"error": "Invalid pagination parameters"}, status=400)
    offset = (page - 1) * per_page

    async with request.app.ctx.db() as session:
        stmt = select(DecisionRecord).order_by(DecisionRecord.created_at.desc())

        stmt = restrict_to_ecosystems(stmt, DecisionRecord, eco_ids)
        stmt = apply_ecosystem_name_filter(stmt, DecisionRecord, request)

        status = request.args.get("status")
        if status:
            stmt = stmt.where(DecisionRecord.status == status)

        artifact_type = request.args.get("artifact_type")
        if artifact_type:
            stmt = stmt.where(DecisionRecord.artifact_type == artifact_type.strip().lower())

        domain = request.args.get("domain")
        if domain:
            pattern = f"%{_escape_like(domain)}%"
            stmt = stmt.where(DecisionRecord.domain.ilike(pattern))

        source_layer = request.args.get("source_layer")
        if source_layer:
            try:
                stmt = stmt.where(DecisionRecord.source_layer == int(source_layer))
            except ValueError:
                pass

        search = request.args.get("q")
        if search:
            stmt = stmt.where(build_search_filter(
                DecisionRecord, search, DecisionRecord.holding, DecisionRecord.record_id
            ))

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = await session.scalar(count_stmt) or 0

        stmt = stmt.offset(offset).limit(per_page)
        result = await session.execute(stmt)
        decisions = result.scalars().all()

    return json({
        "items": [_decision_to_list_item(d) for d in decisions],
        "total": total,
        "page": page,
        "per_page": per_page,
    })


@decisions_api_bp.get("/<decision_id:uuid>")
async def get_decision(request: Request, decision_id: uuid.UUID):
    """GET /api/v1/decisions/:id -- Decision detail with relationships.

    Eager-loads dissent_records, participants, semantic_tags.
    """
    member, err = require_auth(request)
    if err:
        return err

    eco_ids = get_authorized_ecosystem_ids(request)

    async with request.app.ctx.db() as session:
        stmt = (
            select(DecisionRecord)
            .options(
                selectinload(DecisionRecord.dissent_records),
                selectinload(DecisionRecord.participants),
                selectinload(DecisionRecord.semantic_tags),
            )
            .where(DecisionRecord.id == decision_id)
        )
        stmt = restrict_to_ecosystems(stmt, DecisionRecord, eco_ids)

        result = await session.execute(stmt)
        d = result.scalar_one_or_none()
        registered = await _registered_agreement(session, d) if d is not None else None

    if d is None:
        return json({"error": "Decision record not found"}, status=404)

    return json({**_decision_to_detail(d), "registered_agreement": registered})


async def _registered_agreement(session, decision: DecisionRecord) -> dict | None:
    """{id, agreement_id, title} of the agreement the decision's source proposal was registered as, else None."""
    if decision.source_proposal_id is None:
        return None
    row = (await session.execute(
        select(Agreement.id, Agreement.agreement_id, Agreement.title)
        .join(Proposal, Proposal.registered_agreement_id == Agreement.id)
        .where(Proposal.id == decision.source_proposal_id)
    )).first()
    return None if row is None else {"id": str(row.id), "agreement_id": row.agreement_id, "title": row.title}
