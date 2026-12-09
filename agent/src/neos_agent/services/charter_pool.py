"""Multi-ecosystem 9-section Circle Charter & Pool Canvas service.

Generalizes neos-den's GenPlan + The Pool across any NEOS ecosystem and domain:
- 9 standard sections + completeness % calculation
- 4-choice-section Match % (agreement_fields, roles_and_teams, funds_and_distribution, marketing_and_sharing)
- The Pool lifecycle: drafts, required_badges & joining_note, peer join petitions,
  accept/decline (closed side-door invariant: never bypasses ecosystem join_gates or
  elevates Member.current_status), steward 3-way section merge, promotion to Primary Charter
- Official Charter Lock (403 on structural edits) with audited operational exceptions
  for charter members (`next_steps` + immutable `_next_steps_log` and per-solution marks)
- Sanitized self-contained offline export (JSON and standalone HTML)
"""
from __future__ import annotations

import copy
import html
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.db.models import (
    CircleCharter,
    CircleCharterMember,
    CircleCharterPetition,
    CircleCharterSolutionMark,
    Domain,
    Member,
)

# ---------------------------------------------------------------------------
# 9 Standard Sections & Matching Metadata
# ---------------------------------------------------------------------------

STANDARD_SECTION_KEYS: tuple[str, ...] = (
    "vision_mission",
    "values_and_principles",
    "scope",
    "agreement_fields",
    "roles_and_teams",
    "funds_and_distribution",
    "marketing_and_sharing",
    "next_steps",
    "coherency_with_collective",
)

SECTION_CHAPTERS: list[tuple[str, list[str]]] = [
    ("Who we are", ["vision_mission", "values_and_principles", "scope"]),
    ("How we work together", ["agreement_fields", "roles_and_teams"]),
    ("How value flows and how we share", ["funds_and_distribution", "marketing_and_sharing"]),
    ("Where we go next", ["next_steps", "coherency_with_collective"]),
]

SECTION_LABELS: dict[str, str] = {
    "vision_mission": "Vision & Mission",
    "values_and_principles": "Values & Principles",
    "scope": "Scope",
    "agreement_fields": "Accountability & Agreement Fields",
    "roles_and_teams": "Roles & Teams",
    "funds_and_distribution": "Funds & Distribution",
    "marketing_and_sharing": "Marketing & Sharing",
    "next_steps": "Next Steps",
    "coherency_with_collective": "Coherency with the Larger Collective",
}

MATCH_SECTIONS: tuple[str, ...] = (
    "agreement_fields",
    "roles_and_teams",
    "funds_and_distribution",
    "marketing_and_sharing",
)

_TEAM_LATER_MARKER = "filled with team"

LOCKED_ERROR_MESSAGE = "Official charter can only be amended via proposal"


class CharterPoolError(Exception):
    """Domain error with an HTTP status code for the API layer."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class CharterLockedError(CharterPoolError):
    """Raised when attempting a structural mutation on a locked official charter."""

    def __init__(self, message: str = LOCKED_ERROR_MESSAGE):
        super().__init__(403, message)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _section_text(val: Any) -> str:
    if isinstance(val, dict):
        return _section_text(val.get("output_text"))
    if isinstance(val, list):
        return ", ".join(str(v) for v in val if v)
    return (str(val) if val is not None else "").strip()


def _choice_key(val: Any) -> str | None:
    if isinstance(val, dict):
        ck = val.get("choice_key")
        if isinstance(ck, str) and ck.strip():
            return ck.strip()
    return None


def compute_charter_completeness(sections: dict[str, Any] | None) -> int:
    """Return 0-100 percentage of the 9 standard sections filled with real content."""
    sd = sections if isinstance(sections, dict) else {}
    completed = 0
    for key in STANDARD_SECTION_KEYS:
        val = sd.get(key)
        if val is None:
            continue
        text = _section_text(val)
        ck = _choice_key(val)
        if text and _TEAM_LATER_MARKER not in text.lower():
            completed += 1
        elif ck:
            completed += 1
    return round(100 * completed / len(STANDARD_SECTION_KEYS))


def compute_charter_match_detail(
    draft_sections: dict[str, Any] | None,
    primary_sections: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compare two charters across the 4 choice sections and return match breakdown."""
    draft = draft_sections if isinstance(draft_sections, dict) else {}
    primary = primary_sections if isinstance(primary_sections, dict) else {}

    matched: list[str] = []
    mismatched: list[str] = []
    per_section: dict[str, float] = {}

    for key in MATCH_SECTIONS:
        ka = _choice_key(draft.get(key))
        kb = _choice_key(primary.get(key))
        if not ka or not kb:
            continue
        if ka == kb:
            matched.append(key)
            per_section[key] = 1.0
        else:
            mismatched.append(key)
            per_section[key] = 0.0

    compared = len(per_section)
    pct = round(100 * sum(per_section.values()) / compared) if compared else 0
    return {
        "match_pct": pct,
        "matched_sections": matched,
        "mismatched_sections": mismatched,
        "compared_count": compared,
        "per_section": per_section,
    }


def compute_charter_match_pct(
    draft_sections: dict[str, Any] | None,
    primary_sections: dict[str, Any] | None,
) -> int:
    """Return 0-100 Match % across the 4 choice sections."""
    return int(compute_charter_match_detail(draft_sections, primary_sections)["match_pct"])


# ---------------------------------------------------------------------------
# Membership Helpers
# ---------------------------------------------------------------------------

async def get_charter_member(
    session: AsyncSession,
    charter_id: uuid.UUID,
    member_id: uuid.UUID,
) -> CircleCharterMember | None:
    return await session.scalar(
        select(CircleCharterMember).where(
            CircleCharterMember.charter_id == charter_id,
            CircleCharterMember.member_id == member_id,
        )
    )


async def ensure_charter_member(
    session: AsyncSession,
    charter_id: uuid.UUID,
    member_id: uuid.UUID,
    role: str = "member",
) -> CircleCharterMember:
    """Idempotently add a member to a charter without ever mutating Member.current_status."""
    existing = await get_charter_member(session, charter_id, member_id)
    if existing is not None:
        return existing
    row = CircleCharterMember(
        id=uuid.uuid4(),
        charter_id=charter_id,
        member_id=member_id,
        role=role,
    )
    session.add(row)
    await session.flush()
    return row


# ---------------------------------------------------------------------------
# Charter Lifecycle Operations
# ---------------------------------------------------------------------------

async def create_charter(
    session: AsyncSession,
    *,
    ecosystem_id: uuid.UUID,
    author_member: Member,
    title: str,
    domain_id: uuid.UUID | None = None,
    sections: dict[str, Any] | None = None,
    required_badges: list[str] | None = None,
    joining_note: str | None = None,
    status: str = "pool_draft",
    is_primary: bool = False,
) -> CircleCharter:
    if author_member.ecosystem_id != ecosystem_id:
        raise CharterPoolError(403, "Author does not belong to target ecosystem")

    if domain_id is not None:
        dom = await session.get(Domain, domain_id)
        if dom is None or dom.ecosystem_id != ecosystem_id:
            raise CharterPoolError(404, "Domain not found in ecosystem")

    clean_sections = copy.deepcopy(sections) if isinstance(sections, dict) else {}
    charter = CircleCharter(
        id=uuid.uuid4(),
        ecosystem_id=ecosystem_id,
        domain_id=domain_id,
        author_member_id=author_member.id,
        title=title.strip(),
        status=status,
        is_primary=is_primary,
        version=1,
        sections=clean_sections,
        required_badges=list(required_badges) if required_badges is not None else None,
        joining_note=joining_note,
        completeness=compute_charter_completeness(clean_sections),
    )
    session.add(charter)
    await session.flush()
    await ensure_charter_member(session, charter.id, author_member.id, role="author")
    return charter


async def update_charter(
    session: AsyncSession,
    *,
    charter: CircleCharter,
    actor_member: Member,
    is_steward: bool,
    title: str | None = None,
    sections: dict[str, Any] | None = None,
    required_badges: list[str] | None = None,
    joining_note: str | None = None,
    next_steps_summary: str | None = None,
    _badges_provided: bool = False,
    _joining_note_provided: bool = False,
) -> CircleCharter:
    """Update a charter, enforcing the Official Charter Lock and its next_steps exception."""
    if actor_member.ecosystem_id != charter.ecosystem_id:
        raise CharterPoolError(403, "Actor does not belong to charter ecosystem")

    is_locked = charter.locked_at is not None

    if is_locked:
        # Check if this is strictly the operational `next_steps` exception.
        structural_fields_touched = (
            title is not None
            or _badges_provided
            or _joining_note_provided
        )
        if structural_fields_touched or not isinstance(sections, dict) or not sections:
            raise CharterLockedError()

        non_next_steps_keys = [k for k in sections.keys() if k != "next_steps"]
        if non_next_steps_keys:
            raise CharterLockedError()

        membership = await get_charter_member(session, charter.id, actor_member.id)
        if membership is None:
            raise CharterPoolError(
                403,
                "Only members of this official charter may update next_steps",
            )

        updated_sections = copy.deepcopy(charter.sections or {})
        updated_sections["next_steps"] = copy.deepcopy(sections["next_steps"])
        log = list(updated_sections.get("_next_steps_log") or [])
        log.append(
            {
                "at": _utc_iso(),
                "by_member_id": str(actor_member.id),
                "by_name": actor_member.display_name,
                "summary": (next_steps_summary or _section_text(sections["next_steps"]))[:300],
            }
        )
        updated_sections["_next_steps_log"] = log
        charter.sections = updated_sections
        charter.completeness = compute_charter_completeness(updated_sections)
        await session.flush()
        return charter

    # Unlocked Pool draft or primary charter: author or ecosystem steward may edit.
    if charter.author_member_id != actor_member.id and not is_steward:
        raise CharterPoolError(403, "Only the charter author or an ecosystem steward may edit this charter")

    if title is not None:
        cleaned = title.strip()
        if not cleaned:
            raise CharterPoolError(400, "Title cannot be empty")
        charter.title = cleaned

    if isinstance(sections, dict):
        merged = copy.deepcopy(charter.sections or {})
        for k, v in sections.items():
            if not k.startswith("_"):
                merged[k] = copy.deepcopy(v)
        charter.sections = merged
        charter.completeness = compute_charter_completeness(merged)

    if _badges_provided:
        charter.required_badges = list(required_badges) if required_badges is not None else None
    if _joining_note_provided:
        charter.joining_note = joining_note

    charter.version = int(charter.version or 1) + 1
    await session.flush()
    return charter


async def lock_charter(
    session: AsyncSession,
    *,
    charter: CircleCharter,
    steward_member: Member,
) -> CircleCharter:
    """Steward locks a charter as Official, freezing structural edits."""
    if steward_member.ecosystem_id != charter.ecosystem_id:
        raise CharterPoolError(403, "Steward does not belong to charter ecosystem")
    if charter.locked_at is None:
        charter.locked_at = _utc_now_naive()
        charter.locked_by_member_id = steward_member.id
    charter.status = "official"
    await session.flush()
    return charter


async def promote_charter_to_primary(
    session: AsyncSession,
    *,
    charter: CircleCharter,
    steward_member: Member,
) -> CircleCharter:
    """Promote a Pool charter to become the Primary Charter for its (ecosystem, domain)."""
    if steward_member.ecosystem_id != charter.ecosystem_id:
        raise CharterPoolError(403, "Steward does not belong to charter ecosystem")

    # Demote any existing primary charter in the same (ecosystem_id, domain_id).
    stmt = select(CircleCharter).where(
        CircleCharter.ecosystem_id == charter.ecosystem_id,
        CircleCharter.is_primary.is_(True),
        CircleCharter.id != charter.id,
    )
    if charter.domain_id is None:
        stmt = stmt.where(CircleCharter.domain_id.is_(None))
    else:
        stmt = stmt.where(CircleCharter.domain_id == charter.domain_id)

    existing_primaries = (await session.scalars(stmt)).all()
    for prev in existing_primaries:
        prev.is_primary = False
        if prev.status == "primary":
            prev.status = "pool_draft"

    charter.is_primary = True
    if charter.status == "pool_draft":
        charter.status = "primary"
    await session.flush()
    return charter


async def toggle_solution_mark(
    session: AsyncSession,
    *,
    charter: CircleCharter,
    actor_member: Member,
    solution_key: str,
) -> dict[str, Any]:
    """Toggle a charter member's mark on a solution (permitted even on locked official charters)."""
    if actor_member.ecosystem_id != charter.ecosystem_id:
        raise CharterPoolError(403, "Actor does not belong to charter ecosystem")

    cleaned_key = (solution_key or "").strip()
    if not cleaned_key:
        raise CharterPoolError(400, "solution_key is required")

    membership = await get_charter_member(session, charter.id, actor_member.id)
    if membership is None:
        raise CharterPoolError(403, "Only members of this charter may mark solutions")

    existing = await session.scalar(
        select(CircleCharterSolutionMark).where(
            CircleCharterSolutionMark.charter_id == charter.id,
            CircleCharterSolutionMark.member_id == actor_member.id,
            CircleCharterSolutionMark.solution_key == cleaned_key,
        )
    )
    if existing is not None:
        await session.delete(existing)
        marked = False
    else:
        session.add(
            CircleCharterSolutionMark(
                id=uuid.uuid4(),
                charter_id=charter.id,
                member_id=actor_member.id,
                solution_key=cleaned_key,
            )
        )
        marked = True
    await session.flush()

    all_marks = (
        await session.scalars(
            select(CircleCharterSolutionMark).where(
                CircleCharterSolutionMark.charter_id == charter.id
            )
        )
    ).all()
    return {
        "charter_id": str(charter.id),
        "solution_key": cleaned_key,
        "marked": marked,
        "total_marks": len(all_marks),
    }


# ---------------------------------------------------------------------------
# Pool Petitions & Steward 3-Way Merge
# ---------------------------------------------------------------------------

async def submit_petition(
    session: AsyncSession,
    *,
    target_charter: CircleCharter,
    petitioner_member: Member,
    source_charter_id: uuid.UUID | None = None,
    message: str | None = None,
) -> CircleCharterPetition:
    if petitioner_member.ecosystem_id != target_charter.ecosystem_id:
        raise CharterPoolError(403, "Petitioner does not belong to charter ecosystem")

    if source_charter_id is not None:
        src = await session.get(CircleCharter, source_charter_id)
        if src is None or src.ecosystem_id != target_charter.ecosystem_id:
            raise CharterPoolError(404, "Source charter not found in ecosystem")

    petition = CircleCharterPetition(
        id=uuid.uuid4(),
        ecosystem_id=target_charter.ecosystem_id,
        target_charter_id=target_charter.id,
        petitioner_member_id=petitioner_member.id,
        source_charter_id=source_charter_id,
        message=message,
        status="pending",
    )
    session.add(petition)
    await session.flush()
    return petition


async def review_petition(
    session: AsyncSession,
    *,
    petition: CircleCharterPetition,
    target_charter: CircleCharter,
    reviewer_member: Member,
    is_steward: bool,
    decision: str,
) -> CircleCharterPetition:
    """Accept or decline a Pool join petition.

    Closed side-door invariant: accepting a Pool petition ONLY creates a
    CircleCharterMember row. It NEVER modifies Member.current_status, Member.role,
    or bypasses ecosystem join gates.
    """
    if reviewer_member.ecosystem_id != petition.ecosystem_id:
        raise CharterPoolError(403, "Reviewer does not belong to petition ecosystem")
    if decision not in ("accept", "decline"):
        raise CharterPoolError(400, "decision must be 'accept' or 'decline'")
    if petition.status != "pending":
        raise CharterPoolError(409, f"Petition is already '{petition.status}'")

    reviewer_membership = await get_charter_member(session, target_charter.id, reviewer_member.id)
    can_review = (
        is_steward
        or target_charter.author_member_id == reviewer_member.id
        or (reviewer_membership is not None and reviewer_membership.role in ("author", "steward"))
    )
    if not can_review:
        raise CharterPoolError(403, "Only charter authors, charter stewards, or ecosystem stewards may review petitions")

    petition.status = "accepted" if decision == "accept" else "declined"
    petition.reviewed_by_member_id = reviewer_member.id
    petition.reviewed_at = _utc_now_naive()

    if decision == "accept":
        await ensure_charter_member(
            session,
            target_charter.id,
            petition.petitioner_member_id,
            role="member",
        )

    await session.flush()
    return petition


async def merge_petition_sections(
    session: AsyncSession,
    *,
    petition: CircleCharterPetition,
    steward_member: Member,
    section_picks: dict[str, str],
    custom_overrides: dict[str, Any] | None = None,
) -> tuple[CircleCharter, CircleCharterPetition]:
    """Steward 3-way section merge between target charter, petitioner's source draft, and custom overrides."""
    if steward_member.ecosystem_id != petition.ecosystem_id:
        raise CharterPoolError(403, "Steward does not belong to petition ecosystem")

    target = await session.get(CircleCharter, petition.target_charter_id)
    if target is None:
        raise CharterPoolError(404, "Target charter not found")
    if target.locked_at is not None:
        raise CharterLockedError()

    source: CircleCharter | None = None
    if petition.source_charter_id is not None:
        source = await session.get(CircleCharter, petition.source_charter_id)

    merged_sections = copy.deepcopy(target.sections or {})
    source_sections = copy.deepcopy(source.sections or {}) if source is not None else {}
    overrides = custom_overrides if isinstance(custom_overrides, dict) else {}

    applied_picks: dict[str, str] = {}
    for sec_key, pick in (section_picks or {}).items():
        if sec_key.startswith("_"):
            continue
        if pick == "target":
            applied_picks[sec_key] = "target"
        elif pick == "source":
            if source is None:
                raise CharterPoolError(400, f"Cannot pick 'source' for '{sec_key}' without a source_charter_id")
            if sec_key in source_sections:
                merged_sections[sec_key] = copy.deepcopy(source_sections[sec_key])
            applied_picks[sec_key] = "source"
        elif pick == "custom":
            if sec_key not in overrides:
                raise CharterPoolError(400, f"Missing custom override for section '{sec_key}'")
            merged_sections[sec_key] = copy.deepcopy(overrides[sec_key])
            applied_picks[sec_key] = "custom"
        else:
            raise CharterPoolError(400, f"Invalid merge pick '{pick}' for section '{sec_key}'")

    merge_log = list(merged_sections.get("_merge_log") or [])
    merge_log.append(
        {
            "at": _utc_iso(),
            "petition_id": str(petition.id),
            "source_charter_id": str(petition.source_charter_id) if petition.source_charter_id else None,
            "by_member_id": str(steward_member.id),
            "by_name": steward_member.display_name,
            "picks": applied_picks,
        }
    )
    merged_sections["_merge_log"] = merge_log

    target.sections = merged_sections
    target.completeness = compute_charter_completeness(merged_sections)
    target.version = int(target.version or 1) + 1

    petition.status = "merged"
    petition.reviewed_by_member_id = steward_member.id
    petition.reviewed_at = _utc_now_naive()

    # Closed side-door invariant: add petitioner as CircleCharterMember only.
    await ensure_charter_member(
        session,
        target.id,
        petition.petitioner_member_id,
        role="member",
    )

    await session.flush()
    return target, petition


# ---------------------------------------------------------------------------
# Serialization & Self-Contained Offline Export (JSON / Sanitized HTML)
# ---------------------------------------------------------------------------

def serialize_charter(
    charter: CircleCharter,
    *,
    match_detail: dict[str, Any] | None = None,
    members: list[dict[str, Any]] | None = None,
    solution_marks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(charter.id),
        "ecosystem_id": str(charter.ecosystem_id),
        "domain_id": str(charter.domain_id) if charter.domain_id else None,
        "author_member_id": str(charter.author_member_id),
        "title": charter.title,
        "status": charter.status,
        "is_primary": bool(charter.is_primary),
        "version": int(charter.version or 1),
        "sections": charter.sections or {},
        "required_badges": charter.required_badges or [],
        "joining_note": charter.joining_note,
        "completeness": int(charter.completeness or 0),
        "locked_at": charter.locked_at.isoformat() if charter.locked_at else None,
        "locked_by_member_id": str(charter.locked_by_member_id) if charter.locked_by_member_id else None,
        "created_at": charter.created_at.isoformat() if charter.created_at else None,
        "updated_at": charter.updated_at.isoformat() if charter.updated_at else None,
    }
    if match_detail is not None:
        data["match_pct"] = match_detail["match_pct"]
        data["match_detail"] = match_detail
    if members is not None:
        data["members"] = members
    if solution_marks is not None:
        data["solution_marks"] = solution_marks
    return data


def serialize_petition(petition: CircleCharterPetition) -> dict[str, Any]:
    return {
        "id": str(petition.id),
        "ecosystem_id": str(petition.ecosystem_id),
        "target_charter_id": str(petition.target_charter_id),
        "petitioner_member_id": str(petition.petitioner_member_id),
        "source_charter_id": str(petition.source_charter_id) if petition.source_charter_id else None,
        "message": petition.message,
        "status": petition.status,
        "reviewed_by_member_id": str(petition.reviewed_by_member_id) if petition.reviewed_by_member_id else None,
        "reviewed_at": petition.reviewed_at.isoformat() if petition.reviewed_at else None,
        "created_at": petition.created_at.isoformat() if petition.created_at else None,
    }


def export_charter_json(
    charter: CircleCharter,
    *,
    domain_name: str | None = None,
    members: list[dict[str, Any]] | None = None,
    solution_marks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a clean, self-contained JSON export payload for offline archival."""
    sections = charter.sections or {}
    chapters_out = []
    for chapter_title, keys in SECTION_CHAPTERS:
        secs = []
        for key in keys:
            val = sections.get(key)
            secs.append(
                {
                    "key": key,
                    "label": SECTION_LABELS.get(key, key),
                    "choice_key": _choice_key(val),
                    "text": _section_text(val),
                    "raw": val,
                }
            )
        chapters_out.append({"title": chapter_title, "sections": secs})

    return {
        "format": "neos.circle_charter.v1",
        "exported_at": _utc_iso(),
        "charter": serialize_charter(charter, members=members, solution_marks=solution_marks),
        "domain_name": domain_name,
        "chapters": chapters_out,
        "next_steps_log": list(sections.get("_next_steps_log") or []),
        "merge_log": list(sections.get("_merge_log") or []),
    }


def export_charter_html(
    charter: CircleCharter,
    *,
    domain_name: str | None = None,
    members: list[dict[str, Any]] | None = None,
    solution_marks: list[dict[str, Any]] | None = None,
) -> str:
    """Return a clean, sanitized, standalone offline HTML5 document for the charter."""
    esc = html.escape
    sections = charter.sections or {}

    title_safe = esc(charter.title or "Circle Charter")
    domain_safe = esc(domain_name) if domain_name else "Ecosystem-wide"
    status_safe = esc(charter.status or "pool_draft")
    locked_badge = (
        f'<span class="badge locked">Official &middot; Locked {esc(charter.locked_at.isoformat())}</span>'
        if charter.locked_at
        else '<span class="badge draft">Editable</span>'
    )

    badges_html = ""
    if charter.required_badges:
        items = "".join(f"<li>{esc(str(b))}</li>" for b in charter.required_badges)
        badges_html = f'<section class="meta-block"><h3>Required Badges</h3><ul>{items}</ul></section>'

    joining_html = ""
    if charter.joining_note:
        joining_html = f'<section class="meta-block"><h3>Joining Note</h3><p>{esc(charter.joining_note)}</p></section>'

    chapters_html_parts: list[str] = []
    for chapter_title, keys in SECTION_CHAPTERS:
        sec_blocks: list[str] = []
        for key in keys:
            val = sections.get(key)
            label = esc(SECTION_LABELS.get(key, key))
            ck = _choice_key(val)
            body_text = _section_text(val) or "(Not yet filled)"
            choice_pill = f' <span class="choice-pill">{esc(ck)}</span>' if ck else ""
            body_paragraphs = "".join(
                f"<p>{esc(line)}</p>" for line in body_text.splitlines() if line.strip()
            )
            sec_blocks.append(
                f'<article class="section-card"><h3>{label}{choice_pill}</h3>{body_paragraphs}</article>'
            )
        chapters_html_parts.append(
            f'<section class="chapter"><h2>{esc(chapter_title)}</h2>{"".join(sec_blocks)}</section>'
        )

    members_html = ""
    if members:
        m_items = "".join(
            f"<li>{esc(str(m.get('display_name') or m.get('member_id')))} ({esc(str(m.get('role', 'member')))})</li>"
            for m in members
        )
        members_html = f'<section class="meta-block"><h2>Charter Members</h2><ul>{m_items}</ul></section>'

    next_steps_log = sections.get("_next_steps_log") or []
    log_html = ""
    if next_steps_log:
        l_items = "".join(
            f"<li><strong>{esc(str(entry.get('by_name', '')))}</strong> "
            f"({esc(str(entry.get('at', '')))}): {esc(str(entry.get('summary', '')))}</li>"
            for entry in next_steps_log
        )
        log_html = f'<section class="meta-block"><h2>Next Steps Audit Log</h2><ul>{l_items}</ul></section>'

    marks_html = ""
    if solution_marks:
        s_items = "".join(
            f"<li>{esc(str(sm.get('solution_key', '')))} &mdash; {esc(str(sm.get('member_id', '')))}</li>"
            for sm in solution_marks
        )
        marks_html = f'<section class="meta-block"><h2>Solution Marks</h2><ul>{s_items}</ul></section>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title_safe}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; color: #1b2420; background: #fafaf7; margin: 0; padding: 2rem; line-height: 1.55; }}
  main {{ max-width: 820px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e6df; border-radius: 12px; padding: 2rem 2.5rem; }}
  header {{ border-bottom: 1px solid #e2e6df; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
  h1 {{ margin: 0 0 0.5rem 0; font-size: 1.75rem; }}
  .meta {{ color: #526158; font-size: 0.9rem; display: flex; flex-wrap: wrap; gap: 0.75rem; align-items: center; }}
  .badge {{ display: inline-block; padding: 0.2rem 0.6rem; border-radius: 999px; font-size: 0.8rem; font-weight: 600; }}
  .badge.locked {{ background: #e8f5e9; color: #1b5e20; }}
  .badge.draft {{ background: #fff8e1; color: #795548; }}
  .chapter {{ margin-top: 1.75rem; }}
  .chapter h2 {{ font-size: 1.25rem; border-bottom: 1px solid #ecefe9; padding-bottom: 0.35rem; }}
  .section-card {{ background: #f8faf7; border: 1px solid #e6ebe3; border-radius: 8px; padding: 1rem 1.25rem; margin: 0.85rem 0; }}
  .section-card h3 {{ margin: 0 0 0.5rem 0; font-size: 1.05rem; }}
  .choice-pill {{ font-size: 0.75rem; font-weight: 500; background: #e3ece5; color: #24402d; padding: 0.15rem 0.45rem; border-radius: 4px; margin-left: 0.4rem; }}
  .meta-block {{ margin-top: 1.5rem; padding-top: 1rem; border-top: 1px solid #ecefe9; }}
</style>
</head>
<body>
<main>
  <header>
    <h1>{title_safe}</h1>
    <div class="meta">
      <span>Domain: <strong>{domain_safe}</strong></span>
      <span>Status: <strong>{status_safe}</strong></span>
      <span>Version: <strong>v{int(charter.version or 1)}</strong></span>
      <span>Completeness: <strong>{int(charter.completeness or 0)}%</strong></span>
      {locked_badge}
    </div>
  </header>
  {badges_html}
  {joining_html}
  {"".join(chapters_html_parts)}
  {members_html}
  {marks_html}
  {log_html}
</main>
</body>
</html>
"""
