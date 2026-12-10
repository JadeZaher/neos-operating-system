"""API endpoints for Multi-Ecosystem 9-Section Circle Charters, The Pool, and Canon Packs.

Blueprint prefix: /api/v1/charters
"""
from __future__ import annotations

import uuid
from typing import Any

from sanic import Blueprint, json
from sanic.request import Request
from sanic.response import html as html_response
from sqlalchemy import select

from neos_agent.api.errors import ApiError, get_scoped_or_404
from neos_agent.api.guards import authenticated, caller_in, reachable_ecosystem_ids
from neos_agent.api.helpers import get_authorized_ecosystem_ids, get_ecosystem_ids, str_field
from neos_agent.api.policy import is_steward_in
from neos_agent.auth.ecosystem_scope import restrict_to_ecosystems
from neos_agent.db.models import (
    CircleCharter,
    CircleCharterMember,
    CircleCharterPetition,
    CircleCharterSolutionMark,
    Domain,
    Member,
)
from neos_agent.services.canon_packs import (
    CanonPackNotFoundError,
    import_canon_pack,
    list_canon_packs,
)
from neos_agent.services.charter_pool import (
    CharterPoolError,
    compute_charter_match_detail,
    create_charter,
    export_charter_html,
    export_charter_json,
    lock_charter,
    merge_petition_sections,
    promote_charter_to_primary,
    review_petition,
    serialize_charter,
    serialize_petition,
    submit_petition,
    toggle_solution_mark,
    update_charter,
)

charter_pool_api_bp = Blueprint("charter_pool_api", url_prefix="/api/v1/charters")


def _parse_uuid(value: Any, field_name: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise ApiError(400, f"Invalid UUID for {field_name}")


def _body(request: Request) -> dict[str, Any]:
    raw = request.json
    return raw if isinstance(raw, dict) else {}


async def _load_charter_extras(session, charter: CircleCharter) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    member_rows = (
        await session.execute(
            select(CircleCharterMember, Member.display_name, Member.current_status)
            .join(Member, Member.id == CircleCharterMember.member_id)
            .where(CircleCharterMember.charter_id == charter.id)
        )
    ).all()
    members = [
        {
            "member_id": str(cm.member_id),
            "display_name": display_name,
            "role": cm.role,
            "member_status": current_status,
        }
        for cm, display_name, current_status in member_rows
    ]

    mark_rows = (
        await session.scalars(
            select(CircleCharterSolutionMark).where(
                CircleCharterSolutionMark.charter_id == charter.id
            )
        )
    ).all()
    marks = [
        {
            "id": str(m.id),
            "member_id": str(m.member_id),
            "solution_key": m.solution_key,
        }
        for m in mark_rows
    ]
    return members, marks


async def _find_primary_for_charter(session, charter: CircleCharter) -> CircleCharter | None:
    if charter.is_primary:
        return None
    stmt = select(CircleCharter).where(
        CircleCharter.ecosystem_id == charter.ecosystem_id,
        CircleCharter.is_primary.is_(True),
    )
    if charter.domain_id is None:
        stmt = stmt.where(CircleCharter.domain_id.is_(None))
    else:
        stmt = stmt.where(CircleCharter.domain_id == charter.domain_id)
    return await session.scalar(stmt.limit(1))


# ---------------------------------------------------------------------------
# Canon Pack Catalog & Steward Import
# ---------------------------------------------------------------------------

@charter_pool_api_bp.get("/canon-packs")
@authenticated
async def api_list_canon_packs(request: Request):
    """List available importable governance canon packs."""
    return json({"canon_packs": list_canon_packs()})


@charter_pool_api_bp.post("/canon-packs/<pack_slug:str>/import")
@authenticated
async def api_import_canon_pack(request: Request, pack_slug: str):
    """Steward-only endpoint to import a canon pack into a single ecosystem."""
    body = _body(request)
    eco_id_raw = body.get("ecosystem_id")
    if eco_id_raw:
        eco_id = _parse_uuid(eco_id_raw, "ecosystem_id")
    else:
        eco_ids = get_ecosystem_ids(request) or get_authorized_ecosystem_ids(request)
        if not eco_ids:
            raise ApiError(400, "ecosystem_id is required")
        eco_id = eco_ids[0]

    lock_agreements = bool(body.get("lock_agreements", True))

    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, eco_id)
        if not is_steward_in(caller, eco_id):
            raise ApiError(403, "Ecosystem steward role required to import a canon pack")

        try:
            result = await import_canon_pack(
                session,
                eco_id,
                caller,
                pack_slug=pack_slug,
                lock_agreements=lock_agreements,
            )
        except CanonPackNotFoundError as exc:
            raise ApiError(404, str(exc))
        except LookupError as exc:
            raise ApiError(404, str(exc))
        except PermissionError as exc:
            raise ApiError(403, str(exc))

        await session.commit()

    return json(result, status=201)


# ---------------------------------------------------------------------------
# Petition Review & Steward 3-Way Section Merge
# ---------------------------------------------------------------------------

@charter_pool_api_bp.post("/petitions/<petition_id:uuid>/review")
@authenticated
async def api_review_petition(request: Request, petition_id: uuid.UUID):
    """Accept or decline a Pool join petition (closed side-door invariant)."""
    body = _body(request)
    decision = str_field(body, "decision").lower()
    if decision not in ("accept", "decline"):
        raise ApiError(400, "decision must be 'accept' or 'decline'")

    async with request.app.ctx.db() as session:
        petition = await get_scoped_or_404(
            session,
            request,
            CircleCharterPetition,
            petition_id,
            label="Petition",
            include_shared=False,
        )
        target = await session.get(CircleCharter, petition.target_charter_id)
        if target is None:
            raise ApiError(404, "Target charter not found")

        caller = await caller_in(session, request, petition.ecosystem_id)
        if caller is None:
            raise ApiError(403, "Not a member of this ecosystem")

        try:
            updated = await review_petition(
                session,
                petition=petition,
                target_charter=target,
                reviewer_member=caller,
                is_steward=is_steward_in(caller, petition.ecosystem_id),
                decision=decision,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(updated)
        payload = {"petition": serialize_petition(updated)}

    return json(payload)


@charter_pool_api_bp.post("/petitions/<petition_id:uuid>/merge")
@authenticated
async def api_merge_petition(request: Request, petition_id: uuid.UUID):
    """Steward-only 3-way section merge from a Pool petition into its target charter."""
    body = _body(request)
    section_picks = body.get("section_picks")
    if not isinstance(section_picks, dict) or not section_picks:
        raise ApiError(400, "section_picks object is required")
    custom_overrides = body.get("custom_overrides")
    if custom_overrides is not None and not isinstance(custom_overrides, dict):
        raise ApiError(400, "custom_overrides must be an object")

    async with request.app.ctx.db() as session:
        petition = await get_scoped_or_404(
            session,
            request,
            CircleCharterPetition,
            petition_id,
            label="Petition",
            include_shared=False,
        )
        caller = await caller_in(session, request, petition.ecosystem_id)
        if not is_steward_in(caller, petition.ecosystem_id):
            raise ApiError(403, "Ecosystem steward role required to merge charter sections")

        try:
            target, updated_petition = await merge_petition_sections(
                session,
                petition=petition,
                steward_member=caller,
                section_picks=section_picks,
                custom_overrides=custom_overrides,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(target)
        await session.refresh(updated_petition)
        members, marks = await _load_charter_extras(session, target)
        payload = {
            "charter": serialize_charter(target, members=members, solution_marks=marks),
            "petition": serialize_petition(updated_petition),
        }

    return json(payload)


# ---------------------------------------------------------------------------
# Circle Charters & The Pool
# ---------------------------------------------------------------------------

@charter_pool_api_bp.get("/")
@authenticated
async def api_list_charters(request: Request):
    """List charters across the caller's scoped ecosystems (with Pool Match %)."""
    eco_ids = get_ecosystem_ids(request) or get_authorized_ecosystem_ids(request)
    domain_id_param = request.args.get("domain_id")
    status_param = request.args.get("status")
    is_primary_param = request.args.get("is_primary")

    async with request.app.ctx.db() as session:
        stmt = select(CircleCharter).order_by(
            CircleCharter.is_primary.desc(),
            CircleCharter.created_at.desc(),
        )
        stmt = restrict_to_ecosystems(stmt, CircleCharter, eco_ids, include_shared=False)

        if domain_id_param:
            stmt = stmt.where(CircleCharter.domain_id == _parse_uuid(domain_id_param, "domain_id"))
        if status_param:
            stmt = stmt.where(CircleCharter.status == status_param)
        if is_primary_param is not None:
            want_primary = is_primary_param.strip().lower() in ("1", "true", "yes")
            stmt = stmt.where(CircleCharter.is_primary.is_(want_primary))

        charters = (await session.scalars(stmt)).all()

        # Index primaries by (ecosystem_id, domain_id) for Pool draft Match % calculation.
        primary_stmt = restrict_to_ecosystems(
            select(CircleCharter).where(CircleCharter.is_primary.is_(True)),
            CircleCharter,
            eco_ids,
            include_shared=False,
        )
        primaries = (await session.scalars(primary_stmt)).all()
        primary_by_key = {(p.ecosystem_id, p.domain_id): p for p in primaries}

        items = []
        for ch in charters:
            match_detail = None
            if not ch.is_primary:
                prim = primary_by_key.get((ch.ecosystem_id, ch.domain_id))
                if prim is not None:
                    match_detail = compute_charter_match_detail(ch.sections, prim.sections)
            items.append(serialize_charter(ch, match_detail=match_detail))

    return json({"charters": items, "count": len(items)})


def _sections_field(body: dict, *, default: dict | None = None) -> dict | None:
    raw = body.get("sections")
    if raw is None:
        return default
    if not isinstance(raw, dict):
        raise ApiError(400, "'sections' must be an object")
    return raw


def _badges_field(body: dict, error_message: str) -> list[str] | None:
    raw = body.get("required_badges")
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(b, str) for b in raw):
        raise ApiError(400, error_message)
    return raw


@charter_pool_api_bp.post("/")
@authenticated
async def api_create_charter(request: Request):
    """Create a Pool draft Circle Charter in the target ecosystem."""
    body = _body(request)
    title = str_field(body, "title")
    if not title:
        raise ApiError(400, "title is required")

    eco_id_raw = body.get("ecosystem_id")
    if eco_id_raw:
        eco_id = _parse_uuid(eco_id_raw, "ecosystem_id")
    else:
        eco_ids = get_ecosystem_ids(request) or get_authorized_ecosystem_ids(request)
        if not eco_ids:
            raise ApiError(400, "ecosystem_id is required")
        eco_id = eco_ids[0]

    domain_id = _parse_uuid(body["domain_id"], "domain_id") if body.get("domain_id") else None
    sections = _sections_field(body, default={})
    required_badges = _badges_field(body, "required_badges must be a list of strings")
    joining_note = str_field(body, "joining_note") if body.get("joining_note") is not None else None

    async with request.app.ctx.db() as session:
        caller = await caller_in(session, request, eco_id)
        if caller is None:
            raise ApiError(403, "Not a member of this ecosystem")

        try:
            charter = await create_charter(
                session,
                ecosystem_id=eco_id,
                author_member=caller,
                title=title,
                domain_id=domain_id,
                sections=sections,
                required_badges=required_badges,
                joining_note=joining_note,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(charter)
        primary = await _find_primary_for_charter(session, charter)
        match_detail = (
            compute_charter_match_detail(charter.sections, primary.sections)
            if primary is not None
            else None
        )
        members, marks = await _load_charter_extras(session, charter)
        payload = {
            "charter": serialize_charter(
                charter,
                match_detail=match_detail,
                members=members,
                solution_marks=marks,
            )
        }

    return json(payload, status=201)


@charter_pool_api_bp.get("/<charter_id:uuid>")
@authenticated
async def api_get_charter(request: Request, charter_id: uuid.UUID):
    """Fetch a single Circle Charter with members, solution marks, and Match %."""
    async with request.app.ctx.db() as session:
        scope = await reachable_ecosystem_ids(session, request, include_pending=True)
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            ecosystem_ids=scope,
            include_shared=False,
        )
        primary = await _find_primary_for_charter(session, charter)
        match_detail = (
            compute_charter_match_detail(charter.sections, primary.sections)
            if primary is not None
            else None
        )
        members, marks = await _load_charter_extras(session, charter)
        payload = {
            "charter": serialize_charter(
                charter,
                match_detail=match_detail,
                members=members,
                solution_marks=marks,
            )
        }

    return json(payload)


@charter_pool_api_bp.patch("/<charter_id:uuid>")
@authenticated
async def api_update_charter(request: Request, charter_id: uuid.UUID):
    """Edit a Pool draft charter, or update `next_steps` on a locked official charter as a charter member."""
    body = _body(request)
    title = str_field(body, "title") if body.get("title") is not None else None
    sections = _sections_field(body)
    required_badges = _badges_field(body, "'required_badges' must be a list of strings")
    joining_note = str_field(body, "joining_note") if body.get("joining_note") is not None else None
    next_steps_summary = str_field(body, "next_steps_summary") or None

    async with request.app.ctx.db() as session:
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            include_shared=False,
        )
        caller = await caller_in(session, request, charter.ecosystem_id)
        if caller is None:
            raise ApiError(403, "Not a member of this ecosystem")

        try:
            updated = await update_charter(
                session,
                charter=charter,
                actor_member=caller,
                is_steward=is_steward_in(caller, charter.ecosystem_id),
                title=title,
                sections=sections,
                required_badges=required_badges,
                joining_note=joining_note,
                next_steps_summary=next_steps_summary,
                _badges_provided="required_badges" in body,
                _joining_note_provided="joining_note" in body,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(updated)
        primary = await _find_primary_for_charter(session, updated)
        match_detail = (
            compute_charter_match_detail(updated.sections, primary.sections)
            if primary is not None
            else None
        )
        members, marks = await _load_charter_extras(session, updated)
        payload = {
            "charter": serialize_charter(
                updated,
                match_detail=match_detail,
                members=members,
                solution_marks=marks,
            )
        }

    return json(payload)


@charter_pool_api_bp.post("/<charter_id:uuid>/lock")
@authenticated
async def api_lock_charter(request: Request, charter_id: uuid.UUID):
    """Steward locks a charter as Official, freezing all structural edits."""
    async with request.app.ctx.db() as session:
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            include_shared=False,
        )
        caller = await caller_in(session, request, charter.ecosystem_id)
        if not is_steward_in(caller, charter.ecosystem_id):
            raise ApiError(403, "Ecosystem steward role required to lock an official charter")

        try:
            locked = await lock_charter(session, charter=charter, steward_member=caller)
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(locked)
        members, marks = await _load_charter_extras(session, locked)
        payload = {"charter": serialize_charter(locked, members=members, solution_marks=marks)}

    return json(payload)


@charter_pool_api_bp.post("/<charter_id:uuid>/promote")
@authenticated
async def api_promote_charter(request: Request, charter_id: uuid.UUID):
    """Steward promotes a Pool charter to become the domain's Primary Charter."""
    async with request.app.ctx.db() as session:
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            include_shared=False,
        )
        caller = await caller_in(session, request, charter.ecosystem_id)
        if not is_steward_in(caller, charter.ecosystem_id):
            raise ApiError(403, "Ecosystem steward role required to promote a primary charter")

        try:
            promoted = await promote_charter_to_primary(
                session,
                charter=charter,
                steward_member=caller,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(promoted)
        members, marks = await _load_charter_extras(session, promoted)
        payload = {"charter": serialize_charter(promoted, members=members, solution_marks=marks)}

    return json(payload)


@charter_pool_api_bp.post("/<charter_id:uuid>/solutions/mark")
@authenticated
async def api_toggle_solution_mark(request: Request, charter_id: uuid.UUID):
    """Toggle a charter member's mark on a solution (allowed even on locked official charters)."""
    body = _body(request)
    solution_key = str_field(body, "solution_key")
    if not solution_key:
        raise ApiError(400, "solution_key is required")

    async with request.app.ctx.db() as session:
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            include_shared=False,
        )
        caller = await caller_in(session, request, charter.ecosystem_id)
        if caller is None:
            raise ApiError(403, "Not a member of this ecosystem")

        try:
            result = await toggle_solution_mark(
                session,
                charter=charter,
                actor_member=caller,
                solution_key=solution_key,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()

    return json(result)


@charter_pool_api_bp.get("/<charter_id:uuid>/petitions")
@authenticated
async def api_list_charter_petitions(request: Request, charter_id: uuid.UUID):
    """List join petitions submitted to a charter."""
    async with request.app.ctx.db() as session:
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            include_shared=False,
        )
        rows = (
            await session.scalars(
                select(CircleCharterPetition)
                .where(CircleCharterPetition.target_charter_id == charter.id)
                .order_by(CircleCharterPetition.created_at.desc())
            )
        ).all()

    return json({"petitions": [serialize_petition(p) for p in rows]})


@charter_pool_api_bp.post("/<charter_id:uuid>/petitions")
@authenticated
async def api_submit_petition(request: Request, charter_id: uuid.UUID):
    """Submit a peer join petition to a Pool or Primary Circle Charter."""
    body = _body(request)
    source_charter_id = (
        _parse_uuid(body["source_charter_id"], "source_charter_id")
        if body.get("source_charter_id")
        else None
    )
    message = str_field(body, "message") or None

    async with request.app.ctx.db() as session:
        scope = await reachable_ecosystem_ids(session, request, include_pending=True)
        # Also allow prospective members who already have a Member row in the charter's ecosystem
        # so the closed side-door invariant can be exercised end-to-end.
        target = await session.get(CircleCharter, charter_id)
        if target is None:
            raise ApiError(404, "Charter not found")
        caller = await caller_in(session, request, target.ecosystem_id)
        if caller is None or (target.ecosystem_id not in scope and caller.current_status not in ("prospective", "pending_consent")):
            raise ApiError(404, "Charter not found")

        try:
            petition = await submit_petition(
                session,
                target_charter=target,
                petitioner_member=caller,
                source_charter_id=source_charter_id,
                message=message,
            )
        except CharterPoolError as exc:
            raise ApiError(exc.status, exc.message)

        await session.commit()
        await session.refresh(petition)
        payload = {"petition": serialize_petition(petition)}

    return json(payload, status=201)


@charter_pool_api_bp.get("/<charter_id:uuid>/export")
@authenticated
async def api_export_charter(request: Request, charter_id: uuid.UUID):
    """Export a Circle Charter as self-contained offline JSON or sanitized standalone HTML."""
    fmt = (request.args.get("format") or "json").strip().lower()
    if fmt not in ("json", "html"):
        raise ApiError(400, "format must be 'json' or 'html'")

    async with request.app.ctx.db() as session:
        charter = await get_scoped_or_404(
            session,
            request,
            CircleCharter,
            charter_id,
            label="Charter",
            include_shared=False,
        )
        domain = await session.get(Domain, charter.domain_id) if charter.domain_id else None
        domain_name = (domain.name or domain.domain_id) if domain is not None else None
        members, marks = await _load_charter_extras(session, charter)

    if fmt == "html":
        doc = export_charter_html(
            charter,
            domain_name=domain_name,
            members=members,
            solution_marks=marks,
        )
        return html_response(
            doc,
            headers={
                "Content-Disposition": f'attachment; filename="charter-{charter.id}.html"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    payload = export_charter_json(
        charter,
        domain_name=domain_name,
        members=members,
        solution_marks=marks,
    )
    return json(payload)
