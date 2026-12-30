"""MCP server: NEOS governance tools for a logged-in user's own agents.

Exposes permissioned agreement-building work over the Model Context
Protocol (streamable HTTP). Agents authenticate with a bearer token minted
via POST /api/v1/agent-tokens; the token is bound to the auth session it
came from, so logout/revocation ends the agent's access — agent authority
is always session-scoped, and every tool re-resolves the user's live
memberships and roles.

Run:
    python -m neos_agent.mcp_server --port 8100
    # then connect any MCP client to http://<host>:8100/mcp with
    # Authorization: Bearer neos_agt_<token>
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from mcp.server.fastmcp import Context, FastMCP

from neos_agent.config import get_settings
from neos_agent.agent.governance_tools import (
    _AGREEMENT_CONFIRM,
    PROPOSAL_CONFIRM,
    _agreement_move_refusal,
    agreement_act_puts_in_force,
    proposal_move_refusal,
)
from neos_agent.api.agreements import CONSENT_NOT_OPEN, CONSENT_OPEN_STATUSES, record_member_consent
from neos_agent.api.agreements import transition_agreement as conduct_agreement_transition
from neos_agent.db.session import utc_connect_args  # G-Maint
from neos_agent.api.agreements import parse_review_date  # G-Maint
from neos_agent.api.errors import ApiError  # G-Maint
from neos_agent.api.policy import is_proposal_author
from neos_agent.api.proposals import SELF_ADVICE_DENIED
from neos_agent.db.models import (
    AdviceEntry,
    AdviceLog,
    AgentToken,
    Agreement,
    AgreementCeremony,
    AuthSession,
    BridgeDraftConfirmation,
    DecisionRecord,
    Domain,
    Ecosystem,
    EcosystemBridgeLink,
    GovernanceHealthAudit,
    Member,
    NodeAdminAction,
    Project,
    ProjectGovernanceLink,
    WorkItem,
    WorkItemLink,
    WorkItemTimeEntry,
    MemberBridgeLink,
    Proposal,
    TestReport,
    TestSuccessCriterion,
    User,
)
from neos_agent.services import bridge_client
from neos_agent.services.bridge_link import (
    _proposal_notice_payload,
    enqueue_bridge_notice,
    get_member_bridge_link,
    is_quarantined_from,
    proposal_url,
    room_quarantine_filter,
)
from neos_agent.services.act_gates import (
    INACTIVE_PARTICIPANT,
    ActOutcome,
    TransitionRefused,
    agreement_gate_status,
    consent_position,
    normalize_act_policy,
    proposal_gate_status,
    record_consent_position,
    refuse_pending_member,
)
from neos_agent.services.act_gates import transition_proposal as apply_proposal_transition
from neos_agent.services.agreement_consent import (
    _PARTICIPATING_MEMBER_STATUSES,
    synchronize_agreement_requirements,
)
from neos_agent.services.fingerprint import generate_fingerprint

logger = logging.getLogger(__name__)

mcp = FastMCP(
    "neos-governance",
    instructions=(
        "NEOS governance tools. You act as the token owner's agent inside "
        "their ecosystems: build agreements and proposals through the ACT "
        "process (advice rounds, consent, test cases). Gates are declared on "
        "the record (or inherited from a proposal's governing agreement) and "
        "status advances automatically when conditions are met. Completing "
        "the process mints a browsable decision artifact. You may only act "
        "in ecosystems where the owner is a participating member. Ratifying "
        "or withdrawing a proposal, and putting an agreement in force, "
        "sunsetting or archiving it, cannot be undone: such a call returns "
        "`needs_confirmation` and changes nothing; ask the owner first and "
        "call again with confirm=true only after they agree."
    ),
)

_engine = None
_session_factory: async_sessionmaker | None = None


def _db() -> async_sessionmaker:
    global _engine, _session_factory
    if _session_factory is None:
        url = get_settings().DATABASE_URL
        _engine = create_async_engine(url, connect_args=utc_connect_args(url))  # G-Maint: sessions in UTC
        _session_factory = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    return _session_factory


def bind_session_factory(factory: async_sessionmaker | None) -> None:
    """Bind an existing SQLAlchemy async_sessionmaker (e.g. Sanic app.ctx.db) for single-service deployments."""
    global _session_factory
    _session_factory = factory


def build_mcp_asgi_app(session_factory: async_sessionmaker | None = None):
    """Build a fresh Streamable-HTTP ASGI app for mounting at /mcp inside Sanic."""
    from mcp.server.transport_security import TransportSecuritySettings

    if session_factory is not None:
        bind_session_factory(session_factory)
    # /mcp authenticates exclusively via session-bound Authorization: Bearer tokens (never cookies),
    # so allow proxied Nginx / Railway Host headers without localhost-only 421 rejections.
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    )
    mcp._session_manager = None
    return mcp.streamable_http_app()


# ---------------------------------------------------------------------------
# Auth + permission helpers
# ---------------------------------------------------------------------------


@dataclass
class Caller:
    user: User
    token: AgentToken


async def _caller(ctx: Context) -> Caller:
    """Resolve the bearer token to a user — session-scoped authority.

    A token is valid only while: not revoked, not expired, AND the auth
    session it was minted from is still alive. Logout kills the agent.
    """
    request = getattr(ctx.request_context, "request", None)
    if request is None:
        raise ValueError("MCP transport unavailable for authentication")
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ValueError("Authorization: Bearer <agent token> required")
    digest = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()

    now = datetime.now(timezone.utc)
    async with _db()() as s:
        agent_token = await s.scalar(
            select(AgentToken).where(AgentToken.token_hash == digest)
        )
        if agent_token is None or agent_token.revoked_at is not None:
            raise ValueError("Agent token invalid, expired, or revoked")
        exp = agent_token.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= now:
            raise ValueError("Agent token invalid, expired, or revoked")
        parent_alive = await s.scalar(
            select(AuthSession.id).where(
                AuthSession.id == agent_token.auth_session_id,
                AuthSession.expires_at > now,
            )
        )
        if parent_alive is None:
            raise ValueError("The session this agent token belongs to has ended — mint a new token")
        user = await s.get(User, agent_token.user_id)
        if user is None or user.disabled_at is not None:
            raise ValueError("Token owner no longer exists")
        # Throttled liveness stamp (at most one write per minute).
        last_used = agent_token.last_used_at
        if last_used is not None and last_used.tzinfo is None:
            last_used = last_used.replace(tzinfo=timezone.utc)
        if last_used is None or last_used < now - timedelta(minutes=1):
            agent_token.last_used_at = now
            await s.commit()
        return Caller(user=user, token=agent_token)


async def _row(s: AsyncSession, user_id: uuid.UUID, ecosystem_id: uuid.UUID) -> Member | None:
    """The token owner's Member row in one ecosystem (the request-free guards.caller_in)."""
    return await s.scalar(
        select(Member).where(Member.user_id == user_id, Member.ecosystem_id == ecosystem_id)
    )


async def _member(s: AsyncSession, user_id: uuid.UUID, ecosystem_id: uuid.UUID) -> Member:
    """The caller's Member row in the ecosystem, or a clear refusal."""
    member = await _row(s, user_id, ecosystem_id)
    if member is None:
        raise ValueError("The token owner is not a member of this ecosystem")
    if member.current_status not in _PARTICIPATING_MEMBER_STATUSES:
        raise ValueError(
            f"The token owner's membership status is '{member.current_status}' — only participating members may act"
        )
    return member


async def _participant(s: AsyncSession, user_id: uuid.UUID, ecosystem_id: uuid.UUID) -> Member:
    """The caller's ACTIVE row for ACT participation (advise, report, write a proposal), as REST requires.

    A pending_consent row reads but never acts: it is refused with the CONSENT_PENDING words naming the ecosystem.
    """
    member = await _member(s, user_id, ecosystem_id)
    try:
        await refuse_pending_member(s, member, ecosystem_id)
    except TransitionRefused as refusal:
        raise _refused(refusal) from None
    if member.current_status != "active":
        raise ValueError(INACTIVE_PARTICIPANT)
    return member


def _parse_ecosystem_id(value: str) -> uuid.UUID:
    """A client-supplied ecosystem id as a UUID, or a clear tool error instead of a raw ValueError."""
    try:
        return uuid.UUID(value.strip())
    except (ValueError, AttributeError):
        raise ValueError(f"ecosystem id '{value}' is not a valid id") from None


async def _resolve(s: AsyncSession, model, id_or_business_id: str, business_field: str):
    """Accept a UUID or a business id (PROP-/AGR-/DEC-...)."""
    raw = id_or_business_id.strip()
    try:
        return await s.get(model, uuid.UUID(raw))
    except ValueError:
        pass
    return await s.scalar(select(model).where(getattr(model, business_field) == raw))


async def _load_agreement(s: AsyncSession, id_or_business_id: str) -> Agreement | None:
    """Resolve an agreement with the relationships the ACT engine touches.

    Without selectinload, engine access to agreement.ceremonies /
    ratification_records triggers a lazy load that crashes async sessions
    ("greenlet_spawn has not been called").
    """
    raw = id_or_business_id.strip()
    stmt = select(Agreement).options(
        selectinload(Agreement.ratification_records),
        selectinload(Agreement.ceremonies),
    )
    try:
        stmt = stmt.where(Agreement.id == uuid.UUID(raw))
    except ValueError:
        stmt = stmt.where(Agreement.agreement_id == raw)
    return (await s.execute(stmt)).scalar_one_or_none()


def _refused(refusal: TransitionRefused) -> ValueError:
    """The engine's REST-shaped refusal as the MCP error the agent reads (code, gates and allowed moves inline)."""
    message = refusal.message
    if refusal.extra.get("code"):
        message = f"{refusal.extra['code']}: {message}"
    if refusal.extra.get("allowed"):
        message += f". Allowed: {', '.join(refusal.extra['allowed'])}"
    if "gates" in refusal.extra:
        message += f". Current gates: {refusal.extra['gates']}"
    return ValueError(message)


def _outcome(outcome: ActOutcome, **fields) -> dict:
    """An MCP result: the record's key fields plus the ACT outcome."""
    return {
        **fields,
        "status": outcome.status,
        "auto_transitions": outcome.auto_transitions,
        "decision_record_id": outcome.decision_record_id,
    }


async def _agreement_question(s: AsyncSession, agreement: Agreement, target: str, call: str) -> dict:
    """The no-write answer for an agreement act that needs the owner's yes (the chat's _AGREEMENT_CONFIRM words)."""
    ecosystem = await s.get(Ecosystem, agreement.ecosystem_id)
    what = _AGREEMENT_CONFIRM[target].format(title=agreement.title, ecosystem=ecosystem.name if ecosystem else "the ecosystem")
    if target == "active" and call != "transition_agreement":
        what = "This completes its last ACT gate, so it goes into force straight away. " + what
    return {
        "agreement_id": agreement.agreement_id,
        "status": agreement.status,
        "auto_transitions": [],
        "needs_confirmation": what,
        "next": f"Nothing changed. Ask the token owner; only if they agree, call {call} again with the same "
                "arguments and confirm=true.",
    }


def _parse_cases(test_cases: list[str] | None) -> list[str]:
    return [c.strip() for c in (test_cases or []) if c and c.strip()][:20]


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_my_ecosystems(ctx: Context) -> list[dict]:
    """List the ecosystems the token owner belongs to, with their role and status."""
    caller = await _caller(ctx)
    async with _db()() as s:
        rows = (await s.execute(
            select(Member, Ecosystem)
            .join(Ecosystem, Ecosystem.id == Member.ecosystem_id)
            .where(Member.user_id == caller.user.id)
            .order_by(Ecosystem.name)
        )).all()
        return [
            {
                "ecosystem_id": str(eco.id),
                "name": eco.name,
                "member_role": m.role,
                "member_status": m.current_status,
                "member_display_name": m.display_name,
                "can_act": m.current_status in _PARTICIPATING_MEMBER_STATUSES,
            }
            for m, eco in rows
        ]


@mcp.tool()
async def list_agreements(ecosystem_id: str, ctx: Context, status: str | None = None) -> list[dict]:
    """List agreements in one of the owner's ecosystems (optionally by status)."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        await _member(s, caller.user.id, eco_uuid)
        stmt = select(Agreement).where(Agreement.ecosystem_id == eco_uuid).order_by(Agreement.created_at.desc())
        if status:
            stmt = stmt.where(Agreement.status == status)
        agreements = (await s.execute(stmt.limit(100))).scalars().all()
        return [
            {
                "id": str(a.id),
                "agreement_id": a.agreement_id,
                "title": a.title,
                "type": a.type,
                "status": a.status,
                "version": a.version,
            }
            for a in agreements
        ]


@mcp.tool()
async def get_agreement_gates(agreement_id: str, ctx: Context) -> dict:
    """Live ACT gate status for an agreement (advice/consent/test conditions)."""
    caller = await _caller(ctx)
    async with _db()() as s:
        agreement = await _load_agreement(s, agreement_id)
        if agreement is None:
            raise ValueError("Agreement not found")
        await _member(s, caller.user.id, agreement.ecosystem_id)
        gates = await agreement_gate_status(s, agreement)
        return {"agreement_id": agreement.agreement_id, "status": agreement.status, "gates": gates}


@mcp.tool()
async def list_proposals(ecosystem_id: str, ctx: Context, status: str | None = None) -> list[dict]:
    """List proposals in one of the owner's ecosystems (optionally by status)."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _member(s, caller.user.id, eco_uuid)
        stmt = (
            select(Proposal)
            .where(
                Proposal.ecosystem_id == eco_uuid,
                room_quarantine_filter(member.id),
            )
            .order_by(Proposal.created_at.desc())
        )
        if status:
            stmt = stmt.where(Proposal.status == status)
        proposals = (await s.execute(stmt.limit(100))).scalars().all()
        return [
            {
                "id": str(p.id),
                "proposal_id": p.proposal_id,
                "title": p.title,
                "type": p.type,
                "status": p.status,
                "version": p.version,
                "from_room": p.from_room,
                "room_quarantined": bool(p.from_room and p.room_accepted_at is None),
            }
            for p in proposals
        ]


@mcp.tool()
async def get_proposal_gates(proposal_id: str, ctx: Context) -> dict:
    """Live ACT gate status for a proposal, including whether gates are
    declared on the proposal or inherited from its governing agreement."""
    caller = await _caller(ctx)
    async with _db()() as s:
        proposal = await _resolve(s, Proposal, proposal_id, "proposal_id")
        if proposal is None:
            raise ValueError("Proposal not found")
        member = await _member(s, caller.user.id, proposal.ecosystem_id)
        if is_quarantined_from(proposal, member.id):
            raise ValueError("Proposal not found")
        gates = await proposal_gate_status(s, proposal)
        return {
            "proposal_id": proposal.proposal_id,
            "status": proposal.status,
            "governing_agreement_id": str(proposal.governing_agreement_id) if proposal.governing_agreement_id else None,
            "gates": gates,
        }


@mcp.tool()
async def list_decision_artifacts(ecosystem_id: str, ctx: Context, artifact_type: str | None = None) -> list[dict]:
    """Browse decision artifacts minted by completed ACT processes.

    artifact_type: "proposal" (ratified proposals) or "commitment"
    (activated agreements — members' positions are the commitments).
    """
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        await _member(s, caller.user.id, eco_uuid)
        stmt = select(DecisionRecord).where(DecisionRecord.ecosystem_id == eco_uuid).order_by(DecisionRecord.date.desc())
        if artifact_type:
            stmt = stmt.where(DecisionRecord.artifact_type == artifact_type)
        records = (await s.execute(stmt.limit(100))).scalars().all()
        return [
            {
                "id": str(r.id),
                "record_id": r.record_id,
                "artifact_type": r.artifact_type,
                "date": r.date.isoformat() if r.date else None,
                "holding": r.holding,
                "source_proposal_id": str(r.source_proposal_id) if r.source_proposal_id else None,
                "source_agreement_id": str(r.source_agreement_id) if r.source_agreement_id else None,
            }
            for r in records
        ]


# ---------------------------------------------------------------------------
# Agreement write tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def create_agreement(
    ecosystem_id: str,
    type: str,
    title: str,
    ctx: Context,
    text: str | None = None,
    domain: str | None = None,
    min_advice_rounds: int | None = None,
    test_cases: list[str] | None = None,
) -> dict:
    """Create a DRAFT agreement declaring its ACT gates.

    The process opens with a manual advice ceremony; status then advances
    automatically as the declared conditions are met. min_advice_rounds
    defaults to 1; test_cases are the declared success criteria.
    """
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _member(s, caller.user.id, eco_uuid)
        policy = normalize_act_policy({
            "min_advice_rounds": min_advice_rounds if min_advice_rounds is not None else 1,
            "consent_required": True,
            "test_cases": _parse_cases(test_cases),
        })
        agreement = Agreement(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            agreement_id=f"AGR-{uuid.uuid4().hex[:8].upper()}",
            type=type.strip(),
            title=title.strip(),
            version="1.0",
            status="draft",
            proposer=member.display_name,
            domain=domain,
            text=text,
            hierarchy_level="domain",
            created_date=date.today(),
            requires_explicit_consent=True,
            prerequisite_scopes=[],
            prerequisite_domain_ids=[],
            alignment_points=5,
            act_policy=policy,
        )
        agreement.version_fingerprint = generate_fingerprint(
            agreement.title, agreement.text, agreement.version, agreement.status
        )
        s.add(agreement)
        await s.flush()
        await synchronize_agreement_requirements(s, agreement)
        await s.commit()
        return {
            "id": str(agreement.id),
            "agreement_id": agreement.agreement_id,
            "status": agreement.status,
            "act_policy": agreement.act_policy,
            "next": "Open the advice stage with transition_agreement(status='advice') — deliberate openings stay manual.",
        }


@mcp.tool()
async def record_agreement_ceremony(agreement_id: str, stage: str, note: str, ctx: Context, confirm: bool = False) -> dict:
    """Record an advice round (stage='advice') or test-case evidence
    (stage='test') against an agreement in that stage. Status auto-advances
    when the declared gate conditions are met. When this record would put the
    agreement in force, nothing changes without confirm=true: ask the owner."""
    caller = await _caller(ctx)
    stage = stage.strip().lower()
    if stage not in {"advice", "test"}:
        raise ValueError("stage must be 'advice' or 'test'")
    if len(note.strip()) < 3:
        raise ValueError("note must describe the round or evidence (min 3 chars)")
    async with _db()() as s:
        agreement = await _load_agreement(s, agreement_id)
        if agreement is None:
            raise ValueError("Agreement not found")
        member = await _member(s, caller.user.id, agreement.ecosystem_id)
        if agreement.status != stage:  # as REST POST /agreements/:id/ceremonies and the chat tool
            raise ValueError(f"Evidence for the {stage} stage can only be recorded while the agreement is in {stage} "
                             f"(it is in {agreement.status}).")
        if confirm is not True and await agreement_act_puts_in_force(s, agreement, stage=stage):
            return await _agreement_question(s, agreement, "active", "record_agreement_ceremony")
        s.add(AgreementCeremony(
            id=uuid.uuid4(),
            agreement_id=agreement.id,
            stage=stage,
            completed_by_member_id=member.id,
            outcome={"advice": "round", "test": "evidence"}[stage],
            evidence=note.strip(),
            completed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        outcome = await conduct_agreement_transition(s, agreement, caller=member)
        await s.commit()
        return _outcome(outcome, agreement_id=agreement.agreement_id, gates=outcome.gates)


@mcp.tool()
async def attest_agreement_consent(agreement_id: str, attestation: str, ctx: Context, confirm: bool = False) -> dict:
    """Attest the token owner's consent to an agreement at its current
    version. Consent completeness covers ALL participating members; status
    auto-advances when the consent gate is met. When this consent would put
    the agreement in force, nothing changes without confirm=true: ask the owner."""
    caller = await _caller(ctx)
    if len(attestation.strip()) < 8:
        raise ValueError("attestation must be a meaningful statement (min 8 chars)")
    async with _db()() as s:
        agreement = await _load_agreement(s, agreement_id)
        if agreement is None:
            raise ValueError("Agreement not found")
        member = await _member(s, caller.user.id, agreement.ecosystem_id)
        if agreement.status not in CONSENT_OPEN_STATUSES:  # record_member_consent's refusal, before any question
            raise ValueError(CONSENT_NOT_OPEN)
        if confirm is not True and await agreement_act_puts_in_force(s, agreement, attester=member):
            return await _agreement_question(s, agreement, "active", "attest_agreement_consent")
        # Same write as REST POST /agreements/:id/consent: the consent row, the alignment ledger, activation.
        try:
            await record_member_consent(s, agreement, member, attestation.strip())
        except TransitionRefused as refusal:
            raise _refused(refusal) from None
        outcome = await conduct_agreement_transition(s, agreement, caller=member)
        await s.commit()
        return _outcome(outcome, agreement_id=agreement.agreement_id, gates=outcome.gates)


@mcp.tool()
async def transition_agreement(agreement_id: str, status: str, evidence: str, ctx: Context, confirm: bool = False,
                               next_review_date: str | None = None) -> dict:
    """Conduct the ceremony moving an agreement through the ACT sequence.

    Ending a review (under_review -> active or sunset): `evidence` is the review findings (min 8 chars),
    written to a review record; keeping it in force sets `next_review_date` (YYYY-MM-DD, default by type).

    Mirrors the UI rules: only an active ecosystem steward (admin/owner) may
    conduct; forward ceremonies need documented evidence (min 8 chars);
    forward moves past draft require the declared gate for that stage to be
    met — the error reports exactly what is missing. Activation mints the
    commitment decision artifact. Putting it in force (directly or through
    the automatic cascade), sunsetting or archiving it changes nothing without
    confirm=true: ask the owner.
    """
    caller = await _caller(ctx)
    target = status.strip().lower()
    async with _db()() as s:
        agreement = await _load_agreement(s, agreement_id)
        if agreement is None:
            raise ValueError("Agreement not found")
        # Same engine as REST POST /agreements/:id/status: ceremony steward, table, evidence, gate.
        actor = await _row(s, caller.user.id, agreement.ecosystem_id)
        try:
            next_date = parse_review_date(next_review_date)  # G-Maint
        except ApiError as refusal:
            raise ValueError(refusal.message) from None
        if confirm is not True:
            ask_as = target if target in _AGREEMENT_CONFIRM else (
                "active" if await agreement_act_puts_in_force(s, agreement, to=target) else None)
            if ask_as is not None:
                refusal = await _agreement_move_refusal(s, agreement, target, actor, evidence, next_date)
                if refusal:
                    raise ValueError(refusal)
                return await _agreement_question(s, agreement, ask_as, "transition_agreement")
        try:
            outcome = await conduct_agreement_transition(s, agreement, to=target, caller=actor, evidence=evidence,
                                                         next_review_date=next_date)
        except TransitionRefused as refusal:
            raise _refused(refusal) from None
        await s.commit()
        return _outcome(outcome, agreement_id=agreement.agreement_id)


# ---------------------------------------------------------------------------
# Proposal write tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def create_proposal(
    ecosystem_id: str,
    title: str,
    ctx: Context,
    type: str = "policy",
    proposed_change: str | None = None,
    rationale: str | None = None,
    affected_domain: str | None = None,
    governing_agreement_id: str | None = None,
    min_advice_rounds: int | None = None,
    test_cases: list[str] | None = None,
) -> dict:
    """Create a DRAFT proposal. By default it inherits ACT gates from its
    governing agreement; pass min_advice_rounds / test_cases to declare an
    override at the proposal level."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        governing_uuid = None
        if governing_agreement_id:
            governing = await _resolve(s, Agreement, governing_agreement_id, "agreement_id")
            if governing is None or governing.ecosystem_id != eco_uuid:
                raise ValueError("Governing agreement must exist in the proposal's ecosystem")
            governing_uuid = governing.id
        override = min_advice_rounds is not None or test_cases
        policy = normalize_act_policy({
            "min_advice_rounds": min_advice_rounds if min_advice_rounds is not None else 1,
            "consent_required": True,
            "test_cases": _parse_cases(test_cases),
        }) if override else None
        proposal = Proposal(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            proposal_id=f"PROP-{uuid.uuid4().hex[:8].upper()}",
            type=type.strip(),
            decision_type="consent",
            title=title.strip(),
            version="1.0",
            status="draft",
            proposer=member.display_name,
            proposer_member_id=member.id,
            affected_domain=affected_domain,
            urgency="standard",
            proposed_change=proposed_change,
            rationale=rationale,
            created_date=date.today(),
            act_policy=policy,
            governing_agreement_id=governing_uuid,
        )
        s.add(proposal)
        await s.commit()
        gates = await proposal_gate_status(s, proposal)
        return {
            "id": str(proposal.id),
            "proposal_id": proposal.proposal_id,
            "status": proposal.status,
            "policy_source": gates["policy_source"],
            "act_policy": gates["policy"],
            "next": "Open the process with transition_proposal(status='advice') — openings stay manual.",
        }


@mcp.tool()
async def record_proposal_advice(proposal_id: str, advice_text: str, ctx: Context, new_round: bool = False) -> dict:
    """Add advice to the current round (or open a new round with
    new_round=true). Completing the declared number of rounds auto-advances
    the proposal to consent."""
    caller = await _caller(ctx)
    if len(advice_text.strip()) < 3:
        raise ValueError("advice_text is too short")
    async with _db()() as s:
        proposal = await _resolve(s, Proposal, proposal_id, "proposal_id")
        if proposal is None:
            raise ValueError("Proposal not found")
        member = await _participant(s, caller.user.id, proposal.ecosystem_id)
        if is_proposal_author(member, proposal):
            raise ValueError(SELF_ADVICE_DENIED)
        if proposal.status != "advice":
            raise ValueError(f"Advice can only be recorded while the proposal is in advice (currently '{proposal.status}')")
        log = await s.scalar(
            select(AdviceLog)
            .where(AdviceLog.proposal_id == proposal.id)
            .order_by(AdviceLog.created_at.desc())
            .limit(1)
        )
        if log is None or new_round:
            log = AdviceLog(id=uuid.uuid4(), proposal_id=proposal.id, advice_window_start=date.today())
            s.add(log)
            await s.flush()
        s.add(AdviceEntry(
            id=uuid.uuid4(),
            advice_log_id=log.id,
            advisor=member.display_name,
            member_id=member.id,  # standing is matched by id, never by the self-editable name
            advice_text=advice_text.strip(),
        ))
        outcome = await apply_proposal_transition(s, proposal, caller=member)
        await s.commit()
        return _outcome(outcome, proposal_id=proposal.proposal_id, gates=outcome.gates)


@mcp.tool()
async def submit_proposal_consent(proposal_id: str, position: str, ctx: Context, objection_text: str | None = None) -> dict:
    """Record the owner's consent position (consent / stand_aside / object).
    The consent gate needs quorum and zero open objections; status
    auto-advances when met."""
    caller = await _caller(ctx)
    position = consent_position(position)
    if position not in {"consent", "stand_aside", "object"}:
        raise ValueError("position must be consent, stand_aside, or object")
    if position == "object" and not (objection_text and objection_text.strip()):
        raise ValueError("objection_text is required when objecting")
    async with _db()() as s:
        proposal = await _resolve(s, Proposal, proposal_id, "proposal_id")
        if proposal is None:
            raise ValueError("Proposal not found")
        member = await _member(s, caller.user.id, proposal.ecosystem_id)
        # Same engine as REST POST /proposals/:id/consent: one position per member, a change replaces it.
        try:
            _record, outcome = await record_consent_position(
                s, proposal, member=member, position=position, reason=objection_text,
            )
        except TransitionRefused as refusal:
            raise _refused(refusal) from None
        await s.commit()
        return _outcome(outcome, proposal_id=proposal.proposal_id, gates=outcome.gates)


@mcp.tool()
async def submit_test_report(
    proposal_id: str,
    status: str,
    ctx: Context,
    summary: str | None = None,
    met_criteria: list[str] | None = None,
) -> dict:
    """Submit a test report (status: passed/failed/blocked) with the declared
    test-case names that are met. All declared cases met (or one passed
    report when none are declared) meets the test gate; a steward then
    confirms ratification (transition_proposal status='ratified')."""
    caller = await _caller(ctx)
    status = status.strip().lower()
    if status not in {"passed", "failed", "blocked"}:
        raise ValueError("status must be passed, failed, or blocked")
    async with _db()() as s:
        proposal = await _resolve(s, Proposal, proposal_id, "proposal_id")
        if proposal is None:
            raise ValueError("Proposal not found")
        member = await _participant(s, caller.user.id, proposal.ecosystem_id)
        if proposal.status != "test":
            raise ValueError(f"Test reports can only be filed while the proposal is in test (currently '{proposal.status}')")
        report = TestReport(
            id=uuid.uuid4(),
            proposal_id=proposal.id,
            test_start_date=date.today(),
            outcome=status,
            observations=summary.strip() if summary else None,
            reporter_member_id=member.id,  # the token owner, as REST records the caller
        )
        s.add(report)
        await s.flush()
        for name in _parse_cases(met_criteria):
            s.add(TestSuccessCriterion(
                id=uuid.uuid4(),
                test_report_id=report.id,
                criterion=name,
                met=True,
            ))
        outcome = await apply_proposal_transition(s, proposal, caller=member)
        await s.commit()
        return _outcome(outcome, proposal_id=proposal.proposal_id, gates=outcome.gates)


@mcp.tool()
async def transition_proposal(
    proposal_id: str, status: str, ctx: Context, note: str | None = None, confirm: bool = False,
) -> dict:
    """Move a proposal one step through the ACT sequence (or withdraw it).

    Same rule as the app: only the proposer or an ecosystem steward moves a
    proposal by hand, and a forward move needs its declared (or inherited) gate.
    Closing advice (status='consent') is the proposer's; another steward may
    only once the advice deadline has passed (ADVICE_CLOSE_PROPOSER_ONLY).
    Sending it back for revision (consent or test -> advice) needs a `note`
    saying what will change. Moves whose gates are already met happen automatically.
    Ratifying and withdrawing cannot be undone: without confirm=true nothing
    changes and the result's `needs_confirmation` says what would happen. Ask
    the token owner; call again with confirm=true only after they agree.
    """
    caller = await _caller(ctx)
    target = status.strip().lower()
    async with _db()() as s:
        proposal = await _resolve(s, Proposal, proposal_id, "proposal_id")
        if proposal is None:
            raise ValueError("Proposal not found")
        member = await _member(s, caller.user.id, proposal.ecosystem_id)
        statuses = ["draft", "advice", "consent", "test", "ratified", "withdrawn"]
        if target not in statuses:
            raise ValueError(f"status must be one of {statuses}")
        if target == proposal.status:
            return {"proposal_id": proposal.proposal_id, "status": proposal.status, "auto_transitions": []}
        if target in PROPOSAL_CONFIRM and confirm is not True:
            # The chat's two-phase contract in MCP terms: refusals first, then a no-write question.
            refusal = await proposal_move_refusal(s, proposal, target, member)
            if refusal:
                raise ValueError(refusal)
            ecosystem = await s.get(Ecosystem, proposal.ecosystem_id)
            return {
                "proposal_id": proposal.proposal_id,
                "status": proposal.status,
                "auto_transitions": [],
                "needs_confirmation": PROPOSAL_CONFIRM[target].format(
                    title=proposal.title, ecosystem=ecosystem.name if ecosystem else "the ecosystem",
                ),
                "next": f"Nothing changed. Ask the token owner; only if they agree, call transition_proposal "
                        f"again with status='{target}' and confirm=true.",
            }
        try:
            outcome = await apply_proposal_transition(s, proposal, to=target, caller=member, note=note)
        except TransitionRefused as refusal:
            raise _refused(refusal) from None
        await s.commit()
        return _outcome(outcome, proposal_id=proposal.proposal_id)


# ---------------------------------------------------------------------------
# G-Onboard: join an ecosystem through the same placement as REST (api/AGENTS.md "Onboarding (G-Onboard)")
# ---------------------------------------------------------------------------


@mcp.tool()
async def join_ecosystem(ecosystem_id: str, ctx: Context, confirm: bool = False) -> dict:
    """Join a public ecosystem, or return to one the token owner left (member_lifecycle.place_member, as REST
    POST /ecosystems/:id/join). Nobody approves newcomers: active at once, or once the membership agreements are
    consented to (attest_agreement_consent). Nothing changes without confirm=true: ask the owner first."""
    from neos_agent.api.errors import ApiError
    from neos_agent.db.models import Ecosystem
    from neos_agent.services import member_lifecycle
    from neos_agent.services.agreement_consent import required_agreements_for_scope

    caller = await _caller(ctx)
    async with _db()() as s:
        try:
            ecosystem = await s.get(Ecosystem, uuid.UUID(ecosystem_id.strip()))
        except ValueError:
            ecosystem = None
        existing = await _row(s, caller.user.id, ecosystem.id) if ecosystem is not None else None
        if ecosystem is None or (ecosystem.visibility != "public" and existing is None):
            raise ValueError("Ecosystem not found")  # a private ecosystem answers like a missing one (REST 404)
        if confirm is not True and (existing is None or existing.current_status == "exited"):
            gate = await required_agreements_for_scope(s, ecosystem.id, "ecosystem")
            return {"needs_confirmation": f"This makes the token owner a member of {ecosystem.name}"
                    + (f"; they take part once they consent to {', '.join(a.title for a in gate)}." if gate
                       else ", active at once."), "ecosystem_id": str(ecosystem.id)}
        user = caller.user
        key = f"did-{user.did[-12:]}" if user.did else f"usr-{uuid.uuid4().hex[:12]}"
        try:
            placement = await member_lifecycle.place_member(
                s, user_id=user.id, ecosystem=ecosystem, display_name=user.display_name or "Member", member_key=key,
            )
        except ApiError as refusal:
            code = refusal.extra.get("code")
            raise ValueError(f"{code}: {refusal.message}" if code else refusal.message) from None
        payload = member_lifecycle.placement_payload(placement, ecosystem.name)
        await s.commit()
        return payload


# ---------------------------------------------------------------------------
# G-Exchange: shares, needs and collaborations; each tool runs the chat tool of the same rule
# (services/exchange.py via governance_tools), so REST, chat and MCP refuse and allow the same moves.
# ---------------------------------------------------------------------------


async def _exchange_tool(ctx: Context, name: str, args: dict, *, confirm: bool = False) -> dict:
    """Run governance_tools `name` as the token owner (their active ecosystems); refusals become ValueError."""
    from neos_agent.agent.governance_tools import execute_tool

    caller = await _caller(ctx)
    async with _db()() as s:
        active = (await s.scalars(select(Member.ecosystem_id).where(
            Member.user_id == caller.user.id, Member.current_status == "active"))).all()
        result = await execute_tool(name, {**args, "confirmed": confirm}, s, ecosystem_ids=[str(e) for e in active],
                                    caller_user_id=caller.user.id, confirmed_keys=None)
        if result.get("needs_confirmation"):
            return {"needs_confirmation": result["needs_confirmation"],
                    "next": f"Nothing changed. Ask the token owner; only if they agree, call {name} again with confirm=true."}
        if not result.get("success"):
            code = result.get("code")
            raise ValueError(f"{code}: {result['error']}" if code else result["error"])
        await s.commit()
        return {key: value for key, value in result.items() if key != "success"}


@mcp.tool()
async def find_shares_needs(ctx: Context, query: str | None = None, type: str | None = None,
                            category: str | None = None, status: str | None = None) -> dict:
    """Shares, needs and solutions the token owner may see across ecosystems (open ones unless status is given)."""
    return await _exchange_tool(ctx, "find_shares_needs", {"query": query, "type": type, "category": category,
                                                           "status": status})


@mcp.tool()
async def post_share_need(domain: str, type: str, title: str, ctx: Context, description: str | None = None,
                          category: str | None = None, capacity: str | None = None,
                          visibility: str | None = None) -> dict:
    """Post a share, need or solution in a domain as the token owner (visibility public, ecosystem or domain)."""
    args = {"domain": domain, "type": type, "title": title, "description": description, "category": category,
            "capacity": capacity, "visibility": visibility}
    return await _exchange_tool(ctx, "publish_share_need", {k: v for k, v in args.items() if v is not None})


@mcp.tool()
async def respond_to_share_need(post: str, message: str, ctx: Context, confirm: bool = False) -> dict:
    """Message a post's author about it (a direct conversation tagged to the post). Without confirm=true nothing is
    sent and the result says what would be; ask the token owner first."""
    return await _exchange_tool(ctx, "respond_to_share_need", {"post": post, "message": message}, confirm=confirm)


@mcp.tool()
async def update_share_need_status(post: str, status: str, ctx: Context, reason: str | None = None,
                                   fulfilled_by: str | None = None, confirm: bool = False) -> dict:
    """The author: fulfilled / withdrawn / active (reopen or keep open). A steward there: hidden (reason; needs
    confirm=true) or restored."""
    args = {"post": post, "status": status, "reason": reason, "fulfilled_by": fulfilled_by}
    return await _exchange_tool(ctx, "update_share_need_status", {k: v for k, v in args.items() if v is not None},
                                confirm=confirm)


@mcp.tool()
async def approve_collaboration(collaboration: str, ctx: Context, ecosystem: str | None = None) -> dict:
    """Approve one side of a proposed collaboration as a steward of that side (never the proposer's other side)."""
    args = {"collaboration": collaboration, **({"ecosystem": ecosystem} if ecosystem else {})}
    return await _exchange_tool(ctx, "approve_collaboration", args)


@mcp.tool()
async def end_collaboration(collaboration: str, outcome: str, reason: str, ctx: Context, confirm: bool = False) -> dict:
    """Complete or dissolve a collaboration with a reason (a steward of either side; the proposer while proposed).
    Without confirm=true nothing changes."""
    return await _exchange_tool(ctx, "end_collaboration", {"collaboration": collaboration, "outcome": outcome,
                                                           "reason": reason}, confirm=confirm)


# FX-Exchange: record a collaboration's review (wave-c F3); the chat tool of the same name, as REST .../review.
@mcp.tool()
async def review_collaboration(collaboration: str, note: str, ctx: Context, next_review_date: str | None = None) -> dict:
    """Record a review of an active collaboration as a steward of either side: what it found and the next review
    date (YYYY-MM-DD after today; default a year out)."""
    args = {"collaboration": collaboration, "note": note,
            **({"next_review_date": next_review_date} if next_review_date else {})}
    return await _exchange_tool(ctx, "review_collaboration", args)


# ---------------------------------------------------------------------------
# Bridge Rooms MCP tools (8 tools, out-of-band human approval for outbound posts)
# ---------------------------------------------------------------------------


def _bridge_utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _draft_sha256(payload: dict) -> str:
    import json as _json

    raw = _json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def _active_bridge_link(s: AsyncSession, ecosystem_id: uuid.UUID) -> EcosystemBridgeLink:
    link = await s.scalar(
        select(EcosystemBridgeLink)
        .where(
            EcosystemBridgeLink.ecosystem_id == ecosystem_id,
            EcosystemBridgeLink.is_active.is_(True),
        )
        .order_by(EcosystemBridgeLink.created_at.asc())
        .limit(1)
    )
    if link is None:
        raise ValueError("No active Bridge link is configured for this ecosystem")
    return link


@mcp.tool()
async def bridge_rooms(ecosystem_id: str, ctx: Context) -> list[dict]:
    """List Bridge rooms linked to one of the token owner's ecosystems."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _member(s, caller.user.id, eco_uuid)
        link = await _active_bridge_link(s, eco_uuid)
        mlink = await get_member_bridge_link(s, ecosystem_id=eco_uuid, member_id=member.id)
    return await bridge_client.list_rooms(link, mlink)


@mcp.tool()
async def bridge_read_room(
    ecosystem_id: str,
    room_id: str,
    ctx: Context,
    mode: str = "catchup",
    limit: int = 50,
) -> dict:
    """Read recent messages/context from a linked Bridge room."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _member(s, caller.user.id, eco_uuid)
        link = await _active_bridge_link(s, eco_uuid)
        mlink = await get_member_bridge_link(s, ecosystem_id=eco_uuid, member_id=member.id)
    return await bridge_client.read_room(link, mlink, room_id, mode=mode, limit=limit)


@mcp.tool()
async def bridge_read_subject(
    ecosystem_id: str,
    room_id: str,
    subject_id: str,
    ctx: Context,
) -> dict:
    """Read a specific subject thread inside a linked Bridge room."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _member(s, caller.user.id, eco_uuid)
        link = await _active_bridge_link(s, eco_uuid)
        mlink = await get_member_bridge_link(s, ecosystem_id=eco_uuid, member_id=member.id)
    return await bridge_client.read_subject(link, mlink, room_id, subject_id)


@mcp.tool()
async def bridge_agreements(ecosystem_id: str, room_id: str, ctx: Context) -> list[dict]:
    """Read a Bridge room's mirrored agreements and annotate drift against NEOS canonical `version_fingerprint`."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _member(s, caller.user.id, eco_uuid)
        link = await _active_bridge_link(s, eco_uuid)
        mlink = await get_member_bridge_link(s, ecosystem_id=eco_uuid, member_id=member.id)
        neos_agrs = (await s.execute(
            select(Agreement).where(
                Agreement.ecosystem_id == eco_uuid,
                Agreement.status == "active",
            )
        )).scalars().all()
    by_id = {str(a.id): a for a in neos_agrs}
    by_key = {a.agreement_id: a for a in neos_agrs}
    by_title = {(a.title or "").strip().lower(): a for a in neos_agrs}

    room_agrs = await bridge_client.list_room_agreements(link, mlink, room_id)
    annotated: list[dict] = []
    for item in room_agrs:
        neos_agr = (
            by_id.get(str(item.get("neos_agreement_id") or item.get("id") or ""))
            or by_key.get(str(item.get("agreement_id") or ""))
            or by_title.get(str(item.get("title") or "").strip().lower())
        )
        if neos_agr is None:
            annotated.append({
                **item,
                "drift_status": "unregistered_in_neos",
                "neos_version": None,
                "neos_version_fingerprint": None,
            })
        else:
            neos_fp = neos_agr.version_fingerprint or generate_fingerprint(
                neos_agr.title, neos_agr.text, neos_agr.version or "1.0", neos_agr.status or "active"
            )
            room_fp = item.get("version_fingerprint")
            drift = "in_sync" if room_fp and room_fp == neos_fp else "drifted"
            annotated.append({
                **item,
                "drift_status": drift,
                "neos_agreement_id": str(neos_agr.id),
                "neos_version": neos_agr.version,
                "neos_version_fingerprint": neos_fp,
            })
    return annotated


@mcp.tool()
async def bridge_draft(
    ecosystem_id: str,
    room_id: str,
    content: str,
    ctx: Context,
    thread_id: str | None = None,
    title: str | None = None,
    action_kind: str = "post_message",
    open_sealed: bool = False,
) -> dict:
    """Stage an outbound Bridge room post for out-of-band human approval.

    NEVER returns an executable confirmation secret in MCP JSON — the human must
    approve out-of-band via `/api/v1/bridge/me/pending-posts/<id>/approve` or the NEOS UI.
    """
    if open_sealed:
        raise ValueError("openSealed is forbidden on AI/MCP bridge drafts.")
    if not content or not content.strip():
        raise ValueError("content is required")
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    payload = {
        "room_id": room_id.strip(),
        "content": content.strip(),
        "thread_id": thread_id.strip() if thread_id else None,
        "title": title.strip() if title else None,
        "open_sealed": False,
    }
    digest = _draft_sha256(payload)
    now = _bridge_utcnow()

    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        await _active_bridge_link(s, eco_uuid)
        conf = BridgeDraftConfirmation(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            user_id=caller.user.id,
            member_id=member.id,
            auth_session_id=caller.token.auth_session_id,
            room_id=payload["room_id"][:200],
            thread_id=payload["thread_id"][:200] if payload["thread_id"] else None,
            title=payload["title"][:500] if payload["title"] else None,
            action_kind=action_kind[:32],
            payload_json=payload,
            draft_sha256=digest,
            status="pending",
            expires_at=now + timedelta(minutes=30),
        )
        s.add(conf)
        await s.commit()

    return {
        "confirmation_id": str(conf.id),
        "status": "pending",
        "draft_sha256": digest,
        "expires_at": conf.expires_at.isoformat(),
        "approval_endpoint": f"/api/v1/bridge/me/pending-posts/{conf.id}/approve",
        "message": (
            "Draft staged for out-of-band human approval. Ask the human to review and approve it "
            f"in the NEOS UI or via POST /api/v1/bridge/me/pending-posts/{conf.id}/approve, "
            "then call bridge_post(confirmation_id) after they confirm."
        ),
    }


@mcp.tool()
async def bridge_post(
    confirmation_id: str,
    ctx: Context,
    open_sealed: bool = False,
) -> dict:
    """Execute a staged Bridge room post ONLY after the human has approved it out-of-band."""
    if open_sealed:
        raise ValueError("openSealed is forbidden on AI/MCP bridge posts.")
    caller = await _caller(ctx)
    try:
        conf_uuid = uuid.UUID(confirmation_id.strip())
    except (ValueError, AttributeError):
        raise ValueError("confirmation_id must be a valid UUID") from None

    now = _bridge_utcnow()
    async with _db()() as s:
        conf = await s.scalar(
            select(BridgeDraftConfirmation)
            .where(
                BridgeDraftConfirmation.id == conf_uuid,
                BridgeDraftConfirmation.user_id == caller.user.id,
            )
            .with_for_update()
        )
        if conf is None:
            raise ValueError("Bridge draft confirmation not found")
        if conf.status != "approved":
            raise ValueError(
                f"Bridge draft is '{conf.status}', not 'approved'. "
                "The human must approve it out-of-band via /api/v1/bridge/me/pending-posts/<id>/approve first."
            )
        if conf.expires_at <= now:
            conf.status = "expired"
            await s.commit()
            raise ValueError("Bridge draft confirmation has expired")
        payload = conf.payload_json or {}
        if payload.get("open_sealed") or payload.get("openSealed"):
            raise ValueError("openSealed is forbidden on AI/MCP bridge posts.")
        if _draft_sha256(payload) != conf.draft_sha256:
            raise ValueError("Bridge draft integrity check failed (payload digest mismatch)")

        member = await _participant(s, caller.user.id, conf.ecosystem_id)
        link = await _active_bridge_link(s, conf.ecosystem_id)
        mlink = await get_member_bridge_link(s, ecosystem_id=conf.ecosystem_id, member_id=member.id)

        response = await bridge_client.post_to_room(
            link,
            mlink,
            room_id=conf.room_id,
            content=str(payload.get("content") or ""),
            thread_id=conf.thread_id,
            title=conf.title,
            open_sealed=False,
        )
        conf.status = "executed"
        conf.executed_at = now
        ref = response.get("id") or response.get("message_id") or response.get("ref")
        conf.bridge_response_ref = str(ref)[:255] if ref is not None else None
        await s.commit()

    return {
        "confirmation_id": str(conf.id),
        "status": "executed",
        "room_id": conf.room_id,
        "bridge_response_ref": conf.bridge_response_ref,
        "response": response,
    }


@mcp.tool()
async def bridge_share_file(
    ecosystem_id: str,
    room_id: str,
    filename: str,
    content: str,
    ctx: Context,
    folder: str = "Working drafts",
    base_version_id: str | None = None,
) -> dict:
    """Share a watermarked (`Working Draft — Not in Force`) working file into a Bridge room."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        link = await _active_bridge_link(s, eco_uuid)
        mlink = await get_member_bridge_link(s, ecosystem_id=eco_uuid, member_id=member.id)
    return await bridge_client.share_file(
        link,
        mlink,
        room_id=room_id,
        filename=filename,
        content=content,
        folder=folder,
        base_version_id=base_version_id,
    )


@mcp.tool()
async def bridge_promote_to_proposal(
    ecosystem_id: str,
    room_id: str,
    title: str,
    proposed_change: str,
    ctx: Context,
    rationale: str | None = None,
    affected_domain: str | None = None,
    decision_type: str | None = None,
    room_thread_id: str | None = None,
    room_file_version_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Promote a Bridge room working draft into a quarantined NEOS `Proposal` (`room_accepted_at=None`)."""
    caller = await _caller(ctx)
    eco_uuid = _parse_ecosystem_id(ecosystem_id)
    if not title or not title.strip() or not proposed_change or not proposed_change.strip():
        raise ValueError("title and proposed_change are required")

    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        if idempotency_key:
            existing = await s.scalar(
                select(Proposal).where(
                    Proposal.ecosystem_id == eco_uuid,
                    Proposal.room_idempotency_key == idempotency_key.strip(),
                )
            )
            if existing is not None:
                return {
                    "id": str(existing.id),
                    "proposal_id": existing.proposal_id,
                    "status": existing.status,
                    "quarantined": existing.room_accepted_at is None,
                    "created": False,
                    "url": proposal_url(existing),
                }

        proposal = Proposal(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            proposal_id=f"PROP-{uuid.uuid4().hex[:8].upper()}",
            type="policy",
            decision_type=decision_type.strip() if decision_type else None,
            title=title.strip()[:500],
            status="draft",
            proposer=member.display_name,
            proposer_member_id=member.id,
            affected_domain=affected_domain.strip()[:255] if affected_domain else None,
            proposed_change=proposed_change.strip(),
            rationale=(rationale or "").strip(),
            created_date=date.today(),
            from_room=True,
            room_ref=room_id.strip()[:200],
            room_thread_id=room_thread_id.strip()[:200] if room_thread_id else None,
            room_file_version_id=room_file_version_id.strip()[:200] if room_file_version_id else None,
            room_idempotency_key=idempotency_key.strip()[:255] if idempotency_key else None,
            room_accepted_at=None,
        )
        s.add(proposal)
        await s.flush()
        await enqueue_bridge_notice(
            s,
            ecosystem_id=eco_uuid,
            event="draft_received",
            event_key=f"draft_received:{proposal.id}",
            payload=_proposal_notice_payload(proposal, "draft_received"),
        )
        await s.commit()

    return {
        "id": str(proposal.id),
        "proposal_id": proposal.proposal_id,
        "status": proposal.status,
        "quarantined": True,
        "created": True,
        "url": proposal_url(proposal),
    }


# ---------------------------------------------------------------------------
# Feed crawl, notifications, calendar, automations & webhooks (authenticated)
# ---------------------------------------------------------------------------


@mcp.tool()
async def crawl_ecosystem_feed(
    ctx: Context,
    ecosystem_id: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> dict:
    """Crawl recent governance and community activity visible to the owner.

    When `ecosystem_id` is supplied, verifies membership first and returns
    paginated events for that ecosystem; otherwise returns the caller's cross-ecosystem feed.
    """
    caller = await _caller(ctx)
    clamped_limit = max(1, min(int(limit), 50))
    from neos_agent.services import engagement as engagement_svc

    async with _db()() as s:
        target_eco: uuid.UUID | None = None
        if ecosystem_id:
            target_eco = _parse_ecosystem_id(ecosystem_id)
            await _member(s, caller.user.id, target_eco)
        return await engagement_svc.activity_page(
            s,
            caller.user.id,
            ecosystem_id=target_eco,
            cursor=cursor,
            limit=clamped_limit,
        )


@mcp.tool()
async def list_my_notifications(
    ctx: Context,
    unread_only: bool = False,
    cursor: str | None = None,
    limit: int = 20,
) -> dict:
    """List notifications in the owner's inbox, optionally filtered to unread items."""
    caller = await _caller(ctx)
    clamped_limit = max(1, min(int(limit), 50))
    from neos_agent.services import engagement as engagement_svc

    async with _db()() as s:
        return await engagement_svc.inbox_page(
            s,
            caller.user.id,
            unread=bool(unread_only),
            cursor=cursor,
            limit=clamped_limit,
        )


@mcp.tool()
async def mark_notification_read(
    inbox_id: str,
    ctx: Context,
    read: bool = True,
) -> list[dict]:
    """Mark an owned inbox notification item as read or unread."""
    caller = await _caller(ctx)
    try:
        item_uuid = uuid.UUID(str(inbox_id))
    except (ValueError, TypeError) as err:
        raise ValueError("Invalid inbox_id UUID") from err

    from neos_agent.services import engagement as engagement_svc

    async with _db()() as s:
        updated = await engagement_svc.mark_inbox(s, caller.user.id, [item_uuid], read=bool(read))
        await s.commit()
        return updated


@mcp.tool()
async def list_calendar_items(
    ctx: Context,
    ecosystem_id: str | None = None,
    days_ahead: int = 30,
) -> list[dict]:
    """List upcoming governance calendar events and advice/consent/review deadlines for the owner."""
    caller = await _caller(ctx)
    bounded_days = max(1, min(int(days_ahead), 180))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    end = now + timedelta(days=bounded_days)

    from neos_agent.services.calendar import list_calendar_items as _list_calendar

    async with _db()() as s:
        eco_ids: list[uuid.UUID] | None = None
        if ecosystem_id:
            eco_uuid = _parse_ecosystem_id(ecosystem_id)
            await _member(s, caller.user.id, eco_uuid)
            eco_ids = [eco_uuid]
        return await _list_calendar(
            s,
            user_id=caller.user.id,
            start=now,
            end=end,
            ecosystem_ids=eco_ids,
        )


@mcp.tool()
async def list_automation_rules(ctx: Context) -> list[dict]:
    """List automation rules owned by the caller."""
    caller = await _caller(ctx)
    from neos_agent.db.models import AutomationRule
    from neos_agent.services.automations import serialize_rule

    async with _db()() as s:
        rows = (
            await s.scalars(
                select(AutomationRule)
                .where(AutomationRule.owner_user_id == caller.user.id)
                .order_by(AutomationRule.created_at.desc())
            )
        ).all()
        return [serialize_rule(r) for r in rows]


@mcp.tool()
async def preview_my_automation_rule(rule_id: str, ctx: Context) -> dict:
    """Dry-run one of the caller's automation rules without triggering side effects."""
    caller = await _caller(ctx)
    try:
        rule_uuid = uuid.UUID(str(rule_id))
    except (ValueError, TypeError) as err:
        raise ValueError("Invalid rule_id UUID") from err

    from neos_agent.api.policy import can_administer_ecosystem
    from neos_agent.db.models import AutomationRule
    from neos_agent.services.automations import preview_automation_rule

    async with _db()() as s:
        rule = await s.scalar(
            select(AutomationRule).where(
                AutomationRule.id == rule_uuid,
                AutomationRule.owner_user_id == caller.user.id,
            )
        )
        if rule is None:
            raise ValueError("Automation rule not found")
        if rule.scope == "ecosystem" and rule.ecosystem_id is not None:
            member = await _member(s, caller.user.id, rule.ecosystem_id)
            if not can_administer_ecosystem(member, rule.ecosystem_id):
                raise ValueError("Only ecosystem stewards may preview ecosystem automation rules")
        return await preview_automation_rule(s, rule)


@mcp.tool()
async def create_governance_health_audit(
    ecosystem_id: str,
    audit_scope: str,
    findings: str,
    ctx: Context,
    overall_health: str = "healthy",
) -> dict:
    """Create a Layer VII Governance Health Audit draft for an ecosystem."""
    from neos_agent.api import policy
    from neos_agent.services import health as health_svc

    caller = await _caller(ctx)
    eco_uuid = uuid.UUID(ecosystem_id)
    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        independent = await health_svc.has_independent_member(s, eco_uuid)
        if not policy.can_record_audit(member, eco_uuid, has_independent_member=independent):
            raise PermissionError("Independent non-steward member required to record a governance health audit")
        audit = GovernanceHealthAudit(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            audit_id=f"GHA-{date.today().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}",
            audit_date=date.today(),
            auditor=member.display_name,
            auditor_ids=[str(member.id)],
            audit_scope=audit_scope[:255],
            findings=findings,
            capture_risk_indicators={},
            overall_health=overall_health[:50],
            status="draft",
        )
        s.add(audit)
        await s.commit()
        return {
            "id": str(audit.id),
            "audit_id": audit.audit_id,
            "ecosystem_id": str(audit.ecosystem_id),
            "audit_scope": audit.audit_scope,
            "overall_health": audit.overall_health,
            "status": audit.status,
        }


@mcp.tool()
async def create_domain(
    ecosystem_id: str,
    name: str,
    purpose: str,
    ctx: Context,
    domain_slug: str | None = None,
) -> dict:
    """Create a new governance Domain inside an ecosystem (steward/mod+ only)."""
    from neos_agent.api import policy

    caller = await _caller(ctx)
    eco_uuid = uuid.UUID(ecosystem_id)
    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        if not policy.can_create_domain(member):
            raise PermissionError("Steward (mod+) role required to create a governance domain")
        clean_slug = (domain_slug or name).strip().lower().replace(" ", "-")[:80]
        dom_key = f"{clean_slug}-{uuid.uuid4().hex[:4]}"
        dom = Domain(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            domain_id=dom_key,
            name=name.strip()[:200],
            purpose=purpose.strip(),
            version="1.0",
            status="active",
            current_steward=member.display_name,
            steward_id=member.id,
            created_by=member.display_name,
            version_fingerprint=generate_fingerprint(dom_key, purpose.strip(), "1.0", "active"),
        )
        s.add(dom)
        await s.commit()
        return {
            "id": str(dom.id),
            "domain_id": dom.domain_id,
            "name": dom.name,
            "purpose": dom.purpose,
            "status": dom.status,
            "ecosystem_id": str(dom.ecosystem_id),
        }


@mcp.tool()
async def update_domain(
    domain_id: str,
    ctx: Context,
    purpose: str | None = None,
    status: str | None = None,
) -> dict:
    """Update a governance Domain's purpose or status (enforces domain steward/authority policy)."""
    from neos_agent.api import policy

    caller = await _caller(ctx)
    async with _db()() as s:
        dom = await _resolve(s, Domain, domain_id, "domain_id")
        if dom is None:
            raise ValueError(f"Domain not found: {domain_id}")
        member = await _participant(s, caller.user.id, dom.ecosystem_id)
        if not policy.can_edit_domain(member, dom):
            raise PermissionError("Domain steward or ecosystem steward role required to edit domain")
        if status is not None and status.strip() != dom.status:
            if not policy.can_change_domain_authority(member, dom):
                raise PermissionError("Independent ecosystem steward required to change domain status")
            if status.strip() not in {"active", "archived", "paused"}:
                raise ValueError("status must be active, paused, or archived")
            dom.status = status.strip()
        if purpose is not None and purpose.strip():
            dom.purpose = purpose.strip()
        dom.version_fingerprint = generate_fingerprint(dom.domain_id, dom.purpose or "", dom.version, dom.status)
        await s.commit()
        return {
            "id": str(dom.id),
            "domain_id": dom.domain_id,
            "name": dom.name,
            "purpose": dom.purpose,
            "status": dom.status,
        }


@mcp.tool()
async def update_ecosystem_settings(
    ecosystem_id: str,
    ctx: Context,
    description: str | None = None,
    mission: str | None = None,
    tagline: str | None = None,
) -> dict:
    """Update ecosystem description, mission, or tagline (ecosystem administrator only)."""
    from neos_agent.api import policy

    caller = await _caller(ctx)
    eco_uuid = uuid.UUID(ecosystem_id)
    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        if not policy.can_administer_ecosystem(member, eco_uuid):
            raise PermissionError("Ecosystem administrator role required")
        eco = await s.get(Ecosystem, eco_uuid)
        if eco is None:
            raise ValueError("Ecosystem not found")
        if description is not None and hasattr(eco, "description"):
            eco.description = description.strip()
        if mission is not None and hasattr(eco, "mission"):
            eco.mission = mission.strip()
        if tagline is not None and hasattr(eco, "tagline"):
            eco.tagline = tagline.strip()
        await s.commit()
        return {
            "id": str(eco.id),
            "name": eco.name,
            "description": getattr(eco, "description", None),
            "mission": getattr(eco, "mission", None),
            "tagline": getattr(eco, "tagline", None),
        }


@mcp.tool()
async def list_node_admin_audit(ctx: Context, limit: int = 10) -> list[dict]:
    """List recent immutable NodeAdmin audit actions (NodeAdmin operator tool)."""
    from neos_agent.services import node_admin

    caller = await _caller(ctx)
    clamped = max(1, min(int(limit or 10), 50))
    async with _db()() as s:
        await node_admin.authorize(s, caller.user.id, locked=False)
        rows = (
            await s.scalars(
                select(NodeAdminAction)
                .order_by(NodeAdminAction.created_at.desc())
                .limit(clamped)
            )
        ).all()
        return [node_admin.serialize_audit(r) for r in rows]


@mcp.tool()
async def node_operator_inspect_resource(
    resource_type: str,
    resource_id: str,
    ctx: Context,
) -> dict:
    """Inspect an allowlisted platform resource as an audited NodeAdmin operator (fail-closed)."""
    from neos_agent.services import node_admin

    caller = await _caller(ctx)
    try:
        return await node_admin.inspect_resource(
            _db(),
            caller.user.id,
            resource_type,
            resource_id,
            "Technical support",
            source="agent",
        )
    except ApiError as exc:
        await node_admin.log_failure(
            _db(),
            caller.user.id,
            "inspect",
            resource_type,
            resource_id,
            outcome="denied" if exc.status in {401, 403} else "failed",
            source="agent",
        )
        raise ValueError(exc.message) from exc


@mcp.tool()
async def list_projects(ecosystem_id: str, ctx: Context, status: str | None = None) -> list[dict]:
    """List shared Kanban projects in an ecosystem."""
    caller = await _caller(ctx)
    eco_uuid = uuid.UUID(ecosystem_id)
    async with _db()() as s:
        await _participant(s, caller.user.id, eco_uuid)
        stmt = select(Project).where(Project.ecosystem_id == eco_uuid).order_by(Project.updated_at.desc())
        if status:
            stmt = stmt.where(Project.status == status)
        rows = (await s.scalars(stmt)).all()
        return [
            {
                "id": str(p.id),
                "project_key": p.project_key,
                "name": p.name,
                "status": p.status,
                "domain_id": str(p.domain_id) if p.domain_id else None,
                "swimlane_mode": p.swimlane_mode,
            }
            for p in rows
        ]


@mcp.tool()
async def create_project(
    ecosystem_id: str,
    name: str,
    project_key: str,
    ctx: Context,
    description: str | None = None,
    domain_id: str | None = None,
) -> dict:
    """Create a new ecosystem Kanban project (steward/mod+ or domain steward only)."""
    from neos_agent.api import policy
    from neos_agent.services.projects import normalize_project_key
    from neos_agent.db.models.projects import default_status_columns

    caller = await _caller(ctx)
    eco_uuid = uuid.UUID(ecosystem_id)
    key = normalize_project_key(project_key)
    async with _db()() as s:
        member = await _participant(s, caller.user.id, eco_uuid)
        dom_uuid = uuid.UUID(domain_id) if domain_id else None
        is_steward = policy.can_administer_ecosystem(member, eco_uuid) or getattr(member, "role", None) in {"mod", "admin", "owner"}
        is_dom_steward = False
        if dom_uuid:
            dom = await s.get(Domain, dom_uuid)
            is_dom_steward = bool(dom and dom.ecosystem_id == eco_uuid and dom.steward_id == member.id)
        if not (is_steward or is_dom_steward):
            raise PermissionError("Ecosystem steward (mod+) or domain steward role required to create a project")
        proj = Project(
            id=uuid.uuid4(),
            ecosystem_id=eco_uuid,
            domain_id=dom_uuid,
            project_key=key,
            next_item_seq=1,
            name=name.strip()[:200],
            description=(description or "").strip() or None,
            status="active",
            lead_member_id=member.id,
            created_by_member_id=member.id,
            status_columns=default_status_columns(),
            custom_field_defs=[],
        )
        s.add(proj)
        await s.commit()
        return {"id": str(proj.id), "project_key": proj.project_key, "name": proj.name, "ecosystem_id": str(eco_uuid)}


@mcp.tool()
async def create_work_item(
    project_id: str,
    title: str,
    ctx: Context,
    item_type: str = "task",
    status_key: str | None = None,
    priority: str = "medium",
    description: str | None = None,
    estimated_hours: float | None = None,
    story_points: float | None = None,
    due_at: str | None = None,
    linked_governance_kind: str | None = None,
    linked_governance_id: str | None = None,
) -> dict:
    """Create an Epic, Feature, or Task on a project's Kanban board (accepts project UUID or project_key)."""
    from neos_agent.services.projects import column_map_for, parse_iso_utc, validate_governance_target

    caller = await _caller(ctx)
    async with _db()() as s:
        proj = await _resolve(s, Project, project_id, "project_key")
        if proj is None:
            raise ValueError(f"Project not found: {project_id}")
        member = await _participant(s, caller.user.id, proj.ecosystem_id)
        cols = column_map_for(proj)
        col_key = (status_key or next(iter(cols.keys()))).strip().lower()
        if col_key not in cols:
            raise ValueError(f"Unknown status_key '{col_key}'")
        seq = int(proj.next_item_seq or 1)
        proj.next_item_seq = seq + 1
        biz_id = f"{proj.project_key}-{seq}"
        item = WorkItem(
            id=uuid.uuid4(),
            project_id=proj.id,
            ecosystem_id=proj.ecosystem_id,
            business_id=biz_id,
            item_type=item_type if item_type in {"epic", "feature", "task"} else "task",
            domain_id=proj.domain_id,
            title=title.strip()[:300],
            description=(description or "").strip() or None,
            acceptance_criteria=[],
            status_key=col_key,
            status_category=cols[col_key]["category"],
            priority=priority if priority in {"critical", "high", "medium", "low"} else "medium",
            reporter_member_id=member.id,
            assignee_member_id=member.id,
            estimated_hours=estimated_hours,
            remaining_hours=estimated_hours,
            story_points=story_points,
            due_at=parse_iso_utc(due_at) if due_at else None,
        )
        s.add(item)
        await s.flush()
        if linked_governance_kind and linked_governance_id:
            tid = uuid.UUID(linked_governance_id)
            await validate_governance_target(
                s, ecosystem_id=proj.ecosystem_id, target_kind=linked_governance_kind, target_id=tid
            )
            s.add(
                ProjectGovernanceLink(
                    id=uuid.uuid4(),
                    ecosystem_id=proj.ecosystem_id,
                    project_id=proj.id,
                    work_item_id=item.id,
                    target_kind=linked_governance_kind,
                    target_id=tid,
                    relation_type="implements",
                    created_by_member_id=member.id,
                )
            )
        await s.commit()
        return {
            "id": str(item.id),
            "business_id": item.business_id,
            "project_id": str(proj.id),
            "title": item.title,
            "status_key": item.status_key,
            "priority": item.priority,
        }


@mcp.tool()
async def update_work_item(
    item_id: str,
    ctx: Context,
    status_key: str | None = None,
    priority: str | None = None,
    title: str | None = None,
    estimated_hours: float | None = None,
    remaining_hours: float | None = None,
    due_at: str | None = None,
) -> dict:
    """Move or update a Kanban work item (accepts UUID or business_id like GOV-14)."""
    from neos_agent.services.projects import column_map_for, parse_iso_utc
    from neos_agent.db.models._base import naive_utc_now

    caller = await _caller(ctx)
    async with _db()() as s:
        item = await _resolve(s, WorkItem, item_id, "business_id")
        if item is None:
            raise ValueError(f"Work item not found: {item_id}")
        await _participant(s, caller.user.id, item.ecosystem_id)
        proj = await s.get(Project, item.project_id)
        if title:
            item.title = title.strip()[:300]
        if priority in {"critical", "high", "medium", "low"}:
            item.priority = priority
        if estimated_hours is not None:
            item.estimated_hours = estimated_hours
        if remaining_hours is not None:
            item.remaining_hours = remaining_hours
        if due_at is not None:
            item.due_at = parse_iso_utc(due_at)
        if status_key and proj is not None:
            cols = column_map_for(proj)
            sk = status_key.strip().lower().replace(" ", "_")
            if sk not in cols:
                raise ValueError(f"Unknown status_key '{sk}'")
            item.status_key = sk
            item.status_category = cols[sk]["category"]
            if item.status_category == "done":
                item.completed_at = item.completed_at or naive_utc_now()
                item.remaining_hours = 0.0
            else:
                item.completed_at = None
        await s.commit()
        return {
            "id": str(item.id),
            "business_id": item.business_id,
            "status_key": item.status_key,
            "status_category": item.status_category,
            "title": item.title,
        }


@mcp.tool()
async def log_work_item_effort(
    item_id: str,
    hours: float,
    ctx: Context,
    remaining_hours: float | None = None,
    note: str | None = None,
) -> dict:
    """Log effort hours on a work item (accepts UUID or business_id like GOV-14)."""
    if not (0 < hours <= 240):
        raise ValueError("hours must be between 0 and 240")
    caller = await _caller(ctx)
    async with _db()() as s:
        item = await _resolve(s, WorkItem, item_id, "business_id")
        if item is None:
            raise ValueError(f"Work item not found: {item_id}")
        member = await _participant(s, caller.user.id, item.ecosystem_id)
        item.logged_hours = round(float(item.logged_hours or 0.0) + float(hours), 2)
        if remaining_hours is not None:
            item.remaining_hours = max(0.0, float(remaining_hours))
        else:
            base = item.remaining_hours if item.remaining_hours is not None else float(item.estimated_hours or 0.0)
            item.remaining_hours = round(max(0.0, base - float(hours)), 2)
        te = WorkItemTimeEntry(
            id=uuid.uuid4(),
            work_item_id=item.id,
            project_id=item.project_id,
            ecosystem_id=item.ecosystem_id,
            member_id=member.id,
            hours=float(hours),
            remaining_hours_after=item.remaining_hours,
            note=(note or "").strip()[:500] or None,
        )
        s.add(te)
        await s.commit()
        return {
            "time_entry_id": str(te.id),
            "business_id": item.business_id,
            "logged_hours": item.logged_hours,
            "remaining_hours": item.remaining_hours,
        }


@mcp.tool()
async def list_outbound_webhooks(ctx: Context) -> list[dict]:
    """List outbound webhook configurations owned by the caller (signing secrets omitted)."""
    caller = await _caller(ctx)
    from neos_agent.db.models.webhooks import OutboundWebhook
    from neos_agent.services.outbound_webhooks import serialize_webhook

    async with _db()() as s:
        rows = (
            await s.scalars(
                select(OutboundWebhook)
                .where(OutboundWebhook.owner_user_id == caller.user.id)
                .order_by(OutboundWebhook.created_at.desc())
            )
        ).all()
        from neos_agent.api.policy import can_administer_ecosystem

        visible: list[dict] = []
        for hook in rows:
            if hook.scope == "ecosystem":
                member = await _row(s, caller.user.id, hook.ecosystem_id) if hook.ecosystem_id else None
                if not can_administer_ecosystem(member, hook.ecosystem_id):
                    continue
            visible.append(serialize_webhook(hook))
        return visible


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="NEOS governance MCP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    args = parser.parse_args()
    mcp.settings.host = args.host
    mcp.settings.port = args.port
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
