"""Ecosystem Projects, dynamic Kanban boards, Azure DevOps work-item graph, and effort tracking API.

Blueprint: projects_api_bp, url_prefix="/api/v1/projects"
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from sanic import Blueprint, json
from sanic.request import Request
from sqlalchemy import func, select, update

from neos_agent.api.errors import ApiError
from neos_agent.api.guards import caller_in
from neos_agent.api.helpers import parse_json_object, require_auth_user, str_field
from neos_agent.api import policy
from neos_agent.db.models import (
    Domain,
    Ecosystem,
    Member,
    Project,
    ProjectGovernanceLink,
    ProjectIteration,
    WorkItem,
    WorkItemLink,
    WorkItemTimeEntry,
)
from neos_agent.db.models._base import naive_utc_now
from neos_agent.db.models.projects import default_status_columns
from neos_agent.services.engagement_events import source_event
from neos_agent.services.projects import (
    VALID_GOV_KINDS,
    VALID_ITEM_TYPES,
    VALID_LINK_TYPES,
    VALID_PRIORITIES,
    VALID_RELATION_TYPES,
    VALID_SWIMLANE_MODES,
    ai_decompose_objective,
    assert_no_blocks_cycle,
    assert_no_parent_cycle,
    can_manage_project,
    column_map_for,
    compute_project_rollups,
    fmt_utc,
    hydrate_governance_links,
    normalize_project_key,
    parse_iso_utc,
    validate_custom_field_defs,
    validate_governance_target,
    validate_item_custom_fields,
    validate_status_columns,
)

logger = logging.getLogger(__name__)

projects_api_bp = Blueprint("projects_api", url_prefix="/api/v1/projects")


def _err(exc: ApiError):
    return json({"error": exc.message}, status=exc.status)


def _serialize_project(p: Project, *, rollup: dict | None = None, can_manage: bool = False) -> dict:
    return {
        "id": str(p.id),
        "ecosystem_id": str(p.ecosystem_id),
        "shared_ecosystem_ids": p.shared_ecosystem_ids or [],
        "domain_id": str(p.domain_id) if p.domain_id else None,
        "project_key": p.project_key,
        "name": p.name,
        "description": p.description,
        "status": p.status,
        "visibility": p.visibility,
        "lead_member_id": str(p.lead_member_id) if p.lead_member_id else None,
        "created_by_member_id": str(p.created_by_member_id) if p.created_by_member_id else None,
        "swimlane_mode": p.swimlane_mode,
        "status_columns": p.status_columns or default_status_columns(),
        "custom_field_defs": p.custom_field_defs or [],
        "start_at": fmt_utc(p.start_at),
        "target_end_at": fmt_utc(p.target_end_at),
        "can_manage": can_manage,
        "caller_permissions": {
            "can_configure_project": can_manage,
            "can_edit_items": True,
        },
        "rollup": rollup,
        "created_at": fmt_utc(p.created_at),
        "updated_at": fmt_utc(p.updated_at),
    }


def _serialize_iteration(it: ProjectIteration) -> dict:
    return {
        "id": str(it.id),
        "project_id": str(it.project_id),
        "ecosystem_id": str(it.ecosystem_id),
        "name": it.name,
        "goal": it.goal,
        "status": it.status,
        "start_at": fmt_utc(it.start_at),
        "end_at": fmt_utc(it.end_at),
        "capacity_hours": it.capacity_hours,
        "sort_order": it.sort_order,
    }


def _serialize_item(
    item: WorkItem,
    *,
    rollup: dict | None = None,
    gov_link_count: int = 0,
    assignee_name: str | None = None,
    domain_name: str | None = None,
) -> dict:
    return {
        "id": str(item.id),
        "project_id": str(item.project_id),
        "ecosystem_id": str(item.ecosystem_id),
        "business_id": item.business_id,
        "item_type": item.item_type,
        "parent_id": str(item.parent_id) if item.parent_id else None,
        "domain_id": str(item.domain_id) if item.domain_id else None,
        "domain_name": domain_name,
        "iteration_id": str(item.iteration_id) if item.iteration_id else None,
        "title": item.title,
        "description": item.description,
        "acceptance_criteria": item.acceptance_criteria or [],
        "status_key": item.status_key,
        "status_category": item.status_category,
        "priority": item.priority,
        "sort_order": item.sort_order,
        "assignee_member_id": str(item.assignee_member_id) if item.assignee_member_id else None,
        "assignee_name": assignee_name,
        "reporter_member_id": str(item.reporter_member_id) if item.reporter_member_id else None,
        "tags": item.tags or [],
        "custom_fields": item.custom_fields or {},
        "start_at": fmt_utc(item.start_at),
        "due_at": fmt_utc(item.due_at),
        "completed_at": fmt_utc(item.completed_at),
        "story_points": item.story_points,
        "estimated_hours": item.estimated_hours,
        "logged_hours": item.logged_hours,
        "remaining_hours": item.remaining_hours,
        "is_blocked": rollup["is_blocked"] if rollup else (item.status_category == "blocked"),
        "blocker_ids": rollup["blocker_ids"] if rollup else [],
        "rollup": rollup,
        "governance_link_count": gov_link_count,
        "created_at": fmt_utc(item.created_at),
        "updated_at": fmt_utc(item.updated_at),
    }


def _serialize_item_link(lk: WorkItemLink) -> dict:
    return {
        "id": str(lk.id),
        "source_item_id": str(lk.source_item_id),
        "target_item_id": str(lk.target_item_id),
        "link_type": lk.link_type,
        "note": lk.note,
        "created_at": fmt_utc(lk.created_at),
    }


def _serialize_time_entry(te: WorkItemTimeEntry, member_name: str | None = None) -> dict:
    return {
        "id": str(te.id),
        "work_item_id": str(te.work_item_id),
        "member_id": str(te.member_id) if te.member_id else None,
        "member_name": member_name,
        "hours": te.hours,
        "remaining_hours_after": te.remaining_hours_after,
        "note": te.note,
        "logged_at": fmt_utc(te.logged_at),
    }


async def _user_ecosystem_ids(session, user_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        (
            await session.scalars(
                select(Member.ecosystem_id).where(Member.user_id == user_id)
            )
        ).all()
    )


async def _require_active_member(session, request: Request, ecosystem_id: uuid.UUID) -> Member:
    member = await caller_in(session, request, ecosystem_id)
    if member is None or not policy.is_active_member_in(member, ecosystem_id):
        raise ApiError(403, "Active ecosystem membership required")
    return member


async def _require_read_member(session, request: Request, ecosystem_id: uuid.UUID) -> Member:
    member = await caller_in(session, request, ecosystem_id)
    if member is None:
        raise ApiError(403, "Ecosystem membership required")
    return member


async def _next_business_id(session, project: Project) -> str:
    seq = int(project.next_item_seq or 1)
    project.next_item_seq = seq + 1
    await session.flush()
    return f"{project.project_key}-{seq}"


@projects_api_bp.get("/")
async def list_projects(request: Request):
    """GET /api/v1/projects -- List projects across caller's ecosystems with rollup totals."""
    user, err = require_auth_user(request)
    if err:
        return err

    eco_param = request.args.get("ecosystem_id")
    status_param = request.args.get("status")
    domain_param = request.args.get("domain_id")
    search = (request.args.get("search") or "").strip().lower()

    async with request.app.ctx.db() as session:
        eco_ids = await _user_ecosystem_ids(session, user.id)
        if eco_param:
            try:
                target_eco = uuid.UUID(eco_param)
            except ValueError:
                return json({"error": "Invalid ecosystem_id"}, status=400)
            if target_eco not in eco_ids:
                return json({"error": "Ecosystem membership required"}, status=403)
            eco_ids = [target_eco]

        if not eco_ids:
            return json({"items": []})

        stmt = select(Project).where(Project.ecosystem_id.in_(eco_ids)).order_by(Project.updated_at.desc())
        if status_param:
            stmt = stmt.where(Project.status == status_param)
        if domain_param:
            stmt = stmt.where(Project.domain_id == uuid.UUID(domain_param))
        projects = list((await session.scalars(stmt)).all())

        if search:
            projects = [
                p for p in projects
                if search in p.name.lower() or search in p.project_key.lower() or search in (p.description or "").lower()
            ]

        proj_ids = [p.id for p in projects]
        all_items = list(
            (
                await session.scalars(
                    select(WorkItem).where(WorkItem.project_id.in_(proj_ids), WorkItem.archived_at.is_(None))
                )
            ).all()
        ) if proj_ids else []
        all_links = list(
            (await session.scalars(select(WorkItemLink).where(WorkItemLink.ecosystem_id.in_(eco_ids)))).all()
        ) if proj_ids else []

        items_by_proj: dict[uuid.UUID, list[WorkItem]] = {}
        for it in all_items:
            items_by_proj.setdefault(it.project_id, []).append(it)

        result = []
        for p in projects:
            member = await caller_in(session, request, p.ecosystem_id)
            _, proj_rollup = compute_project_rollups(items_by_proj.get(p.id, []), all_links)
            manage = await can_manage_project(session, member, p)
            result.append(_serialize_project(p, rollup=proj_rollup, can_manage=manage))

        return json({"items": result})


@projects_api_bp.post("/")
async def create_project(request: Request):
    """POST /api/v1/projects -- Create an ecosystem project + dynamic Kanban board."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    raw_eco = str_field(body, "ecosystem_id")
    name = (str_field(body, "name") or "").strip()[:200]
    raw_key = str_field(body, "project_key") or (name[:4] if name else "")

    if not raw_eco or not name:
        return json({"error": "ecosystem_id and name are required"}, status=400)

    try:
        eco_id = uuid.UUID(raw_eco)
        project_key = normalize_project_key(raw_key)
        status_columns = (
            validate_status_columns(body["status_columns"])
            if body.get("status_columns") is not None
            else default_status_columns()
        )
        custom_field_defs = validate_custom_field_defs(body.get("custom_field_defs"))
        swimlane_mode = str(body.get("swimlane_mode") or "epic").strip().lower()
        if swimlane_mode not in VALID_SWIMLANE_MODES:
            raise ApiError(400, f"Invalid swimlane_mode: {swimlane_mode}")
        start_at = parse_iso_utc(body.get("start_at"))
        target_end_at = parse_iso_utc(body.get("target_end_at"))
    except (ValueError, ApiError) as exc:
        return _err(exc) if isinstance(exc, ApiError) else json({"error": str(exc)}, status=400)

    async with request.app.ctx.db() as session:
        try:
            member = await _require_active_member(session, request, eco_id)
            domain_id = uuid.UUID(body["domain_id"]) if body.get("domain_id") else None
            # Multi-tenant permission hierarchy: ecosystem stewards (mod+) or domain steward for domain-scoped project
            is_eco_steward = policy.can_administer_ecosystem(member, eco_id) or getattr(member, "role", None) in {"mod", "admin", "owner"}
            is_dom_steward = False
            if domain_id is not None:
                dom = await session.get(Domain, domain_id)
                if dom is not None and dom.ecosystem_id == eco_id and dom.steward_id == member.id:
                    is_dom_steward = True
            if not (is_eco_steward or is_dom_steward):
                raise ApiError(403, "Ecosystem steward (mod+) or domain steward role required to create a project")

            dup = await session.scalar(
                select(Project.id).where(Project.ecosystem_id == eco_id, Project.project_key == project_key)
            )
            if dup is not None:
                raise ApiError(409, f"Project key '{project_key}' already exists in this ecosystem")

            lead_id = uuid.UUID(body["lead_member_id"]) if body.get("lead_member_id") else member.id

            proj = Project(
                id=uuid.uuid4(),
                ecosystem_id=eco_id,
                domain_id=domain_id,
                project_key=project_key,
                next_item_seq=1,
                name=name,
                description=(str_field(body, "description") or "").strip() or None,
                status="active",
                visibility=str(body.get("visibility") or "ecosystem")[:20],
                lead_member_id=lead_id,
                created_by_member_id=member.id,
                swimlane_mode=swimlane_mode,
                status_columns=status_columns,
                custom_field_defs=custom_field_defs,
                start_at=start_at,
                target_end_at=target_end_at,
            )
            session.add(proj)
            await session.flush()

            for gl in body.get("governance_links") or []:
                if isinstance(gl, dict) and gl.get("target_kind") and gl.get("target_id"):
                    tk = str(gl["target_kind"])
                    tid = uuid.UUID(str(gl["target_id"]))
                    await validate_governance_target(session, ecosystem_id=eco_id, target_kind=tk, target_id=tid)
                    session.add(
                        ProjectGovernanceLink(
                            id=uuid.uuid4(),
                            ecosystem_id=eco_id,
                            project_id=proj.id,
                            work_item_id=None,
                            target_kind=tk,
                            target_id=tid,
                            relation_type=str(gl.get("relation_type") or "relates_to")[:32],
                            note=str(gl.get("note") or "")[:300] or None,
                            created_by_member_id=member.id,
                        )
                    )

            await source_event(
                session, proj, kind="project", family="collaboration", action="created", actor_user_id=user.id
            )
            await session.commit()
            return json({"project": _serialize_project(proj, can_manage=True)}, status=201)
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.get("/board")
async def ecosystem_board(request: Request):
    """GET /api/v1/projects/board -- Cross-project Ecosystem Kanban & My Desk."""
    user, err = require_auth_user(request)
    if err:
        return err

    scope = (request.args.get("scope") or "ecosystem").strip().lower()
    eco_param = request.args.get("ecosystem_id")
    domain_param = request.args.get("domain_id")
    priority_param = request.args.get("priority")
    blocked_only = (request.args.get("blocked_only") or "").lower() in {"1", "true", "yes"}

    async with request.app.ctx.db() as session:
        eco_ids = await _user_ecosystem_ids(session, user.id)
        if eco_param:
            target_eco = uuid.UUID(eco_param)
            if target_eco not in eco_ids:
                return json({"error": "Ecosystem membership required"}, status=403)
            eco_ids = [target_eco]

        if not eco_ids:
            return json({"items": [], "projects": {}})

        my_member_ids = list(
            (await session.scalars(select(Member.id).where(Member.user_id == user.id, Member.ecosystem_id.in_(eco_ids)))).all()
        )

        stmt = (
            select(WorkItem)
            .where(WorkItem.ecosystem_id.in_(eco_ids), WorkItem.archived_at.is_(None))
            .order_by(WorkItem.due_at.asc().nulls_last(), WorkItem.sort_order.asc())
        )
        if scope == "my_desk":
            stmt = stmt.where(WorkItem.assignee_member_id.in_(my_member_ids))
        if domain_param:
            stmt = stmt.where(WorkItem.domain_id == uuid.UUID(domain_param))
        if priority_param:
            stmt = stmt.where(WorkItem.priority == priority_param)

        items = list((await session.scalars(stmt)).all())
        links = list((await session.scalars(select(WorkItemLink).where(WorkItemLink.ecosystem_id.in_(eco_ids)))).all())
        rollups, _ = compute_project_rollups(items, links)

        if blocked_only:
            items = [it for it in items if rollups[it.id]["is_blocked"]]

        proj_rows = list((await session.scalars(select(Project).where(Project.ecosystem_id.in_(eco_ids)))).all())
        proj_lookup = {str(p.id): {"id": str(p.id), "name": p.name, "project_key": p.project_key} for p in proj_rows}

        member_ids = {it.assignee_member_id for it in items if it.assignee_member_id}
        member_names = {
            m.id: m.display_name
            for m in (await session.scalars(select(Member).where(Member.id.in_(member_ids)))).all()
        } if member_ids else {}

        domain_ids = {it.domain_id for it in items if it.domain_id}
        domain_names = {
            d.id: (d.name or d.domain_id)
            for d in (await session.scalars(select(Domain).where(Domain.id.in_(domain_ids)))).all()
        } if domain_ids else {}

        return json(
            {
                "scope": scope,
                "projects": proj_lookup,
                "items": [
                    _serialize_item(
                        it,
                        rollup=rollups.get(it.id),
                        assignee_name=member_names.get(it.assignee_member_id),
                        domain_name=domain_names.get(it.domain_id),
                    )
                    for it in items
                ],
            }
        )


@projects_api_bp.get("/by-governance/<target_kind>/<target_id:uuid>")
async def list_by_governance(request: Request, target_kind: str, target_id: uuid.UUID):
    """GET /api/v1/projects/by-governance/:target_kind/:target_id -- Reverse lookup for governance pages."""
    user, err = require_auth_user(request)
    if err:
        return err

    if target_kind not in VALID_GOV_KINDS:
        return json({"error": "Invalid target_kind"}, status=400)

    async with request.app.ctx.db() as session:
        eco_ids = await _user_ecosystem_ids(session, user.id)
        if not eco_ids:
            return json({"projects": [], "items": []})

        links = list(
            (
                await session.scalars(
                    select(ProjectGovernanceLink).where(
                        ProjectGovernanceLink.ecosystem_id.in_(eco_ids),
                        ProjectGovernanceLink.target_kind == target_kind,
                        ProjectGovernanceLink.target_id == target_id,
                    )
                )
            ).all()
        )
        proj_ids = {lk.project_id for lk in links}
        item_ids = {lk.work_item_id for lk in links if lk.work_item_id}

        projects = list((await session.scalars(select(Project).where(Project.id.in_(proj_ids)))).all()) if proj_ids else []
        items = list(
            (await session.scalars(select(WorkItem).where(WorkItem.id.in_(item_ids), WorkItem.archived_at.is_(None)))).all()
        ) if item_ids else []

        return json(
            {
                "projects": [_serialize_project(p) for p in projects],
                "items": [_serialize_item(it) for it in items],
            }
        )


@projects_api_bp.get("/<project_id:uuid>")
async def get_project_workspace(request: Request, project_id: uuid.UUID):
    """GET /api/v1/projects/:id -- Full project workspace: config, iterations, items, DAG links, governance links."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        proj = await session.get(Project, project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            member = await _require_read_member(session, request, proj.ecosystem_id)
        except ApiError as exc:
            return _err(exc)

        iterations = list(
            (
                await session.scalars(
                    select(ProjectIteration)
                    .where(ProjectIteration.project_id == proj.id)
                    .order_by(ProjectIteration.sort_order.asc(), ProjectIteration.created_at.asc())
                )
            ).all()
        )
        items = list(
            (
                await session.scalars(
                    select(WorkItem)
                    .where(WorkItem.project_id == proj.id, WorkItem.archived_at.is_(None))
                    .order_by(WorkItem.sort_order.asc(), WorkItem.created_at.asc())
                )
            ).all()
        )
        item_ids = [it.id for it in items]
        dag_links = list(
            (
                await session.scalars(
                    select(WorkItemLink).where(
                        WorkItemLink.source_item_id.in_(item_ids) | WorkItemLink.target_item_id.in_(item_ids)
                    )
                )
            ).all()
        ) if item_ids else []

        gov_links = list(
            (
                await session.scalars(
                    select(ProjectGovernanceLink).where(ProjectGovernanceLink.project_id == proj.id)
                )
            ).all()
        )
        gov_counts: dict[uuid.UUID, int] = {}
        for gl in gov_links:
            if gl.work_item_id:
                gov_counts[gl.work_item_id] = gov_counts.get(gl.work_item_id, 0) + 1

        rollups, proj_rollup = compute_project_rollups(items, dag_links)
        manage = await can_manage_project(session, member, proj)

        member_ids = {it.assignee_member_id for it in items if it.assignee_member_id}
        member_names = {
            m.id: m.display_name
            for m in (await session.scalars(select(Member).where(Member.id.in_(member_ids)))).all()
        } if member_ids else {}

        domain_ids = {it.domain_id for it in items if it.domain_id}
        domain_names = {
            d.id: (d.name or d.domain_id)
            for d in (await session.scalars(select(Domain).where(Domain.id.in_(domain_ids)))).all()
        } if domain_ids else {}

        hydrated_gov = await hydrate_governance_links(session, [g for g in gov_links if g.work_item_id is None])

        return json(
            {
                "project": _serialize_project(proj, rollup=proj_rollup, can_manage=manage),
                "iterations": [_serialize_iteration(i) for i in iterations],
                "items": [
                    _serialize_item(
                        it,
                        rollup=rollups.get(it.id),
                        gov_link_count=gov_counts.get(it.id, 0),
                        assignee_name=member_names.get(it.assignee_member_id),
                        domain_name=domain_names.get(it.domain_id),
                    )
                    for it in items
                ],
                "work_item_links": [_serialize_item_link(lk) for lk in dag_links],
                "governance_links": hydrated_gov,
            }
        )


@projects_api_bp.patch("/<project_id:uuid>")
async def update_project(request: Request, project_id: uuid.UUID):
    """PATCH /api/v1/projects/:id -- Update project metadata, dynamic status columns, or custom field defs."""
    user, err = require_auth_user(request)
    if err:
        return err

    body = parse_json_object(request)
    async with request.app.ctx.db() as session:
        proj = await session.get(Project, project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            member = await _require_active_member(session, request, proj.ecosystem_id)
            if not await can_manage_project(session, member, proj):
                raise ApiError(403, "Project lead, domain steward, or ecosystem steward role required")

            if "name" in body and str_field(body, "name"):
                proj.name = str_field(body, "name")[:200]
            if "description" in body:
                proj.description = (str_field(body, "description") or "").strip() or None
            if "status" in body and body["status"] in {"active", "paused", "completed", "archived"}:
                proj.status = body["status"]
            if "swimlane_mode" in body and body["swimlane_mode"] in VALID_SWIMLANE_MODES:
                proj.swimlane_mode = body["swimlane_mode"]
            if "domain_id" in body:
                proj.domain_id = uuid.UUID(body["domain_id"]) if body["domain_id"] else None
            if "start_at" in body:
                proj.start_at = parse_iso_utc(body["start_at"])
            if "target_end_at" in body:
                proj.target_end_at = parse_iso_utc(body["target_end_at"])
            if "custom_field_defs" in body:
                proj.custom_field_defs = validate_custom_field_defs(body["custom_field_defs"])

            if "status_columns" in body:
                new_cols = validate_status_columns(body["status_columns"])
                new_keys = {c["key"]: c for c in new_cols}
                migrate_map = body.get("migrate_column_map") or {}
                existing_keys = list(
                    (
                        await session.scalars(
                            select(WorkItem.status_key)
                            .where(WorkItem.project_id == proj.id, WorkItem.archived_at.is_(None))
                            .distinct()
                        )
                    ).all()
                )
                for old_key in existing_keys:
                    if old_key not in new_keys:
                        target_key = migrate_map.get(old_key)
                        if not target_key or target_key not in new_keys:
                            raise ApiError(
                                409,
                                f"Column '{old_key}' still has active work items; supply migrate_column_map['{old_key}']",
                            )
                        await session.execute(
                            update(WorkItem)
                            .where(WorkItem.project_id == proj.id, WorkItem.status_key == old_key)
                            .values(status_key=target_key, status_category=new_keys[target_key]["category"])
                        )
                for key, col in new_keys.items():
                    await session.execute(
                        update(WorkItem)
                        .where(WorkItem.project_id == proj.id, WorkItem.status_key == key)
                        .values(status_category=col["category"])
                    )
                proj.status_columns = new_cols

            await source_event(
                session, proj, kind="project", family="collaboration", action="updated", actor_user_id=user.id
            )
            await session.commit()
            return json({"project": _serialize_project(proj, can_manage=True)})
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.post("/<project_id:uuid>/iterations")
async def create_iteration(request: Request, project_id: uuid.UUID):
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)
    name = (str_field(body, "name") or "").strip()[:160]
    if not name:
        return json({"error": "name is required"}, status=400)

    async with request.app.ctx.db() as session:
        proj = await session.get(Project, project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            await _require_active_member(session, request, proj.ecosystem_id)
            it = ProjectIteration(
                id=uuid.uuid4(),
                project_id=proj.id,
                ecosystem_id=proj.ecosystem_id,
                name=name,
                goal=(str_field(body, "goal") or "").strip() or None,
                status=body.get("status") if body.get("status") in {"planned", "active", "completed"} else "planned",
                start_at=parse_iso_utc(body.get("start_at")),
                end_at=parse_iso_utc(body.get("end_at")),
                capacity_hours=float(body["capacity_hours"]) if body.get("capacity_hours") not in (None, "") else None,
                sort_order=int(body.get("sort_order") or 0),
            )
            session.add(it)
            await session.commit()
            return json({"iteration": _serialize_iteration(it)}, status=201)
        except ApiError as exc:
            return _err(exc)


@projects_api_bp.post("/<project_id:uuid>/items")
async def create_work_item(request: Request, project_id: uuid.UUID):
    """POST /api/v1/projects/:id/items -- Create an Epic, Feature, or Task."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)
    title = (str_field(body, "title") or "").strip()[:300]
    if not title:
        return json({"error": "title is required"}, status=400)

    async with request.app.ctx.db() as session:
        proj = await session.get(Project, project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            member = await _require_active_member(session, request, proj.ecosystem_id)
            item_type = str(body.get("item_type") or "task").strip().lower()
            if item_type not in VALID_ITEM_TYPES:
                raise ApiError(400, f"Invalid item_type: {item_type}")
            priority = str(body.get("priority") or "medium").strip().lower()
            if priority not in VALID_PRIORITIES:
                raise ApiError(400, f"Invalid priority: {priority}")

            cols = column_map_for(proj)
            default_col_key = next(iter(cols.keys()))
            status_key = str(body.get("status_key") or default_col_key).strip().lower()
            if status_key not in cols:
                raise ApiError(400, f"Unknown status_key '{status_key}' for this project")
            status_cat = cols[status_key]["category"]

            parent_id = uuid.UUID(body["parent_id"]) if body.get("parent_id") else None
            await assert_no_parent_cycle(session, None, parent_id, proj.id)

            custom_fields = validate_item_custom_fields(proj, item_type, body.get("custom_fields"))
            max_sort = await session.scalar(
                select(func.coalesce(func.max(WorkItem.sort_order), 0.0)).where(
                    WorkItem.project_id == proj.id, WorkItem.status_key == status_key
                )
            )
            biz_id = await _next_business_id(session, proj)
            est_hours = float(body["estimated_hours"]) if body.get("estimated_hours") not in (None, "") else None
            rem_hours = (
                float(body["remaining_hours"])
                if body.get("remaining_hours") not in (None, "")
                else est_hours
            )

            ac_raw = body.get("acceptance_criteria") or []
            acceptance_criteria = []
            for idx, entry in enumerate(ac_raw):
                if isinstance(entry, str) and entry.strip():
                    acceptance_criteria.append({"id": f"ac-{idx+1}", "text": entry.strip(), "done": False})
                elif isinstance(entry, dict) and str(entry.get("text") or "").strip():
                    acceptance_criteria.append(
                        {
                            "id": str(entry.get("id") or f"ac-{idx+1}"),
                            "text": str(entry["text"]).strip(),
                            "done": bool(entry.get("done", False)),
                        }
                    )

            item = WorkItem(
                id=uuid.uuid4(),
                project_id=proj.id,
                ecosystem_id=proj.ecosystem_id,
                business_id=biz_id,
                item_type=item_type,
                parent_id=parent_id,
                domain_id=uuid.UUID(body["domain_id"]) if body.get("domain_id") else proj.domain_id,
                iteration_id=uuid.UUID(body["iteration_id"]) if body.get("iteration_id") else None,
                title=title,
                description=(str_field(body, "description") or "").strip() or None,
                acceptance_criteria=acceptance_criteria,
                status_key=status_key,
                status_category=status_cat,
                priority=priority,
                sort_order=float(max_sort or 0.0) + 1000.0,
                assignee_member_id=uuid.UUID(body["assignee_member_id"]) if body.get("assignee_member_id") else None,
                reporter_member_id=member.id,
                tags=[str(t).strip()[:40] for t in (body.get("tags") or []) if str(t).strip()][:12],
                custom_fields=custom_fields,
                start_at=parse_iso_utc(body.get("start_at")),
                due_at=parse_iso_utc(body.get("due_at")),
                completed_at=naive_utc_now() if status_cat == "done" else None,
                story_points=float(body["story_points"]) if body.get("story_points") not in (None, "") else None,
                estimated_hours=est_hours,
                logged_hours=0.0,
                remaining_hours=0.0 if status_cat == "done" else rem_hours,
            )
            session.add(item)
            await session.flush()

            for gl in body.get("governance_links") or []:
                if isinstance(gl, dict) and gl.get("target_kind") and gl.get("target_id"):
                    tk = str(gl["target_kind"])
                    tid = uuid.UUID(str(gl["target_id"]))
                    await validate_governance_target(session, ecosystem_id=proj.ecosystem_id, target_kind=tk, target_id=tid)
                    session.add(
                        ProjectGovernanceLink(
                            id=uuid.uuid4(),
                            ecosystem_id=proj.ecosystem_id,
                            project_id=proj.id,
                            work_item_id=item.id,
                            target_kind=tk,
                            target_id=tid,
                            relation_type=str(gl.get("relation_type") or "implements")[:32],
                            note=str(gl.get("note") or "")[:300] or None,
                            created_by_member_id=member.id,
                        )
                    )

            await source_event(
                session, item, kind="work_item", family="collaboration", action="created", actor_user_id=user.id
            )
            await session.commit()
            return json({"item": _serialize_item(item)}, status=201)
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.get("/items/<item_id:uuid>")
async def get_work_item_detail(request: Request, item_id: uuid.UUID):
    """GET /api/v1/projects/items/:item_id -- Full Work-Item drawer payload with graph links & time entries."""
    user, err = require_auth_user(request)
    if err:
        return err

    async with request.app.ctx.db() as session:
        item = await session.get(WorkItem, item_id)
        if item is None:
            return json({"error": "Work item not found"}, status=404)
        proj = await session.get(Project, item.project_id)
        try:
            await _require_read_member(session, request, item.ecosystem_id)
        except ApiError as exc:
            return _err(exc)

        proj_items = list(
            (await session.scalars(select(WorkItem).where(WorkItem.project_id == item.project_id, WorkItem.archived_at.is_(None)))).all()
        )
        proj_item_ids = [i.id for i in proj_items]
        all_dag_links = list(
            (
                await session.scalars(
                    select(WorkItemLink).where(
                        WorkItemLink.source_item_id.in_(proj_item_ids) | WorkItemLink.target_item_id.in_(proj_item_ids)
                    )
                )
            ).all()
        ) if proj_item_ids else []
        rollups, _ = compute_project_rollups(proj_items, all_dag_links)

        children = [i for i in proj_items if i.parent_id == item.id]
        parent = await session.get(WorkItem, item.parent_id) if item.parent_id else None

        item_by_id = {i.id: i for i in proj_items}
        related_edges = []
        for lk in all_dag_links:
            if lk.source_item_id == item.id:
                other = item_by_id.get(lk.target_item_id)
                related_edges.append(
                    {
                        "id": str(lk.id),
                        "direction": "outgoing",
                        "relation": lk.link_type,
                        "other_item_id": str(lk.target_item_id),
                        "other_business_id": other.business_id if other else None,
                        "other_title": other.title if other else None,
                        "other_status_category": other.status_category if other else None,
                        "note": lk.note,
                    }
                )
            elif lk.target_item_id == item.id:
                other = item_by_id.get(lk.source_item_id)
                inv = "blocked_by" if lk.link_type == "blocks" else "duplicated_by" if lk.link_type == "duplicates" else "relates_to"
                related_edges.append(
                    {
                        "id": str(lk.id),
                        "direction": "incoming",
                        "relation": inv,
                        "other_item_id": str(lk.source_item_id),
                        "other_business_id": other.business_id if other else None,
                        "other_title": other.title if other else None,
                        "other_status_category": other.status_category if other else None,
                        "note": lk.note,
                    }
                )

        gov_links = list(
            (await session.scalars(select(ProjectGovernanceLink).where(ProjectGovernanceLink.work_item_id == item.id))).all()
        )
        hydrated_gov = await hydrate_governance_links(session, gov_links)

        time_entries = list(
            (
                await session.scalars(
                    select(WorkItemTimeEntry)
                    .where(WorkItemTimeEntry.work_item_id == item.id)
                    .order_by(WorkItemTimeEntry.logged_at.desc())
                )
            ).all()
        )
        te_mids = {te.member_id for te in time_entries if te.member_id}
        te_names = {
            m.id: m.display_name
            for m in (await session.scalars(select(Member).where(Member.id.in_(te_mids)))).all()
        } if te_mids else {}

        return json(
            {
                "item": _serialize_item(item, rollup=rollups.get(item.id), gov_link_count=len(hydrated_gov)),
                "project": _serialize_project(proj) if proj else None,
                "parent": _serialize_item(parent, rollup=rollups.get(parent.id)) if parent else None,
                "children": [_serialize_item(c, rollup=rollups.get(c.id)) for c in children],
                "links": related_edges,
                "governance_links": hydrated_gov,
                "time_entries": [_serialize_time_entry(te, te_names.get(te.member_id)) for te in time_entries],
            }
        )


@projects_api_bp.patch("/items/<item_id:uuid>")
async def update_work_item(request: Request, item_id: uuid.UUID):
    """PATCH /api/v1/projects/items/:item_id -- Update fields, status, deadlines, effort, checklist, custom fields."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)

    async with request.app.ctx.db() as session:
        item = await session.get(WorkItem, item_id)
        if item is None:
            return json({"error": "Work item not found"}, status=404)
        proj = await session.get(Project, item.project_id)
        try:
            await _require_active_member(session, request, item.ecosystem_id)

            if "title" in body and str_field(body, "title"):
                item.title = str_field(body, "title")[:300]
            if "description" in body:
                item.description = (str_field(body, "description") or "").strip() or None
            if "item_type" in body and body["item_type"] in VALID_ITEM_TYPES:
                item.item_type = body["item_type"]
            if "priority" in body and body["priority"] in VALID_PRIORITIES:
                item.priority = body["priority"]
            if "parent_id" in body:
                new_pid = uuid.UUID(body["parent_id"]) if body["parent_id"] else None
                await assert_no_parent_cycle(session, item.id, new_pid, item.project_id)
                item.parent_id = new_pid
            if "domain_id" in body:
                item.domain_id = uuid.UUID(body["domain_id"]) if body["domain_id"] else None
            if "iteration_id" in body:
                item.iteration_id = uuid.UUID(body["iteration_id"]) if body["iteration_id"] else None
            if "assignee_member_id" in body:
                item.assignee_member_id = uuid.UUID(body["assignee_member_id"]) if body["assignee_member_id"] else None
            if "tags" in body and isinstance(body["tags"], list):
                item.tags = [str(t).strip()[:40] for t in body["tags"] if str(t).strip()][:12]
            if "acceptance_criteria" in body and isinstance(body["acceptance_criteria"], list):
                item.acceptance_criteria = body["acceptance_criteria"]
            if "custom_fields" in body and proj is not None:
                item.custom_fields = validate_item_custom_fields(proj, item.item_type, body["custom_fields"])
            if "start_at" in body:
                item.start_at = parse_iso_utc(body["start_at"])
            if "due_at" in body:
                item.due_at = parse_iso_utc(body["due_at"])
            if "story_points" in body:
                item.story_points = float(body["story_points"]) if body["story_points"] not in (None, "") else None
            if "estimated_hours" in body:
                item.estimated_hours = float(body["estimated_hours"]) if body["estimated_hours"] not in (None, "") else None
            if "remaining_hours" in body:
                item.remaining_hours = float(body["remaining_hours"]) if body["remaining_hours"] not in (None, "") else None

            action_name = "updated"
            if "status_key" in body and proj is not None:
                cols = column_map_for(proj)
                new_key = str(body["status_key"]).strip().lower()
                if new_key not in cols:
                    raise ApiError(400, f"Unknown status_key '{new_key}'")
                new_cat = cols[new_key]["category"]
                item.status_key = new_key
                item.status_category = new_cat
                if new_cat == "done":
                    item.completed_at = item.completed_at or naive_utc_now()
                    if "remaining_hours" not in body:
                        item.remaining_hours = 0.0
                    action_name = "completed"
                else:
                    item.completed_at = None
                    action_name = "blocked" if new_cat == "blocked" else "moved"

            await source_event(
                session, item, kind="work_item", family="collaboration", action=action_name, actor_user_id=user.id
            )
            await session.commit()
            return json({"item": _serialize_item(item)})
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.post("/items/<item_id:uuid>/move")
async def move_work_item(request: Request, item_id: uuid.UUID):
    """POST /api/v1/projects/items/:item_id/move -- Fast Kanban drag-and-drop move with WIP check."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)

    async with request.app.ctx.db() as session:
        item = await session.get(WorkItem, item_id)
        if item is None:
            return json({"error": "Work item not found"}, status=404)
        proj = await session.get(Project, item.project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            await _require_active_member(session, request, item.ecosystem_id)
            cols = column_map_for(proj)
            new_key = str(body.get("status_key") or item.status_key).strip().lower()
            if new_key not in cols:
                raise ApiError(400, f"Unknown status_key '{new_key}'")

            new_cat = cols[new_key]["category"]
            item.status_key = new_key
            item.status_category = new_cat
            if body.get("sort_order") is not None:
                item.sort_order = float(body["sort_order"])
            if "parent_id" in body:
                new_pid = uuid.UUID(body["parent_id"]) if body["parent_id"] else None
                await assert_no_parent_cycle(session, item.id, new_pid, item.project_id)
                item.parent_id = new_pid
            if "domain_id" in body:
                item.domain_id = uuid.UUID(body["domain_id"]) if body["domain_id"] else None
            if "iteration_id" in body:
                item.iteration_id = uuid.UUID(body["iteration_id"]) if body["iteration_id"] else None

            if new_cat == "done":
                item.completed_at = item.completed_at or naive_utc_now()
                item.remaining_hours = 0.0
            else:
                item.completed_at = None

            await session.flush()
            col_count = await session.scalar(
                select(func.count(WorkItem.id)).where(
                    WorkItem.project_id == proj.id,
                    WorkItem.status_key == new_key,
                    WorkItem.archived_at.is_(None),
                )
            )
            wip_limit = cols[new_key].get("wip_limit")
            wip_exceeded = bool(wip_limit and (col_count or 0) > wip_limit)

            await source_event(
                session,
                item,
                kind="work_item",
                family="collaboration",
                action="completed" if new_cat == "done" else "moved",
                actor_user_id=user.id,
            )
            await session.commit()
            return json(
                {
                    "item": _serialize_item(item),
                    "wip_exceeded": wip_exceeded,
                    "column_count": int(col_count or 0),
                    "wip_limit": wip_limit,
                }
            )
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.post("/items/<item_id:uuid>/time-entries")
async def log_work_item_time(request: Request, item_id: uuid.UUID):
    """POST /api/v1/projects/items/:item_id/time-entries -- Append contributor effort log."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)
    try:
        hours = float(body.get("hours"))
    except (TypeError, ValueError):
        return json({"error": "hours must be a positive number"}, status=400)
    if not (0 < hours <= 240):
        return json({"error": "hours must be between 0 and 240"}, status=400)

    async with request.app.ctx.db() as session:
        item = await session.get(WorkItem, item_id)
        if item is None:
            return json({"error": "Work item not found"}, status=404)
        try:
            member = await _require_active_member(session, request, item.ecosystem_id)
            item.logged_hours = round(float(item.logged_hours or 0.0) + hours, 2)
            if body.get("remaining_hours") not in (None, ""):
                item.remaining_hours = max(0.0, float(body["remaining_hours"]))
            else:
                base_rem = item.remaining_hours if item.remaining_hours is not None else float(item.estimated_hours or 0.0)
                item.remaining_hours = round(max(0.0, base_rem - hours), 2)

            te = WorkItemTimeEntry(
                id=uuid.uuid4(),
                work_item_id=item.id,
                project_id=item.project_id,
                ecosystem_id=item.ecosystem_id,
                member_id=member.id,
                hours=hours,
                remaining_hours_after=item.remaining_hours,
                note=(str_field(body, "note") or "").strip()[:500] or None,
                logged_at=parse_iso_utc(body.get("logged_at")) or naive_utc_now(),
            )
            session.add(te)
            await session.commit()
            return json(
                {
                    "time_entry": _serialize_time_entry(te, member.display_name),
                    "item": _serialize_item(item),
                },
                status=201,
            )
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.post("/items/<item_id:uuid>/links")
async def add_work_item_link(request: Request, item_id: uuid.UUID):
    """POST /api/v1/projects/items/:item_id/links -- Add directed work-item DAG edge."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)
    link_type = str(body.get("link_type") or "relates_to").strip().lower()
    if link_type not in VALID_LINK_TYPES:
        return json({"error": f"Invalid link_type: {link_type}"}, status=400)

    async with request.app.ctx.db() as session:
        src = await session.get(WorkItem, item_id)
        if src is None:
            return json({"error": "Source work item not found"}, status=404)
        try:
            member = await _require_active_member(session, request, src.ecosystem_id)
            target = None
            if body.get("target_item_id"):
                target = await session.get(WorkItem, uuid.UUID(str(body["target_item_id"])))
            elif body.get("target_business_id"):
                target = await session.scalar(
                    select(WorkItem).where(
                        WorkItem.ecosystem_id == src.ecosystem_id,
                        WorkItem.business_id == str(body["target_business_id"]).strip().upper(),
                    )
                )
            if target is None or target.ecosystem_id != src.ecosystem_id:
                raise ApiError(404, "Target work item not found in this ecosystem")

            if link_type == "blocks":
                await assert_no_blocks_cycle(session, src.ecosystem_id, src.id, target.id)

            existing = await session.scalar(
                select(WorkItemLink).where(
                    WorkItemLink.source_item_id == src.id,
                    WorkItemLink.target_item_id == target.id,
                    WorkItemLink.link_type == link_type,
                )
            )
            if existing is not None:
                return json({"link": _serialize_item_link(existing)}, status=200)

            lk = WorkItemLink(
                id=uuid.uuid4(),
                ecosystem_id=src.ecosystem_id,
                source_item_id=src.id,
                target_item_id=target.id,
                link_type=link_type,
                note=(str_field(body, "note") or "").strip()[:300] or None,
                created_by_member_id=member.id,
            )
            session.add(lk)
            await session.commit()
            return json({"link": _serialize_item_link(lk)}, status=201)
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.delete("/items/<item_id:uuid>/links/<link_id:uuid>")
async def delete_work_item_link(request: Request, item_id: uuid.UUID, link_id: uuid.UUID):
    user, err = require_auth_user(request)
    if err:
        return err
    async with request.app.ctx.db() as session:
        lk = await session.get(WorkItemLink, link_id)
        if lk is None or item_id not in (lk.source_item_id, lk.target_item_id):
            return json({"error": "Link not found"}, status=404)
        try:
            await _require_active_member(session, request, lk.ecosystem_id)
            await session.delete(lk)
            await session.commit()
            return json({"deleted": True})
        except ApiError as exc:
            return _err(exc)


@projects_api_bp.post("/<project_id:uuid>/governance-links")
async def add_governance_link(request: Request, project_id: uuid.UUID):
    """POST /api/v1/projects/:id/governance-links -- Link project or work item to NEOS governance record."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)
    target_kind = str(body.get("target_kind") or "").strip().lower()
    raw_target = str_field(body, "target_id")
    relation_type = str(body.get("relation_type") or "implements").strip().lower()
    if target_kind not in VALID_GOV_KINDS or not raw_target:
        return json({"error": "Valid target_kind and target_id are required"}, status=400)
    if relation_type not in VALID_RELATION_TYPES:
        return json({"error": f"Invalid relation_type: {relation_type}"}, status=400)

    async with request.app.ctx.db() as session:
        proj = await session.get(Project, project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            member = await _require_active_member(session, request, proj.ecosystem_id)
            target_id = uuid.UUID(raw_target)
            await validate_governance_target(
                session, ecosystem_id=proj.ecosystem_id, target_kind=target_kind, target_id=target_id
            )
            wi_id = uuid.UUID(body["work_item_id"]) if body.get("work_item_id") else None
            if wi_id is not None:
                wi = await session.get(WorkItem, wi_id)
                if wi is None or wi.project_id != proj.id:
                    raise ApiError(404, "Work item not found in this project")

            gl = ProjectGovernanceLink(
                id=uuid.uuid4(),
                ecosystem_id=proj.ecosystem_id,
                project_id=proj.id,
                work_item_id=wi_id,
                target_kind=target_kind,
                target_id=target_id,
                relation_type=relation_type,
                note=(str_field(body, "note") or "").strip()[:300] or None,
                created_by_member_id=member.id,
            )
            session.add(gl)
            await session.commit()
            hydrated = await hydrate_governance_links(session, [gl])
            return json({"governance_link": hydrated[0]}, status=201)
        except ApiError as exc:
            await session.rollback()
            return _err(exc)


@projects_api_bp.delete("/<project_id:uuid>/governance-links/<link_id:uuid>")
async def delete_governance_link(request: Request, project_id: uuid.UUID, link_id: uuid.UUID):
    user, err = require_auth_user(request)
    if err:
        return err
    async with request.app.ctx.db() as session:
        gl = await session.get(ProjectGovernanceLink, link_id)
        if gl is None or gl.project_id != project_id:
            return json({"error": "Governance link not found"}, status=404)
        try:
            await _require_active_member(session, request, gl.ecosystem_id)
            await session.delete(gl)
            await session.commit()
            return json({"deleted": True})
        except ApiError as exc:
            return _err(exc)


@projects_api_bp.post("/<project_id:uuid>/ai-decompose")
async def ai_decompose_project(request: Request, project_id: uuid.UUID):
    """POST /api/v1/projects/:id/ai-decompose -- The Architect: preview or commit an AI-decomposed task graph."""
    user, err = require_auth_user(request)
    if err:
        return err
    body = parse_json_object(request)
    prompt = (str_field(body, "prompt") or "").strip()
    commit = bool(body.get("commit", False))

    async with request.app.ctx.db() as session:
        proj = await session.get(Project, project_id)
        if proj is None:
            return json({"error": "Project not found"}, status=404)
        try:
            member = await _require_active_member(session, request, proj.ecosystem_id)
            plan = body.get("plan") if (commit and isinstance(body.get("plan"), dict)) else None
            if plan is None:
                if not prompt:
                    raise ApiError(400, "prompt is required")
                plan = await ai_decompose_objective(project=proj, objective=prompt)

            if not commit:
                return json({"committed": False, "plan": plan})

            cols = column_map_for(proj)
            default_col_key = next(iter(cols.keys()))
            default_cat = cols[default_col_key]["category"]
            temp_to_item: dict[str, WorkItem] = {}
            created_items: list[WorkItem] = []

            for idx, raw in enumerate(plan.get("items") or []):
                if not isinstance(raw, dict) or not str(raw.get("title") or "").strip():
                    continue
                itype = str(raw.get("item_type") or "task").lower()
                if itype not in VALID_ITEM_TYPES:
                    itype = "task"
                prio = str(raw.get("priority") or "medium").lower()
                if prio not in VALID_PRIORITIES:
                    prio = "medium"
                parent_temp = raw.get("parent_temp_id")
                parent_item = temp_to_item.get(str(parent_temp)) if parent_temp else None
                biz_id = await _next_business_id(session, proj)
                est = float(raw["estimated_hours"]) if raw.get("estimated_hours") not in (None, "") else None
                ac_list = [
                    {"id": f"ac-{i+1}", "text": str(t).strip(), "done": False}
                    for i, t in enumerate(raw.get("acceptance_criteria") or [])
                    if str(t).strip()
                ]
                wi = WorkItem(
                    id=uuid.uuid4(),
                    project_id=proj.id,
                    ecosystem_id=proj.ecosystem_id,
                    business_id=biz_id,
                    item_type=itype,
                    parent_id=parent_item.id if parent_item else None,
                    domain_id=proj.domain_id,
                    title=str(raw["title"]).strip()[:300],
                    description=str(raw.get("description") or "").strip() or None,
                    acceptance_criteria=ac_list,
                    status_key=default_col_key,
                    status_category=default_cat,
                    priority=prio,
                    sort_order=float((idx + 1) * 1000),
                    reporter_member_id=member.id,
                    story_points=float(raw["story_points"]) if raw.get("story_points") not in (None, "") else None,
                    estimated_hours=est,
                    remaining_hours=est,
                )
                session.add(wi)
                await session.flush()
                if raw.get("temp_id"):
                    temp_to_item[str(raw["temp_id"])] = wi
                created_items.append(wi)

            for edge in plan.get("blocks") or []:
                if not isinstance(edge, dict):
                    continue
                s_item = temp_to_item.get(str(edge.get("source_temp_id") or ""))
                t_item = temp_to_item.get(str(edge.get("target_temp_id") or ""))
                if s_item and t_item and s_item.id != t_item.id:
                    session.add(
                        WorkItemLink(
                            id=uuid.uuid4(),
                            ecosystem_id=proj.ecosystem_id,
                            source_item_id=s_item.id,
                            target_item_id=t_item.id,
                            link_type="blocks",
                            created_by_member_id=member.id,
                        )
                    )

            await session.commit()
            return json(
                {
                    "committed": True,
                    "created_count": len(created_items),
                    "items": [_serialize_item(i) for i in created_items],
                },
                status=201,
            )
        except ApiError as exc:
            await session.rollback()
            return _err(exc)
