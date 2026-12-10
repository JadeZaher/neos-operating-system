"""Multi-ecosystem hardened Bridge Rooms connector, author quarantine, and durable notice outbox."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import func, or_, select

from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import (
    Agreement,
    BridgeNoticeOutbox,
    CircleMembership,
    Domain,
    Ecosystem,
    EcosystemBridgeLink,
    Member,
    MemberBridgeLink,
    NotificationContact,
    Proposal,
    Team,
    TeamMembership,
    UserExternalIdentity,
)
from neos_agent.services import act_gates
from neos_agent.services.act_gates import Transition, normalize_act_policy
from neos_agent.services.engagement_events import DomainOccurrence, on_domain_occurrence
from neos_agent.services.fingerprint import generate_fingerprint

logger = logging.getLogger(__name__)

EVENTS = (
    "draft_received",
    "became_official",
    "declined",
    "withdrawn",
    "revision_opened",
    "member_onboarded",
)
MAX_TITLE = 500
MAX_BODY = 20000
MAX_ROOM = 200
MAX_ABOUT = 255
PAIR_CODE_TTL_MINUTES = 10
RETRY_BACKOFFS_SECONDS = (2, 10, 30, 120)
MAX_OUTBOX_ATTEMPTS = len(RETRY_BACKOFFS_SECONDS) + 1

REFUSALS: dict[str, tuple[int, str]] = {
    "secret": (403, "Bridge link token is missing, invalid, or inactive."),
    "body": (400, "Request body must be valid JSON with required fields."),
    "too-long": (400, "One or more text fields exceed the allowed length."),
    "no-person": (403, "No active member in this ecosystem matched the supplied room identity."),
    "ambiguous": (403, "Supplied identity matched multiple members; refusing to guess."),
    "no-yes": (403, "This member has not opted in to receiving Bridge room drafts."),
    "bad-ref": (400, "Referenced agreement or domain does not belong to this ecosystem."),
    "unbound-handoff": (400, "Onboarding handoffs must be bound to a device public-key thumbprint or a PIN."),
    "human-only": (400, "Onboarding handoffs must be marked human_only=True."),
}


class BridgeRefused(Exception):
    """Structured refusal raised by Bridge Rooms link operations."""

    def __init__(self, code: str, reason: str | None = None, status: int | None = None):
        default_status, default_reason = REFUSALS.get(code, (400, "Bridge request refused."))
        self.code = code
        self.status = status if status is not None else default_status
        self.reason = reason or default_reason
        super().__init__(self.reason)


def _utcnow() -> datetime:
    """Naive UTC datetime matching SQLAlchemy DateTime columns across SQLite and Postgres."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def base_url() -> str:
    return (os.environ.get("PUBLIC_BASE_URL") or "https://neos.local").rstrip("/")


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sign_payload(raw: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def verify_signature(raw: bytes, secret: str, header_value: str | None) -> bool:
    if not header_value:
        return False
    expected = sign_payload(raw, secret)
    return hmac.compare_digest(expected.encode("utf-8"), header_value.strip().encode("utf-8"))


def generate_room_actor_ref() -> str:
    return f"rm_{secrets.token_urlsafe(18)}"


def generate_bridge_secret() -> str:
    return f"neos_brg_{secrets.token_urlsafe(32)}"


def generate_signing_secret() -> str:
    return f"whsec_{secrets.token_urlsafe(32)}"


def proposal_url(proposal: Proposal) -> str:
    return f"{base_url()}/proposals/{proposal.id}"


def room_quarantine_filter(caller_member_id: uuid.UUID | None):
    """Hide unaccepted room drafts (`from_room=True and room_accepted_at IS NULL`) from non-authors."""
    clauses = [
        Proposal.from_room.is_(False),
        Proposal.room_accepted_at.is_not(None),
    ]
    if caller_member_id is not None:
        clauses.append(Proposal.proposer_member_id == caller_member_id)
    return or_(*clauses)


def is_quarantined_from(proposal: Proposal, caller_member_id: uuid.UUID | None) -> bool:
    """True when `proposal` is an unaccepted room draft that `caller_member_id` must not see."""
    if not proposal.from_room or proposal.room_accepted_at is not None:
        return False
    return caller_member_id is None or proposal.proposer_member_id != caller_member_id


# ---------------------------------------------------------------------------
# Link authentication (constant-time per-ecosystem bearer secret)
# ---------------------------------------------------------------------------


async def authenticate_bridge_link(session, auth_header: str | None) -> EcosystemBridgeLink:
    """Authenticate `Authorization: Bearer <secret>` against `EcosystemBridgeLink.inbound_token_hash`."""
    given = (auth_header or "").strip()
    if not given.lower().startswith("bearer "):
        raise BridgeRefused("secret")
    token = given[7:].strip()
    if not token:
        raise BridgeRefused("secret")

    candidate_hash = hash_token(token)
    links = (await session.execute(
        select(EcosystemBridgeLink).where(EcosystemBridgeLink.is_active.is_(True))
    )).scalars().all()

    matched: EcosystemBridgeLink | None = None
    for link in links:
        if hmac.compare_digest(link.inbound_token_hash.encode("utf-8"), candidate_hash.encode("utf-8")):
            matched = link
    if matched is None:
        raise BridgeRefused("secret")
    return matched


# ---------------------------------------------------------------------------
# Member opt-in & zero-PII pairing
# ---------------------------------------------------------------------------


async def get_member_bridge_link(
    session,
    *,
    ecosystem_id: uuid.UUID,
    member_id: uuid.UUID,
) -> MemberBridgeLink | None:
    return await session.scalar(
        select(MemberBridgeLink).where(
            MemberBridgeLink.ecosystem_id == ecosystem_id,
            MemberBridgeLink.member_id == member_id,
        )
    )


async def get_or_create_member_bridge_link(
    session,
    *,
    member: Member,
) -> MemberBridgeLink:
    existing = await get_member_bridge_link(
        session, ecosystem_id=member.ecosystem_id, member_id=member.id
    )
    if existing is not None:
        return existing
    row = MemberBridgeLink(
        id=uuid.uuid4(),
        ecosystem_id=member.ecosystem_id,
        member_id=member.id,
        user_id=member.user_id,
        room_actor_ref=generate_room_actor_ref(),
    )
    session.add(row)
    await session.flush()
    return row


async def set_member_room_consent(session, member: Member, allow: bool) -> MemberBridgeLink:
    """Enable or revoke Bridge room draft promotion for `member` (no email required)."""
    link = await get_or_create_member_bridge_link(session, member=member)
    now = _utcnow()
    if allow:
        if not link.room_actor_ref:
            link.room_actor_ref = generate_room_actor_ref()
        link.allow_room_drafts_at = link.allow_room_drafts_at or now
        link.revoked_at = None
    else:
        link.allow_room_drafts_at = None
        link.revoked_at = now
        link.pair_code_hash = None
        link.pair_code_expires_at = None
    await session.flush()
    return link


async def mint_pair_code(session, member: Member) -> tuple[MemberBridgeLink, str, datetime]:
    """Mint a short-lived single-use pairing code for zero-PII `rm_...` binding."""
    link = await get_or_create_member_bridge_link(session, member=member)
    if not link.room_actor_ref:
        link.room_actor_ref = generate_room_actor_ref()
    raw_code = f"PAIR-{secrets.token_hex(4).upper()}"
    expires_at = _utcnow() + timedelta(minutes=PAIR_CODE_TTL_MINUTES)
    link.pair_code_hash = hash_token(raw_code)
    link.pair_code_expires_at = expires_at
    link.revoked_at = None
    await session.flush()
    return link, raw_code, expires_at


async def redeem_pair_code(
    session,
    *,
    ecosystem_id: uuid.UUID,
    pair_code: str,
    bridge_room_id: str | None = None,
) -> MemberBridgeLink:
    """Redeem a single-use pairing code inside `ecosystem_id` and return the member's `room_actor_ref`."""
    code = (pair_code or "").strip().upper()
    if not code:
        raise BridgeRefused("body", "pair_code is required.")
    candidate_hash = hash_token(code)
    now = _utcnow()
    rows = (await session.execute(
        select(MemberBridgeLink).where(
            MemberBridgeLink.ecosystem_id == ecosystem_id,
            MemberBridgeLink.pair_code_hash.is_not(None),
            MemberBridgeLink.revoked_at.is_(None),
        )
    )).scalars().all()
    matched: MemberBridgeLink | None = None
    for row in rows:
        if row.pair_code_hash and hmac.compare_digest(
            row.pair_code_hash.encode("utf-8"), candidate_hash.encode("utf-8")
        ):
            matched = row
    if matched is None or matched.pair_code_expires_at is None or matched.pair_code_expires_at <= now:
        raise BridgeRefused("secret", "Pairing code is invalid or expired.", status=403)
    matched.pair_code_hash = None
    matched.pair_code_expires_at = None
    if bridge_room_id:
        matched.bridge_room_id = bridge_room_id[:200]
    if not matched.room_actor_ref:
        matched.room_actor_ref = generate_room_actor_ref()
    await session.flush()
    return matched


# ---------------------------------------------------------------------------
# Author resolution (room_actor_ref -> azoa_id -> verified email fallback)
# ---------------------------------------------------------------------------


def _clean_text(body: dict, key: str, limit: int, *, required: bool = False) -> str | None:
    value = body.get(key)
    if value is None or value == "":
        if required:
            raise BridgeRefused("body", f"'{key}' is required.")
        return None
    if not isinstance(value, str):
        raise BridgeRefused("body", f"'{key}' must be a string.")
    value = value.strip()
    if required and not value:
        raise BridgeRefused("body", f"'{key}' cannot be blank.")
    if len(value) > limit:
        raise BridgeRefused("too-long", f"'{key}' exceeds {limit} characters.")
    return value or None


async def resolve_room_author(
    session,
    ecosystem_id: uuid.UUID,
    body: dict,
) -> tuple[Member, MemberBridgeLink]:
    """Resolve an active, opted-in author inside `ecosystem_id`:
    1. `room_actor_ref` (anonymous Tier 0)
    2. `azoa_id` (`UserExternalIdentity`)
    3. Unambiguous verified `NotificationContact(channel='email')` (`limit(2)` fail-closed)
    """
    room_actor_ref = _clean_text(body, "room_actor_ref", 100)
    azoa_id = _clean_text(body, "azoa_id", 255)
    person_email = _clean_text(body, "person_email", 320)

    member: Member | None = None
    member_link: MemberBridgeLink | None = None

    if room_actor_ref:
        member_link = await session.scalar(
            select(MemberBridgeLink).where(
                MemberBridgeLink.ecosystem_id == ecosystem_id,
                MemberBridgeLink.room_actor_ref == room_actor_ref,
                MemberBridgeLink.revoked_at.is_(None),
            )
        )
        if member_link is None:
            raise BridgeRefused("no-person")
        member = await session.scalar(
            restrict_to_ecosystems(
                select(Member).where(Member.id == member_link.member_id),
                Member,
                [ecosystem_id],
                include_shared=False,
            )
        )
    elif azoa_id:
        matches = (await session.execute(
            restrict_to_ecosystems(
                select(Member)
                .join(UserExternalIdentity, UserExternalIdentity.user_id == Member.user_id)
                .where(
                    UserExternalIdentity.provider == "azoa",
                    UserExternalIdentity.revoked_at.is_(None),
                    or_(
                        UserExternalIdentity.correlation_id == azoa_id,
                        UserExternalIdentity.subject == azoa_id,
                    ),
                ),
                Member,
                [ecosystem_id],
                include_shared=False,
            ).limit(2)
        )).scalars().all()
        if len(matches) > 1:
            raise BridgeRefused("ambiguous")
        if len(matches) == 1:
            member = matches[0]
    elif person_email:
        matches = (await session.execute(
            restrict_to_ecosystems(
                select(Member)
                .join(NotificationContact, NotificationContact.user_id == Member.user_id)
                .where(
                    NotificationContact.channel == "email",
                    func.lower(NotificationContact.destination) == person_email.lower(),
                    NotificationContact.verified_at.is_not(None),
                    NotificationContact.revoked_at.is_(None),
                    NotificationContact.suppressed_at.is_(None),
                ),
                Member,
                [ecosystem_id],
                include_shared=False,
            ).limit(2)
        )).scalars().all()
        if len(matches) > 1:
            raise BridgeRefused("ambiguous")
        if len(matches) == 1:
            member = matches[0]
    else:
        raise BridgeRefused("body", "One of 'room_actor_ref', 'azoa_id', or 'person_email' is required.")

    if member is None or member.current_status != "active":
        raise BridgeRefused("no-person")

    if member_link is None:
        member_link = await get_member_bridge_link(
            session, ecosystem_id=ecosystem_id, member_id=member.id
        )
    if (
        member_link is None
        or member_link.revoked_at is not None
        or member_link.allow_room_drafts_at is None
    ):
        raise BridgeRefused("no-yes")

    return member, member_link


# ---------------------------------------------------------------------------
# Inbound room draft proposal promotion (quarantined until author accepts)
# ---------------------------------------------------------------------------


async def _validated_agreement_id(
    session, ecosystem_id: uuid.UUID, raw_id: Any, field_name: str
) -> uuid.UUID | None:
    if raw_id is None or raw_id == "":
        return None
    try:
        agr_uuid = uuid.UUID(str(raw_id))
    except (ValueError, TypeError):
        raise BridgeRefused("bad-ref", f"'{field_name}' must be a valid UUID.") from None
    agr = await session.scalar(
        restrict_to_ecosystems(
            select(Agreement).where(Agreement.id == agr_uuid),
            Agreement,
            [ecosystem_id],
            include_shared=False,
        )
    )
    if agr is None:
        raise BridgeRefused("bad-ref", f"'{field_name}' does not belong to this ecosystem.")
    return agr.id


async def receive_room_proposal(
    session,
    link: EcosystemBridgeLink,
    body: dict,
) -> tuple[Proposal, bool]:
    """Receive an inbound Bridge room draft proposal scoped to `link.ecosystem_id`.

    Deduplicates idempotently on `(ecosystem_id, room_idempotency_key)`, saves the
    proposal quarantined (`from_room=True, room_accepted_at=None`), and enqueues
    `draft_received` in `BridgeNoticeOutbox` within the same transaction.
    """
    if not isinstance(body, dict):
        raise BridgeRefused("body")

    title = _clean_text(body, "title", MAX_TITLE, required=True)
    proposed_change = (
        _clean_text(body, "body", MAX_BODY)
        or _clean_text(body, "proposed_change", MAX_BODY)
    )
    if not proposed_change:
        raise BridgeRefused("body", "'body' (or 'proposed_change') is required.")

    room_ref = _clean_text(body, "room", MAX_ROOM) or _clean_text(body, "room_ref", MAX_ROOM)
    room_thread_id = _clean_text(body, "room_thread_id", MAX_ROOM) or _clean_text(body, "thread_id", MAX_ROOM)
    room_file_version_id = _clean_text(body, "room_file_version_id", MAX_ROOM) or _clean_text(
        body, "file_version_id", MAX_ROOM
    )
    room_about = _clean_text(body, "about", MAX_ABOUT) or _clean_text(body, "room_about", MAX_ABOUT)
    idempotency_key = _clean_text(body, "idempotency_key", 255) or _clean_text(
        body, "room_idempotency_key", 255
    )

    member, _ = await resolve_room_author(session, link.ecosystem_id, body)

    # Idempotent deduplication on (ecosystem_id, room_idempotency_key)
    if idempotency_key:
        existing = await session.scalar(
            restrict_to_ecosystems(
                select(Proposal).where(Proposal.room_idempotency_key == idempotency_key),
                Proposal,
                [link.ecosystem_id],
                include_shared=False,
            )
        )
        if existing is not None:
            return existing, False

    rationale = _clean_text(body, "rationale", MAX_BODY) or ""
    decision_type = _clean_text(body, "decision_type", 50)
    proposal_type = _clean_text(body, "type", 50) or "policy"
    affected_domain = _clean_text(body, "affected_domain", 255) or _clean_text(body, "team", 255)
    governing_agreement_id = await _validated_agreement_id(
        session, link.ecosystem_id, body.get("governing_agreement_id"), "governing_agreement_id"
    )
    amends_agreement_id = await _validated_agreement_id(
        session, link.ecosystem_id, body.get("amends_agreement_id"), "amends_agreement_id"
    )

    raw_policy = body.get("act_policy")
    if raw_policy is None and isinstance(body.get("test_cases"), list):
        raw_policy = {"test_cases": body["test_cases"]}
    act_policy = None
    if raw_policy is not None:
        if not isinstance(raw_policy, dict):
            raise BridgeRefused("body", "'act_policy' must be a JSON object.")
        act_policy = normalize_act_policy(raw_policy)

    template_answers = body.get("template_answers")
    if template_answers is not None and not isinstance(template_answers, dict):
        raise BridgeRefused("body", "'template_answers' must be a JSON object.")

    proposal = Proposal(
        id=uuid.uuid4(),
        ecosystem_id=link.ecosystem_id,
        proposal_id=f"PROP-{uuid.uuid4().hex[:8].upper()}",
        type=proposal_type,
        decision_type=decision_type,
        title=title,
        status="draft",
        proposer=member.display_name,
        proposer_member_id=member.id,
        affected_domain=affected_domain,
        proposed_change=proposed_change,
        rationale=rationale,
        created_date=date.today(),
        act_policy=act_policy,
        governing_agreement_id=governing_agreement_id,
        amends_agreement_id=amends_agreement_id,
        from_room=True,
        room_ref=room_ref,
        room_thread_id=room_thread_id,
        room_file_version_id=room_file_version_id,
        room_about=room_about,
        room_idempotency_key=idempotency_key,
        room_accepted_at=None,
        template_answers=template_answers,
    )
    session.add(proposal)
    await session.flush()

    await enqueue_bridge_notice(
        session,
        ecosystem_id=link.ecosystem_id,
        event="draft_received",
        event_key=f"draft_received:{proposal.id}",
        payload=_proposal_notice_payload(proposal, "draft_received"),
        bridge_link_id=link.id,
    )
    return proposal, True


# ---------------------------------------------------------------------------
# Ecosystem-scoped read exports (teams & canonical agreements)
# ---------------------------------------------------------------------------


async def export_ecosystem_teams(session, link: EcosystemBridgeLink) -> list[dict]:
    """Export domains/teams + opted-in active members strictly scoped to `link.ecosystem_id`.

    Zero raw DIDs, zero emails, zero cross-ecosystem leaks.
    """
    eco_id = link.ecosystem_id
    opted_in_rows = (await session.execute(
        restrict_to_ecosystems(
            select(Member, MemberBridgeLink)
            .join(
                MemberBridgeLink,
                (MemberBridgeLink.member_id == Member.id)
                & (MemberBridgeLink.ecosystem_id == Member.ecosystem_id),
            )
            .where(
                Member.current_status == "active",
                MemberBridgeLink.allow_room_drafts_at.is_not(None),
                MemberBridgeLink.revoked_at.is_(None),
            ),
            Member,
            [eco_id],
            include_shared=False,
        )
    )).all()

    by_member_id: dict[uuid.UUID, tuple[Member, MemberBridgeLink]] = {
        m.id: (m, mlink) for m, mlink in opted_in_rows
    }
    user_ids = [m.user_id for m, _ in opted_in_rows]
    azoa_by_user: dict[uuid.UUID, str] = {}
    if user_ids:
        ext_rows = (await session.execute(
            select(UserExternalIdentity).where(
                UserExternalIdentity.user_id.in_(user_ids),
                UserExternalIdentity.provider == "azoa",
                UserExternalIdentity.revoked_at.is_(None),
            )
        )).scalars().all()
        for ext in ext_rows:
            if ext.correlation_id:
                azoa_by_user[ext.user_id] = ext.correlation_id

    def _person_dict(member_id: uuid.UUID) -> dict | None:
        entry = by_member_id.get(member_id)
        if entry is None:
            return None
        member, mlink = entry
        item: dict[str, Any] = {
            "name": member.display_name,
            "room_actor_ref": mlink.room_actor_ref,
            "on": True,
        }
        azoa_val = azoa_by_user.get(member.user_id)
        if azoa_val:
            item["azoa_id"] = azoa_val
        return item

    results: list[dict] = []

    domains = (await session.execute(
        restrict_to_ecosystems(
            select(Domain).order_by(Domain.name),
            Domain,
            [eco_id],
            include_shared=False,
        )
    )).scalars().all()
    domain_names = {d.id: d.name for d in domains}
    for domain in domains:
        cm_ids = (await session.execute(
            select(CircleMembership.member_id).where(
                CircleMembership.domain_id == domain.id,
                CircleMembership.status == "active",
            )
        )).scalars().all()
        people = [p for mid in cm_ids if (p := _person_dict(mid)) is not None]
        people.sort(key=lambda p: (p["name"] or "").lower())
        results.append({
            "kind": "domain",
            "id": str(domain.id),
            "team": domain.name,
            "part_of": domain_names.get(domain.parent_domain_id),
            "people": people,
        })

    teams = (await session.execute(
        restrict_to_ecosystems(
            select(Team).order_by(Team.name),
            Team,
            [eco_id],
            include_shared=False,
        )
    )).scalars().all()
    for team in teams:
        tm_ids = (await session.execute(
            select(TeamMembership.member_id).where(
                TeamMembership.team_id == team.id,
                TeamMembership.status == "active",
            )
        )).scalars().all()
        people = [p for mid in tm_ids if (p := _person_dict(mid)) is not None]
        people.sort(key=lambda p: (p["name"] or "").lower())
        results.append({
            "kind": "team",
            "id": str(team.id),
            "team": team.name,
            "part_of": domain_names.get(team.domain_id) if getattr(team, "domain_id", None) else None,
            "people": people,
        })

    return results


async def export_ecosystem_agreements(session, link: EcosystemBridgeLink) -> list[dict]:
    """Export read-only canonical in-force agreements for `link.ecosystem_id` with version fingerprints."""
    agreements = (await session.execute(
        restrict_to_ecosystems(
            select(Agreement)
            .where(Agreement.status == "active")
            .order_by(Agreement.title),
            Agreement,
            [link.ecosystem_id],
            include_shared=False,
        )
    )).scalars().all()
    out = []
    for agr in agreements:
        fp = agr.version_fingerprint or generate_fingerprint(
            agr.title, agr.text, agr.version or "1.0", agr.status or "active"
        )
        out.append({
            "id": str(agr.id),
            "agreement_id": agr.agreement_id,
            "title": agr.title,
            "type": agr.type,
            "domain": agr.domain,
            "version": agr.version,
            "version_fingerprint": fp,
            "plain_summary": agr.plain_summary,
            "ratification_date": agr.ratification_date.isoformat() if agr.ratification_date else None,
            "read_only": True,
        })
    return out


# ---------------------------------------------------------------------------
# Durable transactional BridgeNoticeOutbox + lifecycle hooks
# ---------------------------------------------------------------------------


def _summary(text: str | None, limit: int = 280) -> str:
    words = " ".join((text or "").split())
    return words if len(words) <= limit else words[: limit - 3].rstrip() + "..."


def _proposal_notice_payload(proposal: Proposal, event: str) -> dict:
    official = event == "became_official"
    return {
        "event": event,
        "kind": "proposal",
        "ecosystem_id": str(proposal.ecosystem_id),
        "proposal_id": str(proposal.id),
        "proposal_key": proposal.proposal_id,
        "title": proposal.title,
        "team": proposal.affected_domain,
        "room": proposal.room_ref if proposal.from_room else None,
        "thread_id": proposal.room_thread_id if proposal.from_room else None,
        "summary": _summary(proposal.proposed_change),
        "text": (proposal.ratified_text or proposal.proposed_change or "") if official else None,
        "decided_at": _utcnow().isoformat() if event != "draft_received" else None,
        "url": proposal_url(proposal),
    }


def _agreement_notice_payload(agreement: Agreement, event: str) -> dict:
    fp = agreement.version_fingerprint or generate_fingerprint(
        agreement.title, agreement.text, agreement.version or "1.0", agreement.status or "active"
    )
    return {
        "event": event,
        "kind": "agreement",
        "ecosystem_id": str(agreement.ecosystem_id),
        "agreement_id": str(agreement.id),
        "agreement_key": agreement.agreement_id,
        "title": agreement.title,
        "version": agreement.version,
        "version_fingerprint": fp,
        "summary": _summary(agreement.plain_summary or agreement.text),
        "decided_at": _utcnow().isoformat(),
        "url": f"{base_url()}/agreements/{agreement.id}",
    }


async def enqueue_bridge_notice(
    session,
    *,
    ecosystem_id: uuid.UUID,
    event: str,
    event_key: str,
    payload: dict,
    bridge_link_id: uuid.UUID | None = None,
) -> list[BridgeNoticeOutbox]:
    """Write durable `BridgeNoticeOutbox` rows inside the caller's DB transaction."""
    if bridge_link_id is not None:
        links = (await session.execute(
            select(EcosystemBridgeLink).where(
                EcosystemBridgeLink.id == bridge_link_id,
                EcosystemBridgeLink.ecosystem_id == ecosystem_id,
                EcosystemBridgeLink.is_active.is_(True),
            )
        )).scalars().all()
    else:
        links = (await session.execute(
            select(EcosystemBridgeLink).where(
                EcosystemBridgeLink.ecosystem_id == ecosystem_id,
                EcosystemBridgeLink.is_active.is_(True),
            )
        )).scalars().all()

    created: list[BridgeNoticeOutbox] = []
    now = _utcnow()
    for link in links:
        scoped_key = f"{event_key}:{link.id}"
        exists = await session.scalar(
            select(BridgeNoticeOutbox.id).where(BridgeNoticeOutbox.event_key == scoped_key)
        )
        if exists is not None:
            continue
        row = BridgeNoticeOutbox(
            id=uuid.uuid4(),
            ecosystem_id=ecosystem_id,
            bridge_link_id=link.id,
            event_key=scoped_key,
            payload={**payload, "event": event},
            state="pending",
            attempt_count=0,
            due_at=now,
        )
        session.add(row)
        created.append(row)
    if created:
        await session.flush()
    return created


async def _default_post(url: str, raw: bytes, signature: str) -> int:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            url,
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-NEOS-Signature": signature,
            },
        )
    return resp.status_code


OutboxPoster = Callable[[str, bytes, str], Awaitable[int]]


async def drain_bridge_notice_outbox(
    session,
    *,
    post: OutboxPoster | None = None,
    limit: int = 50,
) -> dict[str, int]:
    """Deliver due `BridgeNoticeOutbox` rows signed with `X-NEOS-Signature: sha256=<HMAC-SHA256>`."""
    now = _utcnow()
    rows = (await session.execute(
        select(BridgeNoticeOutbox)
        .where(
            BridgeNoticeOutbox.state == "pending",
            BridgeNoticeOutbox.due_at <= now,
        )
        .order_by(BridgeNoticeOutbox.due_at.asc(), BridgeNoticeOutbox.created_at.asc())
        .limit(limit)
    )).scalars().all()

    poster = post or _default_post
    counts = {"sent": 0, "retried": 0, "failed": 0, "skipped": 0}

    for row in rows:
        link = await session.get(EcosystemBridgeLink, row.bridge_link_id)
        if link is None or not link.is_active or not (link.notice_url or "").strip():
            row.state = "skipped"
            row.last_error = "Bridge link inactive or notice_url not configured"
            counts["skipped"] += 1
            continue

        raw = json.dumps(row.payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        signature = sign_payload(raw, link.outbound_signing_secret)
        row.attempt_count += 1
        try:
            status = await poster(link.notice_url.strip(), raw, signature)
            if 200 <= status < 300:
                row.state = "sent"
                row.last_error = None
                counts["sent"] += 1
                continue
            err = f"HTTP {status}"
        except Exception as exc:
            err = f"Transport error ({type(exc).__name__})"

        row.last_error = err[:255]
        if row.attempt_count >= MAX_OUTBOX_ATTEMPTS:
            row.state = "failed"
            counts["failed"] += 1
        else:
            backoff_idx = min(row.attempt_count - 1, len(RETRY_BACKOFFS_SECONDS) - 1)
            row.due_at = now + timedelta(seconds=RETRY_BACKOFFS_SECONDS[backoff_idx])
            counts["retried"] += 1

    await session.flush()
    return counts


# ---------------------------------------------------------------------------
# act_gates.on_transition + engagement_events.on_domain_occurrence hooks
# ---------------------------------------------------------------------------

_HOOKS_REGISTERED = False


async def _on_act_transition(session, transition: Transition) -> None:
    record = transition.record
    if isinstance(record, Proposal):
        if transition.target == "ratified":
            await enqueue_bridge_notice(
                session,
                ecosystem_id=record.ecosystem_id,
                event="became_official",
                event_key=f"became_official:proposal:{record.id}:{record.version}",
                payload=_proposal_notice_payload(record, "became_official"),
            )
        elif transition.target == "withdrawn":
            await enqueue_bridge_notice(
                session,
                ecosystem_id=record.ecosystem_id,
                event="withdrawn",
                event_key=f"withdrawn:proposal:{record.id}",
                payload=_proposal_notice_payload(record, "withdrawn"),
            )
        elif transition.target == "advice" and transition.source not in ("draft", "advice"):
            await enqueue_bridge_notice(
                session,
                ecosystem_id=record.ecosystem_id,
                event="revision_opened",
                event_key=f"revision_opened:proposal:{record.id}:{record.version}",
                payload=_proposal_notice_payload(record, "revision_opened"),
            )
    elif isinstance(record, Agreement):
        if transition.target == "active":
            await enqueue_bridge_notice(
                session,
                ecosystem_id=record.ecosystem_id,
                event="became_official",
                event_key=f"became_official:agreement:{record.id}:{record.version}",
                payload=_agreement_notice_payload(record, "became_official"),
            )


async def _on_domain_event(session, occurrence: DomainOccurrence) -> None:
    if occurrence.ecosystem_id is None:
        return
    if occurrence.kind in ("member", "member_status", "member_lifecycle") and (
        occurrence.metadata.get("to_status") == "active"
        or occurrence.action in ("activated", "member_activated")
    ):
        member = occurrence.source if isinstance(occurrence.source, Member) else None
        member_id = occurrence.member_id or (member.id if member is not None else None)
        if member_id is None:
            return
        if member is None:
            member = await session.get(Member, member_id)
        mlink = await get_member_bridge_link(
            session, ecosystem_id=occurrence.ecosystem_id, member_id=member_id
        )
        payload = {
            "event": "member_onboarded",
            "kind": "member",
            "ecosystem_id": str(occurrence.ecosystem_id),
            "member_id": str(member_id),
            "display_name": member.display_name if member is not None else None,
            "room_actor_ref": mlink.room_actor_ref if mlink is not None else None,
            "onboarded_at": _utcnow().isoformat(),
        }
        await enqueue_bridge_notice(
            session,
            ecosystem_id=occurrence.ecosystem_id,
            event="member_onboarded",
            event_key=f"member_onboarded:{member_id}",
            payload=payload,
        )


def register_bridge_hooks() -> None:
    """Idempotently hook `act_gates.on_transition` and `on_domain_occurrence` for durable Bridge notices."""
    global _HOOKS_REGISTERED
    if _HOOKS_REGISTERED:
        return
    if _on_act_transition not in act_gates._TRANSITION_LISTENERS:
        act_gates.on_transition(_on_act_transition)
    on_domain_occurrence(_on_domain_event)
    _HOOKS_REGISTERED = True
