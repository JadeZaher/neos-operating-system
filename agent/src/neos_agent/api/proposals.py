"""JSON API blueprint for proposal management (ACT process).

Blueprint: proposals_api_bp, url_prefix="/api/v1/proposals"

Manages the full lifecycle of governance proposals through the three
ACT phases: Advice gathering, Consent rounds, and Test periods.
Returns JSON responses only.
"""

from __future__ import annotations

import logging
import uuid
import datetime as _dt

from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from neos_agent.db.models import (
    AdviceEntry,
    AdviceLog,
    Agreement,
    ConsentParticipant,
    ConsentRecord,
    GovernanceHealthAudit,
    Member,
    Proposal,
    ProposalAlternative,
    ProposalTemperaturePoll,
    ProposalTemplate,
    TestReport,
    TestSuccessCriterion,
)
from neos_agent.api.errors import ApiError, get_scoped_or_404
from neos_agent.api.guards import authenticated, caller_in
from neos_agent.api.helpers import apply_ecosystem_name_filter, build_search_filter, get_ecosystem_ids, parse_pagination, serialize_shared_ecosystem_ids
from neos_agent.api.policy import (
    can_manage_proposal,
    can_participate,
    can_register_agreement,
    can_set_advice_deadline,
    is_active_member_in,
    is_consent_pending_in,
    is_proposal_author,
    is_steward_in,
)
from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.services.dates import aoe_today  # G-Maint: the one date rule
from neos_agent.services.act_gates import (
    MANAGE_DENIED,
    ActOutcome,
    address_consent_objection,
    call_rough_consensus,
    consent_position,
    current_position,
    created_after_newest,
    flag_unheard_power,
    normalize_act_policy,
    proposal_gate_status,
    proposal_next_moves,
    ratification_confirmers,
    record_consent_position,
    refuse_pending_member,
    reports_since_revision,
    require_participant,
    transition_proposal,
    withdraw_consent_position,
)
from neos_agent.api.agreements import register_ratified_proposal
from neos_agent.api.schemas.proposals import (
    AdviceEntryCreateRequest,
    AdviceEntrySchema,
    AdviceLogSchema,
    ConsentParticipantSchema,
    ConsentPositionRequest,
    ConsentRecordSchema,
    ProposalCreateRequest,
    ProposalDetail,
    ProposalListItem,
    ProposalUpdateRequest,
    StatusTransitionRequest,
    TestReportCreateRequest,
    TestReportSchema,
    TestSuccessCriterionSchema,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Blueprint
# ---------------------------------------------------------------------------

proposals_api_bp = Blueprint("proposals_api", url_prefix="/api/v1/proposals")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _escape_like(value: str) -> str:
    """Escape special characters for SQL LIKE patterns."""
    return value.replace("%", "\\%").replace("_", "\\_")


# Manage rule: see api/AGENTS.md "Proposal authorship and manage rule" (MANAGE_DENIED lives with the engine).
SELF_ADVICE_DENIED = "The proposer gathers advice and cannot advise their own proposal"
ADVICE_CLOSED = "Advice can only be given while the proposal is in advice"
TEST_CLOSED = "Test reports can only be filed while the proposal is in test"
# ProposalForm offers these ACT decision modes; see api/AGENTS.md "One gate vocabulary".
DECISION_TYPES = ("consent", "consensus", "rough_consensus")
TEMPERATURE_SIGNALS = ("strong_support", "can_live_with", "concern")
ALTERNATIVE_STATUSES = ("open", "integrated", "selected", "declined")

GENESIS_PLAN_TEMPLATE_SLUG = "genesis-plan"
GENESIS_PLAN_TEMPLATE_FIELDS = [
    {"key": "problem_or_opportunity", "label": "What problem or opportunity does this address?", "required": True},
    {"key": "proposed_solution", "label": "What is the proposed change or solution?", "required": True},
    {"key": "affected_domain", "label": "Which domain or circle is affected?", "required": True},
    {"key": "impacted_parties", "label": "Who is impacted and how were they consulted?", "required": True},
    {"key": "alignment_with_agreements", "label": "How does this align with or amend existing agreements?", "required": True},
    {"key": "resources_and_stewardship", "label": "What resources, roles, or stewardship are needed?", "required": False},
    {"key": "success_criteria", "label": "How will we test and measure whether this works?", "required": True},
]


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC).replace(tzinfo=None)


async def _caller_member_ids(session, request: Request) -> list[uuid.UUID]:
    """All Member IDs owned by the authenticated user (for room-draft author visibility)."""
    user = getattr(request.ctx, "user", None)
    if user is not None:
        ids = list((await session.execute(
            select(Member.id).where(Member.user_id == user.id)
        )).scalars().all())
        if ids:
            return ids
    member = getattr(request.ctx, "member", None)
    return [member.id] if member is not None else []


def _apply_room_quarantine(stmt, caller_member_ids: list[uuid.UUID]):
    """Centralized room-draft quarantine: unaccepted room drafts are visible ONLY to their author."""
    if caller_member_ids:
        return stmt.where(or_(
            Proposal.from_room.is_(False),
            Proposal.room_accepted_at.is_not(None),
            Proposal.proposer_member_id.in_(caller_member_ids),
        ))
    return stmt.where(or_(
        Proposal.from_room.is_(False),
        Proposal.room_accepted_at.is_not(None),
    ))


async def _get_visible_proposal_or_404(session, request: Request, proposal_id: uuid.UUID, *, options=()):
    """Load a scoped proposal and enforce room-draft quarantine (404 to non-authors until accepted)."""
    proposal = await get_scoped_or_404(
        session, request, Proposal, proposal_id, options=options, label="Proposal",
    )
    if proposal.from_room and proposal.room_accepted_at is None:
        caller = await caller_in(session, request, proposal.ecosystem_id)
        if caller is None or proposal.proposer_member_id != caller.id:
            raise ApiError(404, "Proposal not found")
    return proposal


async def _ensure_genesis_plan_template(session, ecosystem_id: uuid.UUID) -> ProposalTemplate:
    """Seed the built-in 7-question 'genesis-plan' template for `ecosystem_id` on demand."""
    existing = await session.scalar(
        select(ProposalTemplate).where(
            ProposalTemplate.ecosystem_id == ecosystem_id,
            ProposalTemplate.slug == GENESIS_PLAN_TEMPLATE_SLUG,
        )
    )
    if existing is not None:
        return existing
    tpl = ProposalTemplate(
        id=uuid.uuid4(),
        ecosystem_id=ecosystem_id,
        slug=GENESIS_PLAN_TEMPLATE_SLUG,
        name="Genesis Plan Proposal",
        proposal_type="policy",
        description="Structured 7-question Genesis Plan template for clear, testable ecosystem proposals.",
        fields=list(GENESIS_PLAN_TEMPLATE_FIELDS),
        is_active=True,
    )
    session.add(tpl)
    await session.flush()
    return tpl


async def _validate_template_answers(
    session,
    ecosystem_id: uuid.UUID,
    template_id: uuid.UUID | None,
    template_answers: dict | None,
) -> tuple[uuid.UUID | None, dict | None]:
    if template_id is None:
        return None, template_answers if isinstance(template_answers, dict) else None
    tpl = await session.scalar(
        select(ProposalTemplate).where(
            ProposalTemplate.id == template_id,
            ProposalTemplate.ecosystem_id == ecosystem_id,
            ProposalTemplate.is_active.is_(True),
        )
    )
    if tpl is None:
        raise ApiError(400, "Proposal template not found or inactive in this ecosystem")
    if not isinstance(template_answers, dict):
        raise ApiError(400, "template_answers must be a JSON object when template_id is provided")
    missing = []
    for field_def in (tpl.fields or []):
        if isinstance(field_def, dict) and field_def.get("required"):
            key = field_def.get("key")
            val = template_answers.get(key)
            if val is None or (isinstance(val, str) and not val.strip()):
                missing.append(key)
    if missing:
        raise ApiError(
            400,
            f"Missing required template answers: {', '.join(missing)}",
            {"missing_fields": missing},
        )
    return tpl.id, template_answers


def _serialize_template(t: ProposalTemplate) -> dict:
    return {
        "id": str(t.id),
        "ecosystem_id": str(t.ecosystem_id),
        "slug": t.slug,
        "name": t.name,
        "proposal_type": t.proposal_type,
        "description": t.description,
        "fields": list(t.fields or []),
        "is_active": t.is_active,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def _serialize_alternative(alt: ProposalAlternative, author_name: str | None = None) -> dict:
    return {
        "id": str(alt.id),
        "ecosystem_id": str(alt.ecosystem_id),
        "proposal_id": str(alt.proposal_id),
        "author_member_id": str(alt.author_member_id),
        "author_name": author_name,
        "title": alt.title,
        "proposed_change": alt.proposed_change,
        "rationale": alt.rationale,
        "status": alt.status,
        "created_at": alt.created_at.isoformat() if alt.created_at else None,
    }
# Agreements a proposal may be governed by or amend: those in force.
IN_FORCE_AGREEMENT_STATUSES = ("active", "under_review")
# Members decide on the text from consent on; see api/AGENTS.md "ACT integrity (G-ACT)".
EDITABLE_STAGES = frozenset({"draft", "advice"})
PROPOSAL_LOCKED = ("A proposal can only be edited in draft or advice: members decide on its text from consent on. "
                   "Send it back for revision to change it")


def _attach_caller_flags(payload: dict, caller: Member | None, proposal: Proposal) -> None:
    """Caller standing in the proposal's ecosystem: participate vs manage."""
    payload["caller_role"] = caller.role if caller else None
    payload["caller_can_conduct"] = can_participate(caller, proposal)
    payload["caller_can_manage"] = can_manage_proposal(caller, proposal)
    payload["caller_is_proposer"] = is_proposal_author(caller, proposal)
    # Reads but cannot take part until they consent to the ecosystem's agreements (the page says so).
    payload["caller_consent_pending"] = is_consent_pending_in(caller, proposal.ecosystem_id)


def _detail_options() -> tuple:
    """Eager loads the detail payload reads (async sessions cannot lazy-load)."""
    return (
        selectinload(Proposal.advice_logs).selectinload(AdviceLog.entries),
        selectinload(Proposal.consent_records).selectinload(ConsentRecord.participants),
        selectinload(Proposal.test_reports).selectinload(TestReport.success_criteria),
    )


async def _reload_for_detail(session, proposal_id: uuid.UUID) -> Proposal:
    """The proposal with every relationship the detail payload reads."""
    statement = select(Proposal).where(Proposal.id == proposal_id).options(*_detail_options())
    return (await session.execute(statement)).scalar_one()


def _apply_filters(stmt, request: Request, eco_ids: list[uuid.UUID]):
    """Apply query-param filters to a Proposal select statement (no ecosystems -> no rows)."""
    stmt = restrict_to_ecosystems(stmt, Proposal, eco_ids)
    stmt = apply_ecosystem_name_filter(stmt, Proposal, request)

    phase = request.args.get("phase")
    if phase:
        stmt = stmt.where(Proposal.status == phase)

    proposal_type = request.args.get("type")
    if proposal_type:
        stmt = stmt.where(Proposal.type == proposal_type)

    domain = request.args.get("domain")
    if domain:
        stmt = stmt.where(
            Proposal.affected_domain.ilike(f"%{_escape_like(domain)}%")
        )

    urgency = request.args.get("urgency")
    if urgency:
        stmt = stmt.where(Proposal.urgency == urgency)

    search = request.args.get("q")
    if search:
        stmt = stmt.where(build_search_filter(
            Proposal, search, Proposal.title, Proposal.proposal_id
        ))

    return stmt




def _proposal_to_list_item(p: Proposal) -> ProposalListItem:
    """Convert a Proposal ORM instance to a ProposalListItem schema."""
    return ProposalListItem(
        id=p.id,
        ecosystem_id=p.ecosystem_id,
        proposal_id=p.proposal_id,
        type=p.type,
        decision_type=p.decision_type,
        title=p.title,
        version=p.version,
        status=p.status,
        proposer=p.proposer,
        proposer_member_id=getattr(p, "proposer_member_id", None),
        affected_domain=p.affected_domain,
        urgency=p.urgency,
        created_at=p.created_at,
    )


def _advice_entry_to_schema(e: AdviceEntry) -> AdviceEntrySchema:
    """Convert an AdviceEntry ORM instance to schema."""
    return AdviceEntrySchema(
        id=e.id,
        advisor=e.advisor,
        member_id=e.member_id,
        role=e.role,
        ethos=e.ethos,
        advice_type=getattr(e, "advice_type", None),
        content=e.advice_text,
        concerns=None,
        date=e.date,
    )


def _advice_log_to_schema(log: AdviceLog) -> AdviceLogSchema:
    """Convert an AdviceLog ORM instance (with entries loaded) to schema."""
    return AdviceLogSchema(
        id=log.id,
        advice_window_start=log.advice_window_start,
        advice_window_end=log.advice_window_end,
        urgency=log.urgency,
        summary=log.summary,
        proposer_modifications=log.proposer_modifications,
        entries=[_advice_entry_to_schema(e) for e in log.entries],
    )


def _consent_participant_to_schema(cp: ConsentParticipant) -> ConsentParticipantSchema:
    """Convert a ConsentParticipant ORM instance to schema."""
    return ConsentParticipantSchema(
        id=cp.id,
        member_name=cp.name,
        member_id=cp.member_id,
        position=cp.position,
        objection_text=cp.reason,
        integration_attempted=None,
        integration_outcome=None,
        date=None,
    )


def _consent_record_to_schema(cr: ConsentRecord) -> ConsentRecordSchema:
    """Convert a ConsentRecord ORM instance (with participants loaded) to schema."""
    return ConsentRecordSchema(
        id=cr.id,
        consent_mode=cr.consent_mode,
        weighting_model=cr.weighting_model,
        facilitator=cr.facilitator,
        date=cr.date,
        quorum_required=cr.quorum_required,
        quorum_met=cr.quorum_met,
        outcome=cr.outcome,
        escalation_level=cr.escalation_level,
        participants=[_consent_participant_to_schema(cp) for cp in cr.participants],
    )


def _test_criterion_to_schema(tc: TestSuccessCriterion) -> TestSuccessCriterionSchema:
    """Convert a TestSuccessCriterion ORM instance to schema."""
    return TestSuccessCriterionSchema(
        id=tc.id,
        criterion=tc.criterion,
        metric=None,
        baseline=None,
        target=None,
        actual=None,
        met=tc.met,
    )


def _test_report_to_schema(tr: TestReport) -> TestReportSchema:
    """Convert a TestReport ORM instance (with criteria loaded) to schema."""
    return TestReportSchema(
        id=tr.id,
        test_start_date=tr.test_start_date,
        test_end_date=tr.test_end_date,
        outcome=tr.outcome,
        observations=tr.observations,
        midpoint_findings=tr.midpoint_findings,
        modifications=tr.modifications,
        next_action=tr.next_action,
        success_criteria_summary=tr.success_criteria_summary,
        success_criteria=[_test_criterion_to_schema(tc) for tc in tr.success_criteria],
        reporter_member_id=tr.reporter_member_id,
    )


def _proposal_to_detail(p: Proposal) -> ProposalDetail:
    """Convert a Proposal ORM instance (with relationships loaded) to ProposalDetail."""
    return ProposalDetail(
        id=p.id,
        proposal_id=p.proposal_id,
        type=p.type,
        decision_type=p.decision_type,
        title=p.title,
        version=p.version,
        status=p.status,
        proposer=p.proposer,
        proposer_member_id=getattr(p, "proposer_member_id", None),
        affected_domain=p.affected_domain,
        urgency=p.urgency,
        created_at=p.created_at,
        ecosystem_id=p.ecosystem_id,
        shared_ecosystem_ids=p.shared_ecosystem_ids,
        co_sponsors=p.co_sponsors,
        impacted_parties=p.impacted_parties,
        proposed_change=p.proposed_change,
        rationale=p.rationale,
        created_date=p.created_date,
        advice_deadline=p.advice_deadline,
        consent_deadline=p.consent_deadline,
        test_duration=p.test_duration,
        updated_at=p.updated_at,
        act_policy=p.act_policy,
        governing_agreement_id=p.governing_agreement_id,
        amends_agreement_id=p.amends_agreement_id,
        registered_agreement_id=p.registered_agreement_id,
        advice_logs=[_advice_log_to_schema(log) for log in _oldest_first(p.advice_logs)],
        consent_records=[_consent_record_to_schema(cr) for cr in _oldest_first(p.consent_records)],
        test_reports=[_test_report_to_schema(tr) for tr in _oldest_first(p.test_reports)],
    )


def _oldest_first(rows: list) -> list:
    """Sub-records in creation order, so the last consent record is the one the gate reads."""
    return sorted(rows, key=lambda row: row.created_at or _dt.datetime.min)


async def _agreement_brief(session, agreement_id: uuid.UUID | None) -> dict | None:
    """id, key, title, status and version of a linked agreement (None when unlinked or gone)."""
    if agreement_id is None:
        return None
    agreement = await session.scalar(select(Agreement).where(Agreement.id == agreement_id))
    if agreement is None:
        return None
    return {
        "id": str(agreement.id),
        "agreement_id": agreement.agreement_id,
        "title": agreement.title,
        "status": agreement.status,
        "version": agreement.version,
    }


async def _attach_gate_context(session, proposal: Proposal, payload: dict) -> None:
    """Attach the effective ACT gates, policy, and the governing / amended / registered agreement briefs."""
    gates = await proposal_gate_status(session, proposal)
    payload["gates"] = gates
    # act_policy = the effective policy (own declaration, inherited, or
    # default); own_act_policy = what is actually stored on the proposal
    # (None means it inherits). gates.policy_source says which applies.
    payload["own_act_policy"] = payload.get("act_policy")
    payload["act_policy"] = gates["policy"]
    for key in ("governing_agreement", "amends_agreement", "registered_agreement"):
        brief = await _agreement_brief(session, getattr(proposal, f"{key}_id"))
        if brief is not None:
            payload[key] = brief


async def _attach_reporter_names(session, payload: dict) -> None:
    """Name each test report's reporter (one IN query)."""
    ids = {report["reporter_member_id"] for report in payload["test_reports"] if report.get("reporter_member_id")}
    if not ids:
        return
    names = dict((await session.execute(
        select(Member.id, Member.display_name).where(Member.id.in_([uuid.UUID(i) for i in ids]))
    )).all())
    for report in payload["test_reports"]:
        if report.get("reporter_member_id"):
            report["reporter_name"] = names.get(uuid.UUID(report["reporter_member_id"]))


async def _caller_position(session, proposal: Proposal, caller: Member | None) -> dict | None:
    """The caller's position in the latest consent record, as the consent tab shows it."""
    row = await current_position(session, proposal, caller)
    return None if row is None else {"position": consent_position(row.position), "reason": row.reason}


async def _caller_contributions(session, proposal: Proposal, caller: Member | None) -> tuple[bool, bool]:
    """(advised in the current advice round, filed a test report since the latest send-back): the page's done states."""
    if caller is None:
        return False, False
    latest_log = await session.scalar(
        select(AdviceLog.id).where(AdviceLog.proposal_id == proposal.id).order_by(AdviceLog.created_at.desc()).limit(1)
    )
    advised = latest_log is not None and bool(await session.scalar(select(func.count(AdviceEntry.id)).where(
        AdviceEntry.advice_log_id == latest_log, AdviceEntry.member_id == caller.id,
    )))
    # A report on an earlier version is history: the same cut the test gate counts.
    filed = any(row.reporter_member_id == caller.id for row in await reports_since_revision(session, proposal))
    return advised, filed


async def _proposal_detail_payload(session, proposal: Proposal, caller: Member | None,
                                   outcome: ActOutcome | None = None) -> dict:
    """Detail JSON: gates and linked agreements, the ACT outcome when one ran, caller standing, position and moves."""
    payload = _proposal_to_detail(proposal).model_dump(mode="json")
    from neos_agent.services.node_admin import support_provenance
    payload["support_provenance"] = await support_provenance(session, proposal)
    await _attach_gate_context(session, proposal, payload)
    await _attach_reporter_names(session, payload)
    if outcome is not None:
        outcome.attach(payload)
    _attach_caller_flags(payload, caller, proposal)
    payload["allowed_next"] = proposal_next_moves(proposal, payload["gates"], caller, today=aoe_today())  # G-Maint
    payload["caller_position"] = await _caller_position(session, proposal, caller)
    payload["caller_has_advised"], payload["caller_has_reported"] = await _caller_contributions(session, proposal, caller)
    payload["caller_can_register"] = (
        proposal.status == "ratified"
        and proposal.registered_agreement_id is None
        and can_register_agreement(caller, proposal)
    )
    # Who confirms ratification, so the page names them instead of "another steward".
    payload["ratification_confirmers"] = [
        {"id": str(member.id), "display_name": member.display_name}
        for member in (await ratification_confirmers(session, proposal) if proposal.status == "test" else [])
    ]
    payload["from_room"] = bool(getattr(proposal, "from_room", False))
    payload["room_accepted_at"] = proposal.room_accepted_at.isoformat() if proposal.room_accepted_at else None
    payload["template_id"] = str(proposal.template_id) if proposal.template_id else None
    payload["template_answers"] = proposal.template_answers
    payload["rough_consensus_called_at"] = (
        proposal.rough_consensus_called_at.isoformat() if proposal.rough_consensus_called_at else None
    )
    payload["rough_consensus_caller_id"] = (
        str(proposal.rough_consensus_caller_id) if proposal.rough_consensus_caller_id else None
    )
    payload["rough_consensus_rationale"] = proposal.rough_consensus_rationale
    payload["rough_consensus_confirm_ends_at"] = (
        proposal.rough_consensus_confirm_ends_at.isoformat() if proposal.rough_consensus_confirm_ends_at else None
    )
    return payload


async def _validate_linked_agreement(session, proposal_ecosystem_id: uuid.UUID, agreement_id: uuid.UUID | None,
                                     label: str) -> str | None:
    """A governing or amended agreement must exist in the proposal's own ecosystem and be in force."""
    if agreement_id is None:
        return None
    agreement = await session.scalar(select(Agreement).where(Agreement.id == agreement_id))
    if agreement is None:
        return f"{label} not found"
    if agreement.ecosystem_id != proposal_ecosystem_id:
        return f"The {label.lower()} must belong to the proposal's ecosystem"
    if agreement.status not in IN_FORCE_AGREEMENT_STATUSES:
        return f"The {label.lower()} must be in force (active); this one is {agreement.status}"
    return None


def _validate_decision_type(decision_type: str | None) -> None:
    """Only the modes the engine applies; the old advice/autocratic labels decided nothing."""
    if decision_type is not None and decision_type not in DECISION_TYPES:
        raise ApiError(400, "Decision type must be consent, consensus, or rough_consensus", {"allowed": list(DECISION_TYPES)})


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@proposals_api_bp.get("/")
@authenticated
async def list_proposals(request: Request):
    """GET /api/v1/proposals -- Paginated proposal list with filtering.

    Query params: phase, type, domain, urgency, q, page (default 1), per_page (default 25, max 100).
    Returns JSON: {"items": [...], "total": N, "page": P, "per_page": PP}
    """
    page = parse_pagination(request)  # default 25 like every other list (was 20), on purpose

    async with request.app.ctx.db() as session:
        stmt = select(Proposal).order_by(Proposal.created_at.desc())
        stmt = _apply_filters(stmt, request, get_ecosystem_ids(request))
        stmt = _apply_room_quarantine(stmt, await _caller_member_ids(session, request))
        total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        proposals = (await session.execute(stmt.offset(page.offset).limit(page.per_page))).scalars().all()

        from neos_agent.services.node_admin import support_provenance
        items = []
        for proposal in proposals:
            item = _proposal_to_list_item(proposal).model_dump(mode="json")
            item["support_provenance"] = await support_provenance(session, proposal)
            items.append(item)
    return json({"items": items, "total": total, "page": page.page, "per_page": page.per_page})


@proposals_api_bp.get("/<proposal_id:uuid>")
@authenticated
async def get_proposal(request: Request, proposal_id: uuid.UUID):
    """GET /api/v1/proposals/:id -- Proposal detail with nested relationships, gates and caller standing."""
    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(
            session, request, proposal_id, options=_detail_options(),
        )
        caller = await caller_in(session, request, proposal.ecosystem_id)
        return json(await _proposal_detail_payload(session, proposal, caller))


@proposals_api_bp.post("/")
@authenticated
async def create_proposal(request: Request):
    """POST /api/v1/proposals -- Create a new proposal.

    Accepts JSON: ProposalCreateRequest
    Returns JSON: ProposalDetail with 201 status.
    """
    body = request.json or {}
    try:
        create_req = ProposalCreateRequest(**body)
    except Exception as e:
        raise ApiError(400, f"Invalid request: {e}") from None

    proposal_id_str = f"PROP-{uuid.uuid4().hex[:8].upper()}"

    _validate_decision_type(create_req.decision_type)

    async with request.app.ctx.db() as session:
        if create_req.ecosystem_id not in get_ecosystem_ids(request):
            # A pending newcomer is told why (CONSENT_PENDING) instead of a bare "access denied".
            await refuse_pending_member(session, await caller_in(session, request, create_req.ecosystem_id),
                                        create_req.ecosystem_id)
            raise ApiError(403, "Access denied to this ecosystem")
        for agreement_id, label in ((create_req.governing_agreement_id, "Governing agreement"),
                                    (create_req.amends_agreement_id, "Amended agreement")):
            link_error = await _validate_linked_agreement(session, create_req.ecosystem_id, agreement_id, label)
            if link_error:
                raise ApiError(400, link_error)
        # The caller is the author; the proposer text may still name someone
        # else (proposing on their behalf) and defaults to the caller's name.
        author = await caller_in(session, request, create_req.ecosystem_id)
        proposer_text = (create_req.proposer or "").strip() or (author.display_name if author else None)
        raw_template_id = body.get("template_id")
        parsed_template_id = None
        if raw_template_id not in (None, ""):
            try:
                parsed_template_id = uuid.UUID(str(raw_template_id))
            except ValueError:
                raise ApiError(400, "template_id must be a valid UUID") from None
        validated_tpl_id, validated_tpl_answers = await _validate_template_answers(
            session, create_req.ecosystem_id, parsed_template_id, body.get("template_answers"),
        )
        raw_act_policy = body.get("act_policy") if isinstance(body.get("act_policy"), dict) else (
            create_req.act_policy.model_dump() if create_req.act_policy else None
        )
        proposal = Proposal(
            id=uuid.uuid4(),
            ecosystem_id=create_req.ecosystem_id,
            shared_ecosystem_ids=serialize_shared_ecosystem_ids(create_req.shared_ecosystem_ids),
            proposal_id=proposal_id_str,
            type=create_req.type,
            decision_type=create_req.decision_type,
            title=create_req.title,
            version="1.0",
            status="draft",
            proposer=proposer_text,
            proposer_member_id=author.id if author else None,
            affected_domain=create_req.affected_domain,
            urgency=create_req.urgency or "standard",
            proposed_change=create_req.proposed_change,
            rationale=create_req.rationale,
            created_date=_dt.date.today(),
            advice_deadline=create_req.advice_deadline,
            # Gates stay undeclared (NULL) unless the request declares them —
            # undeclared proposals inherit from the governing agreement.
            act_policy=normalize_act_policy(raw_act_policy) if raw_act_policy is not None else None,
            governing_agreement_id=create_req.governing_agreement_id,
            amends_agreement_id=create_req.amends_agreement_id,
            template_id=validated_tpl_id,
            template_answers=validated_tpl_answers,
        )
        session.add(proposal)
        await session.commit()

        proposal = await _reload_for_detail(session, proposal.id)
        return json(await _proposal_detail_payload(session, proposal, author), status=201)


@proposals_api_bp.put("/<proposal_id:uuid>")
@authenticated
async def update_proposal(request: Request, proposal_id: uuid.UUID):
    """PUT /api/v1/proposals/:id -- Update non-None fields of a proposal (only in draft or advice; 409 after).

    Accepts JSON: ProposalUpdateRequest
    Returns JSON: ProposalDetail
    """
    body = request.json or {}
    try:
        update_req = ProposalUpdateRequest(**body)
    except Exception as e:
        raise ApiError(400, f"Invalid request: {e}") from None

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        if not can_manage_proposal(caller, proposal):
            raise ApiError(403, MANAGE_DENIED)

        # Update non-None fields. act_policy / governing_agreement_id use
        # explicit-null semantics: present-and-null CLEARS the declaration so
        # the proposal inherits its gates from the governing agreement.
        update_data = update_req.model_dump(exclude_none=True)
        new_deadline = update_data.get("advice_deadline")
        if new_deadline is not None and new_deadline != proposal.advice_deadline \
                and not can_set_advice_deadline(caller, proposal):
            raise ApiError(403, "Only the proposer can change the advice deadline.", {"code": "ADVICE_DEADLINE_AUTHOR_ONLY"})
        if proposal.status not in EDITABLE_STAGES and _changes_anything(proposal, update_data, body):
            raise ApiError(409, PROPOSAL_LOCKED, {"status": proposal.status})
        _validate_decision_type(update_req.decision_type)
        if "act_policy" in body:
            raw_act = body.get("act_policy") if isinstance(body.get("act_policy"), dict) else (
                update_req.act_policy.model_dump() if update_req.act_policy else None
            )
            update_data["act_policy"] = normalize_act_policy(raw_act) if raw_act is not None else None
        if "template_id" in body or "template_answers" in body:
            raw_tid = body.get("template_id", proposal.template_id)
            parsed_tid = None
            if raw_tid not in (None, ""):
                try:
                    parsed_tid = raw_tid if isinstance(raw_tid, uuid.UUID) else uuid.UUID(str(raw_tid))
                except ValueError:
                    raise ApiError(400, "template_id must be a valid UUID") from None
            answers = body.get("template_answers", proposal.template_answers)
            validated_tid, validated_answers = await _validate_template_answers(
                session, proposal.ecosystem_id, parsed_tid, answers,
            )
            update_data["template_id"] = validated_tid
            update_data["template_answers"] = validated_answers
        for name, label in (("governing_agreement_id", "Governing agreement"),
                            ("amends_agreement_id", "Amended agreement")):
            if name not in body:
                continue
            value = getattr(update_req, name)
            if value != getattr(proposal, name):
                link_error = await _validate_linked_agreement(session, proposal.ecosystem_id, value, label)
                if link_error:
                    raise ApiError(400, link_error)
            update_data[name] = value
        if "shared_ecosystem_ids" in update_data:
            update_data["shared_ecosystem_ids"] = serialize_shared_ecosystem_ids(
                update_req.shared_ecosystem_ids
            )
        for field, value in update_data.items():
            setattr(proposal, field, value)

        await session.commit()

        proposal = await _reload_for_detail(session, proposal_id)
        return json(await _proposal_detail_payload(session, proposal, caller))


@proposals_api_bp.post("/<proposal_id:uuid>/status")
@authenticated
async def transition_status(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/status -- Manual ACT move through the transition engine.

    Accepts JSON: {"status": "advice", "note": "..."} (the note is required to send a proposal back).
    Moves and gates: services/act_gates.py PROPOSAL_LIFECYCLE (non-terminal statuses may move to withdrawn).
    Returns JSON: ProposalDetail plus auto_transitions (and decision_record_id when minted).
    """
    body = request.json or {}
    if not body.get("status"):
        raise ApiError(400, "\"status\" field is required")
    try:
        move_req = StatusTransitionRequest(**body)
    except Exception as e:
        raise ApiError(400, f"Invalid request: {e}") from None
    new_status = move_req.status

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        current = proposal.status
        outcome = await transition_proposal(session, proposal, to=new_status, caller=caller, note=move_req.note)
        # Opening a room-draft proposal for advice ends quarantine so the ecosystem can see it.
        if proposal.from_room and proposal.room_accepted_at is None and outcome.status != "draft":
            proposal.room_accepted_at = _utcnow()
        await session.commit()

        logger.info("Proposal %s status: %s -> %s", proposal_id, current, outcome.status)

        proposal = await _reload_for_detail(session, proposal_id)
        return json(await _proposal_detail_payload(session, proposal, caller, outcome))


@proposals_api_bp.get("/<proposal_id:uuid>/advice")
@authenticated
async def get_advice(request: Request, proposal_id: uuid.UUID):
    """GET /api/v1/proposals/:id/advice -- Advice logs with entries.

    Returns JSON: {"advice_logs": [...]}
    """
    async with request.app.ctx.db() as session:
        await _get_visible_proposal_or_404(session, request, proposal_id)
        stmt = (
            select(AdviceLog)
            .where(AdviceLog.proposal_id == proposal_id)
            .options(selectinload(AdviceLog.entries))
            .order_by(AdviceLog.created_at.desc())
        )
        logs = (await session.execute(stmt)).scalars().all()

    return json({"advice_logs": [_advice_log_to_schema(log).model_dump(mode="json") for log in logs]})


@proposals_api_bp.post("/<proposal_id:uuid>/advice")
@authenticated
async def submit_advice(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/advice -- Add an advice entry.

    If no AdviceLog exists for this proposal, creates one first.
    Accepts JSON: AdviceEntryCreateRequest
    Returns JSON: AdviceLogSchema plus gates and auto_transitions, 201.
    """
    body = request.json or {}
    try:
        create_req = AdviceEntryCreateRequest(**body)
    except Exception as e:
        raise ApiError(400, f"Invalid request: {e}") from None
    advice_text = (create_req.content or "").strip()
    if not advice_text:
        # A blank entry would still count toward the advice gate and could
        # auto-advance the proposal.
        raise ApiError(400, "Advice text is required")

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        # A row here must be active (403 CONSENT_PENDING for a pending one); no row keeps the shared-ecosystem path.
        await require_participant(session, proposal, caller, row_optional=True)
        if is_proposal_author(caller, proposal):
            raise ApiError(409, SELF_ADVICE_DENIED)
        if proposal.status != "advice":
            raise ApiError(409, ADVICE_CLOSED, {"status": proposal.status})
        # Advisor identity comes from the caller, never the request body. A
        # shared-ecosystem advisor has no row here, so use their session member.
        advisor = caller or request.ctx.member
        advisor_name = advisor.display_name

        # Find or create advice log. ``new_round`` opens a fresh round —
        # rounds are the unit the declared advice gate counts.
        log_stmt = (
            select(AdviceLog)
            .where(AdviceLog.proposal_id == proposal_id)
            .order_by(AdviceLog.created_at.desc())
            .limit(1)
        )
        advice_log = (await session.execute(log_stmt)).scalar_one_or_none()

        if advice_log is None or create_req.new_round:
            advice_log = AdviceLog(
                id=uuid.uuid4(),
                proposal_id=proposal_id,
                advice_window_start=_dt.date.today(),
                advice_window_end=proposal.advice_deadline,
                urgency=proposal.urgency,
                **await created_after_newest(session, AdviceLog, proposal_id),
            )
            session.add(advice_log)
            await session.flush()

        session.add(AdviceEntry(
            id=uuid.uuid4(),
            advice_log_id=advice_log.id,
            advisor=advisor_name,
            member_id=advisor.id,
            role=create_req.role,
            ethos=create_req.ethos,
            date=_dt.date.today(),
            advice_text=advice_text,
            integration_status="pending",
        ))
        await session.flush()

        outcome = await transition_proposal(session, proposal, caller=caller)
        await session.commit()

        stmt = (
            select(AdviceLog)
            .where(AdviceLog.id == advice_log.id)
            .options(selectinload(AdviceLog.entries))
        )
        advice_log = (await session.execute(stmt)).scalar_one()

    payload = _advice_log_to_schema(advice_log).model_dump(mode="json")
    return json(outcome.attach(payload, gates=True), status=201)


@proposals_api_bp.get("/<proposal_id:uuid>/consent")
@authenticated
async def get_consent(request: Request, proposal_id: uuid.UUID):
    """GET /api/v1/proposals/:id/consent -- Consent records with participants.

    Returns JSON: {"consent_records": [...]}
    """
    async with request.app.ctx.db() as session:
        await _get_visible_proposal_or_404(session, request, proposal_id)
        stmt = (
            select(ConsentRecord)
            .where(ConsentRecord.proposal_id == proposal_id)
            .options(selectinload(ConsentRecord.participants))
            .order_by(ConsentRecord.created_at.desc())
        )
        records = (await session.execute(stmt)).scalars().all()

    return json({"consent_records": [_consent_record_to_schema(cr).model_dump(mode="json") for cr in records]})


@proposals_api_bp.post("/<proposal_id:uuid>/consent")
@authenticated
async def submit_consent(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/consent -- Record or change the caller's consent position.

    One position per member, owned by member id: a second call replaces the first. The
    participant is always the caller's row in the proposal's ecosystem (403 otherwise); a
    body member_name is ignored. Only while the proposal is in consent.
    Accepts JSON: ConsentPositionRequest
    Returns JSON: ConsentRecordSchema plus gates and auto_transitions, 201.
    """
    body = request.json or {}
    try:
        create_req = ConsentPositionRequest(**body)
    except Exception as e:
        raise ApiError(400, f"Invalid request: {e}") from None

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        # The caller's own row in the proposal's ecosystem (can_participate, 403 otherwise; no shared-ecosystem fallback).
        record, outcome = await record_consent_position(
            session, proposal, member=caller, position=create_req.position, reason=create_req.objection_text,
        )
        await session.commit()
        payload = await _consent_record_payload(session, record.id)
    return json(outcome.attach(payload, gates=True), status=201)


@proposals_api_bp.delete("/<proposal_id:uuid>/consent")
@authenticated
async def withdraw_consent(request: Request, proposal_id: uuid.UUID):
    """DELETE /api/v1/proposals/:id/consent -- Withdraw the caller's own position (lifts their objection).

    The row stays in the record as "withdrawn". Returns JSON: ConsentRecordSchema plus gates and auto_transitions.
    """
    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        record, outcome = await withdraw_consent_position(session, proposal, member=caller)
        await session.commit()
        payload = await _consent_record_payload(session, record.id)
    return json(outcome.attach(payload, gates=True))


async def _consent_record_payload(session, record_id: uuid.UUID) -> dict:
    """One consent record with its participants, serialized."""
    statement = select(ConsentRecord).where(ConsentRecord.id == record_id).options(selectinload(ConsentRecord.participants))
    record = (await session.execute(statement)).scalar_one()
    return _consent_record_to_schema(record).model_dump(mode="json")


@proposals_api_bp.get("/<proposal_id:uuid>/test")
@authenticated
async def get_test_reports(request: Request, proposal_id: uuid.UUID):
    """GET /api/v1/proposals/:id/test -- Test reports with success criteria.

    Returns JSON: {"test_reports": [...]}
    """
    async with request.app.ctx.db() as session:
        await _get_visible_proposal_or_404(session, request, proposal_id)
        stmt = (
            select(TestReport)
            .where(TestReport.proposal_id == proposal_id)
            .options(selectinload(TestReport.success_criteria))
            .order_by(TestReport.created_at.desc())
        )
        reports = (await session.execute(stmt)).scalars().all()

    return json({"test_reports": [_test_report_to_schema(tr).model_dump(mode="json") for tr in reports]})


@proposals_api_bp.post("/<proposal_id:uuid>/test")
@authenticated
async def submit_test_report(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/test -- Submit a test report.

    Accepts JSON: TestReportCreateRequest
    Returns JSON: TestReportSchema plus gates, auto_transitions (and decision_record_id when minted), 201.
    """
    body = request.json or {}
    try:
        create_req = TestReportCreateRequest(**body)
    except Exception as e:
        raise ApiError(400, f"Invalid request: {e}") from None

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        await require_participant(session, proposal, caller, row_optional=True)  # as advice: a pending row is 403
        if proposal.status != "test":
            raise ApiError(409, TEST_CLOSED, {"status": proposal.status})

        report = TestReport(
            id=uuid.uuid4(),
            proposal_id=proposal_id,
            test_start_date=_dt.date.today(),
            observations=create_req.observations,
            outcome=(create_req.outcome or "").strip().lower(),
            reporter_member_id=(caller or request.ctx.member).id,
        )
        session.add(report)
        await session.flush()

        for sc in create_req.success_criteria:
            session.add(TestSuccessCriterion(
                id=uuid.uuid4(),
                test_report_id=report.id,
                criterion=sc.criterion,
                met=sc.met,
                evidence=sc.evidence,
            ))
        await session.flush()

        outcome = await transition_proposal(session, proposal, caller=caller)
        await session.commit()

        stmt = (
            select(TestReport)
            .where(TestReport.id == report.id)
            .options(selectinload(TestReport.success_criteria))
        )
        report = (await session.execute(stmt)).scalar_one()

    payload = _test_report_to_schema(report).model_dump(mode="json")
    return json(outcome.attach(payload, gates=True), status=201)


@proposals_api_bp.post("/<proposal_id:uuid>/register-agreement")
@authenticated
async def register_agreement(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/register-agreement -- A steward registers a ratified proposal as an agreement.

    Amends `amends_agreement_id` (new text, new version) when set, else creates an active agreement.
    Returns JSON: ProposalDetail with `registered_agreement`, 201.
    """
    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        agreement = await register_ratified_proposal(session, proposal, caller=caller)
        await session.commit()
        logger.info("Proposal %s registered as agreement %s", proposal_id, agreement.agreement_id)
        proposal = await _reload_for_detail(session, proposal_id)
        return json(await _proposal_detail_payload(session, proposal, caller), status=201)


# ---------------------------------------------------------------------------
# Wave 2: Structured Templates, Counter-Proposals, Humming, & RFC 7282 Rough Consensus
# ---------------------------------------------------------------------------


@proposals_api_bp.get("/templates")
@authenticated
async def list_proposal_templates(request: Request):
    """GET /api/v1/proposals/templates -- List structured proposal templates (seeds 'genesis-plan' on demand)."""
    eco_ids = get_ecosystem_ids(request)
    eco_param = request.args.get("ecosystem_id")
    if eco_param:
        try:
            target_eco = uuid.UUID(eco_param)
        except ValueError:
            raise ApiError(400, "ecosystem_id must be a valid UUID") from None
        if target_eco not in eco_ids:
            raise ApiError(403, "Access denied to this ecosystem")
        target_ecos = [target_eco]
    else:
        target_ecos = list(eco_ids)

    async with request.app.ctx.db() as session:
        for eco_id in target_ecos:
            await _ensure_genesis_plan_template(session, eco_id)
        await session.commit()

        stmt = (
            select(ProposalTemplate)
            .where(ProposalTemplate.ecosystem_id.in_(target_ecos), ProposalTemplate.is_active.is_(True))
            .order_by(ProposalTemplate.created_at.asc())
        ) if target_ecos else select(ProposalTemplate).where(ProposalTemplate.id.is_(None))
        templates = (await session.execute(stmt)).scalars().all()

    return json({"items": [_serialize_template(t) for t in templates], "total": len(templates)})


@proposals_api_bp.post("/templates")
@authenticated
async def create_proposal_template(request: Request):
    """POST /api/v1/proposals/templates -- Create a structured proposal template for an ecosystem."""
    body = request.json or {}
    raw_eco = body.get("ecosystem_id")
    if not raw_eco:
        raise ApiError(400, "ecosystem_id is required")
    try:
        eco_id = uuid.UUID(str(raw_eco))
    except ValueError:
        raise ApiError(400, "ecosystem_id must be a valid UUID") from None

    slug = (body.get("slug") or "").strip().lower()
    name = (body.get("name") or "").strip()
    proposal_type = (body.get("proposal_type") or "policy").strip()
    fields = body.get("fields")
    if not slug or not name:
        raise ApiError(400, "slug and name are required")
    if not isinstance(fields, list) or not fields:
        raise ApiError(400, "fields must be a non-empty list of question definitions")

    async with request.app.ctx.db() as session:
        if eco_id not in get_ecosystem_ids(request):
            raise ApiError(403, "Access denied to this ecosystem")
        caller = await caller_in(session, request, eco_id)
        if not is_steward_in(caller, eco_id):
            raise ApiError(403, "Only an ecosystem steward can create proposal templates")
        existing = await session.scalar(
            select(ProposalTemplate).where(
                ProposalTemplate.ecosystem_id == eco_id,
                ProposalTemplate.slug == slug,
            )
        )
        if existing is not None:
            raise ApiError(409, f"A template with slug '{slug}' already exists in this ecosystem")
        tpl = ProposalTemplate(
            id=uuid.uuid4(),
            ecosystem_id=eco_id,
            slug=slug,
            name=name,
            proposal_type=proposal_type,
            description=(body.get("description") or "").strip() or None,
            fields=fields,
            is_active=True,
        )
        session.add(tpl)
        await session.commit()
        payload = _serialize_template(tpl)

    return json(payload, status=201)


@proposals_api_bp.get("/<proposal_id:uuid>/alternatives")
@authenticated
async def list_alternatives(request: Request, proposal_id: uuid.UUID):
    """GET /api/v1/proposals/:id/alternatives -- List counter-proposals."""
    async with request.app.ctx.db() as session:
        await _get_visible_proposal_or_404(session, request, proposal_id)
        rows = (await session.execute(
            select(ProposalAlternative, Member.display_name)
            .outerjoin(Member, Member.id == ProposalAlternative.author_member_id)
            .where(ProposalAlternative.proposal_id == proposal_id)
            .order_by(ProposalAlternative.created_at.asc())
        )).all()
    items = [_serialize_alternative(alt, name) for alt, name in rows]
    return json({"items": items, "total": len(items)})


@proposals_api_bp.post("/<proposal_id:uuid>/alternatives")
@authenticated
async def create_alternative(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/alternatives -- Propose a structured counter-proposal during advice or consent."""
    body = request.json or {}
    title = (body.get("title") or "").strip()
    proposed_change = (body.get("proposed_change") or "").strip()
    rationale = (body.get("rationale") or "").strip()
    if not title or not proposed_change or not rationale:
        raise ApiError(400, "title, proposed_change, and rationale are required")

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        await require_participant(session, proposal, caller)
        if proposal.status not in ("advice", "consent"):
            raise ApiError(409, "Alternatives can only be proposed during advice or consent", {"status": proposal.status})

        alt = ProposalAlternative(
            id=uuid.uuid4(),
            ecosystem_id=proposal.ecosystem_id,
            proposal_id=proposal.id,
            author_member_id=caller.id,
            title=title,
            proposed_change=proposed_change,
            rationale=rationale,
            status="open",
        )
        session.add(alt)
        await session.commit()
        payload = _serialize_alternative(alt, caller.display_name)

    return json(payload, status=201)


@proposals_api_bp.route("/<proposal_id:uuid>/alternatives/<alt_id:uuid>", methods=["PATCH", "PUT"])
@authenticated
async def update_alternative_status(request: Request, proposal_id: uuid.UUID, alt_id: uuid.UUID):
    """PATCH/PUT /api/v1/proposals/:id/alternatives/:alt_id -- Mark an alternative integrated, selected, or declined."""
    body = request.json or {}
    new_status = (body.get("status") or "").strip().lower()
    if new_status not in ALTERNATIVE_STATUSES:
        raise ApiError(400, f"status must be one of: {', '.join(ALTERNATIVE_STATUSES)}", {"allowed": list(ALTERNATIVE_STATUSES)})

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        if not can_manage_proposal(caller, proposal):
            raise ApiError(403, MANAGE_DENIED)
        alt = await session.scalar(
            select(ProposalAlternative).where(
                ProposalAlternative.id == alt_id,
                ProposalAlternative.proposal_id == proposal.id,
            )
        )
        if alt is None:
            raise ApiError(404, "Proposal alternative not found")
        alt.status = new_status
        await session.commit()
        author_name = await session.scalar(select(Member.display_name).where(Member.id == alt.author_member_id))
        payload = _serialize_alternative(alt, author_name)

    return json(payload, status=200)


@proposals_api_bp.get("/<proposal_id:uuid>/temperature")
@authenticated
async def get_temperature_poll(request: Request, proposal_id: uuid.UUID):
    """GET /api/v1/proposals/:id/temperature -- Informational async temperature check ('humming')."""
    async with request.app.ctx.db() as session:
        await _get_visible_proposal_or_404(session, request, proposal_id)
        rows = (await session.execute(
            select(ProposalTemperaturePoll, Member.display_name)
            .outerjoin(Member, Member.id == ProposalTemperaturePoll.member_id)
            .where(ProposalTemperaturePoll.proposal_id == proposal_id)
            .order_by(ProposalTemperaturePoll.created_at.asc())
        )).all()

    counts = {sig: 0 for sig in TEMPERATURE_SIGNALS}
    entries = []
    for poll, name in rows:
        if poll.signal in counts:
            counts[poll.signal] += 1
        entries.append({
            "id": str(poll.id),
            "member_id": str(poll.member_id),
            "member_name": name,
            "signal": poll.signal,
            "note": poll.note,
            "updated_at": poll.updated_at.isoformat() if poll.updated_at else None,
        })

    return json({
        "informational_only": True,
        "notice": "Temperature polling is the start of a conversation, not a vote; it never passes ACT gates.",
        "counts": counts,
        "total": len(entries),
        "entries": entries,
    })


@proposals_api_bp.post("/<proposal_id:uuid>/temperature")
@authenticated
async def submit_temperature_poll(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/temperature -- Record or update a non-binding temperature signal ('humming')."""
    body = request.json or {}
    signal = (body.get("signal") or "").strip().lower()
    if signal not in TEMPERATURE_SIGNALS:
        raise ApiError(
            400,
            f"signal must be one of: {', '.join(TEMPERATURE_SIGNALS)}",
            {"allowed": list(TEMPERATURE_SIGNALS)},
        )
    note = (body.get("note") or "").strip() or None

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        await require_participant(session, proposal, caller)

        existing = await session.scalar(
            select(ProposalTemperaturePoll).where(
                ProposalTemperaturePoll.proposal_id == proposal.id,
                ProposalTemperaturePoll.member_id == caller.id,
            )
        )
        if existing is None:
            existing = ProposalTemperaturePoll(
                id=uuid.uuid4(),
                ecosystem_id=proposal.ecosystem_id,
                proposal_id=proposal.id,
                member_id=caller.id,
                signal=signal,
                note=note,
            )
            session.add(existing)
        else:
            existing.signal = signal
            existing.note = note
        # Strictly informational: NEVER triggers transition_proposal or gate advancement!
        await session.commit()

        payload = {
            "id": str(existing.id),
            "proposal_id": str(proposal.id),
            "member_id": str(caller.id),
            "signal": existing.signal,
            "note": existing.note,
            "informational_only": True,
        }

    return json(payload, status=201)


@proposals_api_bp.post("/<proposal_id:uuid>/objections/address")
@authenticated
async def address_objection_endpoint(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/objections/address -- Substantively address a reasoned objection (RFC 7282)."""
    body = request.json or {}
    raw_member_id = body.get("objector_member_id") or body.get("member_id")
    parsed_member_id = None
    if raw_member_id not in (None, ""):
        try:
            parsed_member_id = uuid.UUID(str(raw_member_id))
        except ValueError:
            raise ApiError(400, "objector_member_id must be a valid UUID") from None

    how_addressed = body.get("how_addressed") or body.get("resolution") or ""
    accommodation_status = body.get("accommodation_status") or ""
    objector_name = body.get("objector") or body.get("objector_name")

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        addressed = await address_consent_objection(
            session,
            proposal,
            caller=caller,
            how_addressed=how_addressed,
            accommodation_status=accommodation_status,
            objector_member_id=parsed_member_id,
            objector_name=objector_name,
        )
        await session.commit()
        gates = await proposal_gate_status(session, proposal)
        payload = {
            "id": str(addressed.id),
            "objector": addressed.objector,
            "objection": addressed.objection,
            "how_addressed": addressed.resolution,
            "accommodation_status": addressed.accommodation_status,
            "gates": gates,
        }

    return json(payload, status=201)


@proposals_api_bp.post("/<proposal_id:uuid>/call-rough-consensus")
@authenticated
async def call_rough_consensus_endpoint(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/call-rough-consensus -- Non-author Consensus Caller opens the 48h confirm window."""
    body = request.json or {}
    rationale = body.get("rationale") or ""

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        await call_rough_consensus(session, proposal, caller=caller, rationale=rationale)
        await session.commit()
        proposal = await _reload_for_detail(session, proposal.id)
        return json(await _proposal_detail_payload(session, proposal, caller), status=200)


@proposals_api_bp.post("/<proposal_id:uuid>/unheard-power-flag")
@authenticated
async def unheard_power_flag_endpoint(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/unheard-power-flag -- Overruled objector flags unheard_power_flag=True."""
    body = request.json or {}
    note = body.get("note")

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        entry = await flag_unheard_power(session, proposal, member=caller, note=note)
        await session.commit()

    return json(entry, status=200)


@proposals_api_bp.post("/<proposal_id:uuid>/appeal")
@authenticated
async def file_or_cosign_appeal(request: Request, proposal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/appeal -- Initiate or co-sign a 2-member SafeguardTrigger appeal hold."""
    body = request.json or {}
    reason = (body.get("reason") or "").strip()
    if len(reason) < 10:
        raise ApiError(400, "Appeal reason must be at least 10 characters")

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        await require_participant(session, proposal, caller)

        # Look for an existing pending/open appeal on this proposal
        audits = (await session.execute(
            select(GovernanceHealthAudit).where(
                GovernanceHealthAudit.ecosystem_id == proposal.ecosystem_id,
                GovernanceHealthAudit.trigger_type == "safeguard_trigger",
            )
        )).scalars().all()
        existing = None
        for audit in audits:
            ts = audit.triggered_safeguards
            if isinstance(ts, dict) and str(ts.get("proposal_id")) == str(proposal.id) and audit.status in ("pending_cosign", "open"):
                existing = audit
                break

        if existing is None:
            appeal = GovernanceHealthAudit(
                id=uuid.uuid4(),
                ecosystem_id=proposal.ecosystem_id,
                audit_id=f"APPEAL-{uuid.uuid4().hex[:8].upper()}",
                audit_date=_dt.date.today(),
                auditor=caller.display_name,
                auditor_ids=[str(caller.id)],
                audit_scope=f"proposal:{proposal.id}",
                trigger_type="safeguard_trigger",
                status="pending_cosign",
                findings=reason,
                triggered_safeguards={
                    "kind": "rough_consensus_appeal",
                    "proposal_id": str(proposal.id),
                    "appellants": [str(caller.id)],
                    "reasons": [{"member_id": str(caller.id), "reason": reason}],
                },
            )
            session.add(appeal)
            await session.commit()
            return json({
                "appeal_id": str(appeal.id),
                "audit_id": appeal.audit_id,
                "status": appeal.status,
                "appellants": [str(caller.id)],
                "hold_active": False,
            }, status=201)

        ts = dict(existing.triggered_safeguards or {})
        appellants = list(ts.get("appellants") or [])
        if str(caller.id) not in appellants:
            appellants.append(str(caller.id))
            reasons = list(ts.get("reasons") or [])
            reasons.append({"member_id": str(caller.id), "reason": reason})
            ts["appellants"] = appellants
            ts["reasons"] = reasons
            existing.triggered_safeguards = ts
            existing.auditor_ids = appellants
            if len(appellants) >= 2:
                existing.status = "open"
        await session.commit()
        return json({
            "appeal_id": str(existing.id),
            "audit_id": existing.audit_id,
            "status": existing.status,
            "appellants": appellants,
            "hold_active": existing.status == "open" and len(appellants) >= 2,
        }, status=200)


@proposals_api_bp.post("/<proposal_id:uuid>/appeal/<appeal_id:uuid>/resolve")
@authenticated
async def resolve_appeal(request: Request, proposal_id: uuid.UUID, appeal_id: uuid.UUID):
    """POST /api/v1/proposals/:id/appeal/:appeal_id/resolve -- Independent steward resolves a SafeguardTrigger appeal."""
    body = request.json or {}
    resolution = (body.get("resolution") or "").strip()
    outcome = (body.get("outcome") or "dismissed").strip().lower()
    if len(resolution) < 10:
        raise ApiError(400, "Resolution explanation must be at least 10 characters")
    if outcome not in ("upheld", "dismissed"):
        raise ApiError(400, "outcome must be 'upheld' or 'dismissed'")

    async with request.app.ctx.db() as session:
        proposal = await _get_visible_proposal_or_404(session, request, proposal_id)
        caller = await caller_in(session, request, proposal.ecosystem_id)
        if not is_steward_in(caller, proposal.ecosystem_id):
            raise ApiError(403, "Only an ecosystem steward can resolve a safeguard appeal")
        if is_proposal_author(caller, proposal) or caller.id == proposal.rough_consensus_caller_id:
            raise ApiError(403, "An independent steward (not the proposer or consensus caller) must resolve the appeal")

        appeal = await session.scalar(
            select(GovernanceHealthAudit).where(
                GovernanceHealthAudit.id == appeal_id,
                GovernanceHealthAudit.ecosystem_id == proposal.ecosystem_id,
            )
        )
        if appeal is None:
            raise ApiError(404, "Appeal not found")

        ts = dict(appeal.triggered_safeguards or {})
        ts["resolution"] = resolution
        ts["outcome"] = outcome
        ts["resolved_by_member_id"] = str(caller.id)
        ts["resolved_at"] = _utcnow().isoformat()
        appeal.triggered_safeguards = ts
        appeal.status = "resolved"
        if outcome == "upheld":
            proposal.rough_consensus_called_at = None
            proposal.rough_consensus_caller_id = None
            proposal.rough_consensus_rationale = None
            proposal.rough_consensus_confirm_ends_at = None
        await session.commit()

    return json({
        "appeal_id": str(appeal.id),
        "status": appeal.status,
        "outcome": outcome,
        "resolution": resolution,
    }, status=200)


_GATE_FIELDS = ("act_policy", "governing_agreement_id", "amends_agreement_id", "decision_type")


def _changes_anything(proposal: Proposal, update_data: dict, body: dict) -> bool:
    """True when the PUT would change a stored value (the edit form resends unchanged fields)."""
    if any(_gate_field_changed(proposal, name, body) for name in _GATE_FIELDS):
        return True
    return any(_differs(getattr(proposal, name), value)
               for name, value in update_data.items() if name not in _GATE_FIELDS)


def _differs(stored, sent) -> bool:
    """Compare as the form round-trips values: trimmed text, string ids, empty == unset."""
    def normal(value):
        if isinstance(value, str):
            value = value.strip()
        if isinstance(value, list):
            value = [str(item) for item in value]
        return None if value in ("", []) else value
    return normal(stored) != normal(sent)


def _gate_field_changed(proposal: Proposal, name: str, body: dict) -> bool:
    """True when the body changes a gate field (an unchanged resend from the edit form is not a change)."""
    if name not in body:
        return False
    sent, stored = body[name], getattr(proposal, name)
    if name == "decision_type":
        return sent is not None and sent != stored
    if name == "act_policy":
        sent_policy = normalize_act_policy(sent) if sent is not None else None
        stored_policy = normalize_act_policy(stored) if stored is not None else None
        return sent_policy != stored_policy
    return (str(sent) if sent else None) != (str(stored) if stored else None)
