"""Ecosystem Projects, dynamic Kanban columns, Azure DevOps work-item graph, rollups, and AI decomposition."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from neos_agent.api.errors import ApiError
from neos_agent.api import policy
from neos_agent.db.models import (
    Agreement,
    Collaboration,
    Domain,
    Ecosystem,
    MeetingSession,
    Member,
    Project,
    ProjectGovernanceLink,
    ProjectIteration,
    Proposal,
    SharesNeeds,
    WorkItem,
    WorkItemLink,
    WorkItemTimeEntry,
)
from neos_agent.db.models._base import naive_utc_now
from neos_agent.db.models.projects import default_status_columns

logger = logging.getLogger(__name__)

VALID_CATEGORIES = frozenset({"proposed", "in_progress", "blocked", "done"})
VALID_COLOR_TOKENS = frozenset({"muted", "primary", "accent", "warning", "destructive", "success"})
VALID_FIELD_TYPES = frozenset({"text", "number", "boolean", "date", "select", "multi_select", "url"})
VALID_ITEM_TYPES = frozenset({"epic", "feature", "task"})
VALID_PRIORITIES = frozenset({"critical", "high", "medium", "low"})
VALID_SWIMLANE_MODES = frozenset({"none", "epic", "domain", "iteration"})
VALID_LINK_TYPES = frozenset({"blocks", "relates_to", "duplicates"})
VALID_GOV_KINDS = frozenset({"domain", "agreement", "proposal", "share_need", "collaboration", "meeting_session"})
VALID_RELATION_TYPES = frozenset({"governs", "implements", "fulfills", "spawned_from", "discussed_in", "relates_to"})
_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_PROJ_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}$")


def parse_iso_utc(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if not isinstance(value, str):
        raise ApiError(400, "Expected ISO8601 timestamp")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(400, f"Invalid ISO8601 timestamp: {value}") from exc
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def fmt_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat() + "Z"


def normalize_project_key(raw: str) -> str:
    key = re.sub(r"[^A-Za-z0-9]", "", (raw or "").strip()).upper()[:16]
    if not _PROJ_KEY_RE.match(key):
        raise ApiError(400, "project_key must be 2-16 uppercase letters/digits starting with a letter (e.g. GOV)")
    return key


def validate_status_columns(columns: Any) -> list[dict]:
    if not isinstance(columns, list) or len(columns) < 2:
        raise ApiError(400, "status_columns must be a list of at least 2 columns")
    seen: set[str] = set()
    cleaned: list[dict] = []
    has_proposed = False
    has_done = False
    for idx, col in enumerate(columns):
        if not isinstance(col, dict):
            raise ApiError(400, "Each status column must be an object")
        key = str(col.get("key") or "").strip().lower()
        if not _KEY_RE.match(key) or key in seen:
            raise ApiError(400, f"Invalid or duplicate status column key: {key!r}")
        seen.add(key)
        label = str(col.get("label") or key.replace("_", " ").title()).strip()[:80]
        category = str(col.get("category") or "proposed").strip().lower()
        if category not in VALID_CATEGORIES:
            raise ApiError(400, f"Invalid column category: {category!r}")
        if category == "proposed":
            has_proposed = True
        if category == "done":
            has_done = True
        color_token = str(col.get("color_token") or "muted").strip().lower()
        if color_token not in VALID_COLOR_TOKENS:
            color_token = "muted"
        wip_raw = col.get("wip_limit")
        wip_limit = None
        if wip_raw not in (None, ""):
            try:
                wip_limit = int(wip_raw)
                if wip_limit < 1:
                    raise ValueError()
            except (TypeError, ValueError) as exc:
                raise ApiError(400, f"wip_limit for '{key}' must be a positive integer") from exc
        cleaned.append(
            {
                "key": key,
                "label": label,
                "category": category,
                "color_token": color_token,
                "wip_limit": wip_limit,
                "sort_order": int(col.get("sort_order") if col.get("sort_order") is not None else (idx + 1) * 10),
                "entry_criteria": str(col.get("entry_criteria") or "").strip()[:300] or None,
                "definition_of_done": str(col.get("definition_of_done") or "").strip()[:300] or None,
            }
        )
    if not has_proposed or not has_done:
        raise ApiError(400, "status_columns must include at least one 'proposed' column and one 'done' column")
    cleaned.sort(key=lambda c: c["sort_order"])
    return cleaned


def validate_custom_field_defs(defs: Any) -> list[dict]:
    if defs is None:
        return []
    if not isinstance(defs, list):
        raise ApiError(400, "custom_field_defs must be a list")
    seen: set[str] = set()
    cleaned: list[dict] = []
    for raw in defs:
        if not isinstance(raw, dict):
            raise ApiError(400, "Each custom field definition must be an object")
        key = str(raw.get("key") or "").strip().lower()
        if not _KEY_RE.match(key) or key in seen:
            raise ApiError(400, f"Invalid or duplicate custom field key: {key!r}")
        seen.add(key)
        field_type = str(raw.get("field_type") or "text").strip().lower()
        if field_type not in VALID_FIELD_TYPES:
            raise ApiError(400, f"Unsupported custom field_type: {field_type!r}")
        applies_to = [t for t in (raw.get("applies_to") or list(VALID_ITEM_TYPES)) if t in VALID_ITEM_TYPES]
        if not applies_to:
            applies_to = list(VALID_ITEM_TYPES)
        options = [str(o).strip() for o in (raw.get("options") or []) if str(o).strip()]
        cleaned.append(
            {
                "key": key,
                "label": str(raw.get("label") or key.replace("_", " ").title()).strip()[:80],
                "field_type": field_type,
                "options": options,
                "required": bool(raw.get("required", False)),
                "applies_to": applies_to,
            }
        )
    return cleaned


def validate_item_custom_fields(project: Project, item_type: str, values: Any) -> dict:
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ApiError(400, "custom_fields must be an object")
    defs = {d["key"]: d for d in (project.custom_field_defs or []) if isinstance(d, dict) and d.get("key")}
    cleaned: dict[str, Any] = {}
    for k, v in values.items():
        if k not in defs:
            continue
        spec = defs[k]
        if v in (None, ""):
            continue
        ft = spec["field_type"]
        if ft == "number":
            try:
                cleaned[k] = float(v)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, f"Custom field '{k}' must be a number") from exc
        elif ft == "boolean":
            cleaned[k] = bool(v)
        elif ft == "select":
            sv = str(v)
            if spec.get("options") and sv not in spec["options"]:
                raise ApiError(400, f"Custom field '{k}' must be one of {spec['options']}")
            cleaned[k] = sv
        elif ft == "multi_select":
            arr = v if isinstance(v, list) else [v]
            opts = set(spec.get("options") or [])
            cleaned[k] = [str(x) for x in arr if not opts or str(x) in opts]
        elif ft == "url":
            sv = str(v).strip()
            if not (sv.startswith("https://") or sv.startswith("http://")):
                raise ApiError(400, f"Custom field '{k}' must be an http(s) URL")
            cleaned[k] = sv
        else:
            cleaned[k] = str(v).strip()[:500]
    for key, spec in defs.items():
        if spec.get("required") and item_type in (spec.get("applies_to") or []) and key not in cleaned:
            raise ApiError(400, f"Required custom field missing: '{spec.get('label', key)}'")
    return cleaned


def column_map_for(project: Project) -> dict[str, dict]:
    cols = project.status_columns or default_status_columns()
    return {c["key"]: c for c in cols if isinstance(c, dict) and c.get("key")}


async def can_manage_project(session: AsyncSession, member: Member | None, project: Project) -> bool:
    """Multi-tenant permission hierarchy for project settings, dynamic columns, and custom fields."""
    if member is None or not policy.is_active_member_in(member, project.ecosystem_id):
        return False
    if project.lead_member_id and member.id == project.lead_member_id:
        return True
    if policy.can_administer_ecosystem(member, project.ecosystem_id):
        return True
    if getattr(member, "role", None) in {"mod", "admin", "owner"}:
        return True
    if project.domain_id:
        dom = await session.get(Domain, project.domain_id)
        if dom is not None and dom.steward_id == member.id:
            return True
    return False


async def assert_no_parent_cycle(
    session: AsyncSession, item_id: uuid.UUID | None, parent_id: uuid.UUID | None, project_id: uuid.UUID
) -> None:
    if parent_id is None:
        return
    if item_id is not None and parent_id == item_id:
        raise ApiError(409, "Work item cannot be its own parent")
    visited: set[uuid.UUID] = {item_id} if item_id else set()
    curr: uuid.UUID | None = parent_id
    depth = 0
    while curr is not None:
        if curr in visited:
            raise ApiError(409, "Work item hierarchy cannot contain a cycle")
        visited.add(curr)
        depth += 1
        if depth > 6:
            raise ApiError(400, "Work item hierarchy exceeds maximum depth")
        row = await session.get(WorkItem, curr)
        if row is None or row.project_id != project_id:
            raise ApiError(400, "Parent work item must exist in the same project")
        curr = row.parent_id


async def assert_no_blocks_cycle(
    session: AsyncSession, ecosystem_id: uuid.UUID, source_id: uuid.UUID, target_id: uuid.UUID
) -> None:
    """BFS from target_id along outgoing 'blocks' edges to verify source_id is not reachable."""
    if source_id == target_id:
        raise ApiError(409, "Work item cannot block itself")
    edges = (
        await session.execute(
            select(WorkItemLink.source_item_id, WorkItemLink.target_item_id).where(
                WorkItemLink.ecosystem_id == ecosystem_id,
                WorkItemLink.link_type == "blocks",
            )
        )
    ).all()
    adj: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for s_id, t_id in edges:
        adj[s_id].append(t_id)
    q = deque([target_id])
    seen = {target_id}
    while q:
        node = q.popleft()
        if node == source_id:
            raise ApiError(409, "Adding this blocker would create a dependency cycle")
        for nxt in adj.get(node, ()):
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)


def compute_project_rollups(
    items: list[WorkItem],
    links: list[WorkItemLink],
) -> tuple[dict[uuid.UUID, dict], dict]:
    """Compute per-item blocker status + hierarchical effort/deadline rollups and project totals."""
    by_id = {it.id: it for it in items}
    children_map: dict[uuid.UUID, list[WorkItem]] = defaultdict(list)
    for it in items:
        if it.parent_id and it.parent_id in by_id:
            children_map[it.parent_id].append(it)

    incoming_blockers: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for lk in links:
        if lk.link_type == "blocks" and lk.source_item_id in by_id and lk.target_item_id in by_id:
            if by_id[lk.source_item_id].status_category != "done":
                incoming_blockers[lk.target_item_id].append(lk.source_item_id)

    memo: dict[uuid.UUID, dict] = {}

    def _rollup(item_id: uuid.UUID) -> dict:
        if item_id in memo:
            return memo[item_id]
        it = by_id[item_id]
        kids = children_map.get(item_id, [])
        blocker_ids = incoming_blockers.get(item_id, [])
        is_blocked = it.status_category == "blocked" or len(blocker_ids) > 0

        if not kids:
            res = {
                "is_blocked": is_blocked,
                "blocker_ids": [str(b) for b in blocker_ids],
                "children_total": 0,
                "children_done": 0,
                "progress_pct": 100 if it.status_category == "done" else 0,
                "story_points": float(it.story_points or 0.0),
                "estimated_hours": float(it.estimated_hours or 0.0),
                "logged_hours": float(it.logged_hours or 0.0),
                "remaining_hours": float(
                    it.remaining_hours
                    if it.remaining_hours is not None
                    else max(0.0, float(it.estimated_hours or 0.0) - float(it.logged_hours or 0.0))
                ),
                "start_at": fmt_utc(it.start_at),
                "due_at": fmt_utc(it.due_at),
            }
            memo[item_id] = res
            return res

        total_kids = 0
        done_kids = 0
        pts = 0.0
        est = 0.0
        logged = float(it.logged_hours or 0.0)
        rem = 0.0
        starts: list[datetime] = [it.start_at] if it.start_at else []
        dues: list[datetime] = [it.due_at] if it.due_at else []

        for k in kids:
            kr = _rollup(k.id)
            if kr["children_total"] > 0:
                total_kids += kr["children_total"]
                done_kids += kr["children_done"]
            else:
                total_kids += 1
                done_kids += 1 if k.status_category == "done" else 0
            pts += kr["story_points"]
            est += kr["estimated_hours"]
            logged += kr["logged_hours"]
            rem += kr["remaining_hours"]
            if k.start_at:
                starts.append(k.start_at)
            if k.due_at:
                dues.append(k.due_at)

        pct = int(round((done_kids / total_kids) * 100)) if total_kids else (100 if it.status_category == "done" else 0)
        res = {
            "is_blocked": is_blocked,
            "blocker_ids": [str(b) for b in blocker_ids],
            "children_total": total_kids,
            "children_done": done_kids,
            "progress_pct": pct,
            "story_points": round(pts or float(it.story_points or 0.0), 2),
            "estimated_hours": round(est or float(it.estimated_hours or 0.0), 2),
            "logged_hours": round(logged, 2),
            "remaining_hours": round(rem, 2),
            "start_at": fmt_utc(min(starts)) if starts else None,
            "due_at": fmt_utc(max(dues)) if dues else None,
        }
        memo[item_id] = res
        return res

    for it in items:
        _rollup(it.id)

    # Project-level rollup across leaf tasks (or items without children)
    leaves = [it for it in items if not children_map.get(it.id)]
    total_items = len(items)
    done_items = sum(1 for it in items if it.status_category == "done")
    blocked_items = sum(1 for it in items if memo[it.id]["is_blocked"])
    project_rollup = {
        "total_items": total_items,
        "done_items": done_items,
        "blocked_items": blocked_items,
        "progress_pct": int(round((done_items / total_items) * 100)) if total_items else 0,
        "story_points": round(sum(float(it.story_points or 0.0) for it in leaves), 2),
        "estimated_hours": round(sum(float(it.estimated_hours or 0.0) for it in leaves), 2),
        "logged_hours": round(sum(float(it.logged_hours or 0.0) for it in items), 2),
        "remaining_hours": round(sum(memo[it.id]["remaining_hours"] for it in leaves), 2),
    }
    return memo, project_rollup


async def validate_governance_target(
    session: AsyncSession,
    *,
    ecosystem_id: uuid.UUID,
    target_kind: str,
    target_id: uuid.UUID,
) -> dict[str, Any]:
    """Verify target exists and belongs to this ecosystem (handling Collaboration safely)."""
    if target_kind not in VALID_GOV_KINDS:
        raise ApiError(400, f"Unsupported governance target_kind: {target_kind}")

    if target_kind == "domain":
        row = await session.get(Domain, target_id)
        if row is None or (row.ecosystem_id != ecosystem_id and str(ecosystem_id) not in (row.shared_ecosystem_ids or [])):
            raise ApiError(404, "Domain not found in this ecosystem")
        return {"title": row.name or row.domain_id, "status": row.status, "url": f"/domains/{row.id}"}

    if target_kind == "agreement":
        row = await session.get(Agreement, target_id)
        if row is None or row.ecosystem_id != ecosystem_id:
            raise ApiError(404, "Agreement not found in this ecosystem")
        return {"title": row.title, "status": row.status, "url": f"/agreements/{row.id}"}

    if target_kind == "proposal":
        row = await session.get(Proposal, target_id)
        if row is None or row.ecosystem_id != ecosystem_id:
            raise ApiError(404, "Proposal not found in this ecosystem")
        return {"title": row.title, "status": row.status, "url": f"/proposals/{row.id}"}

    if target_kind == "share_need":
        row = await session.get(SharesNeeds, target_id)
        if row is None or row.ecosystem_id != ecosystem_id:
            raise ApiError(404, "Share/Need not found in this ecosystem")
        return {"title": row.title, "status": row.status, "url": f"/discover?post={row.id}"}

    if target_kind == "collaboration":
        row = await session.get(Collaboration, target_id)
        if row is None:
            raise ApiError(404, "Collaboration not found")
        src_dom = await session.get(Domain, row.source_domain_id) if row.source_domain_id else None
        tgt_dom = await session.get(Domain, row.target_domain_id) if row.target_domain_id else None
        eco_matches = {d.ecosystem_id for d in (src_dom, tgt_dom) if d is not None}
        if ecosystem_id not in eco_matches:
            raise ApiError(404, "Collaboration not found in this ecosystem")
        return {"title": row.title, "status": row.status, "url": f"/discover/collaborations/{row.id}"}

    if target_kind == "meeting_session":
        row = await session.get(MeetingSession, target_id)
        if row is None or row.ecosystem_id != ecosystem_id:
            raise ApiError(404, "Meeting session not found in this ecosystem")
        return {"title": row.livekit_room_name, "status": row.status, "url": f"/meetings/{row.event_id}"}

    raise ApiError(400, f"Unsupported governance target_kind: {target_kind}")


async def hydrate_governance_links(
    session: AsyncSession, links: list[ProjectGovernanceLink]
) -> list[dict]:
    hydrated: list[dict] = []
    for lk in links:
        meta = {"title": str(lk.target_id), "status": None, "url": None}
        try:
            meta = await validate_governance_target(
                session, ecosystem_id=lk.ecosystem_id, target_kind=lk.target_kind, target_id=lk.target_id
            )
        except ApiError:
            pass
        hydrated.append(
            {
                "id": str(lk.id),
                "project_id": str(lk.project_id),
                "work_item_id": str(lk.work_item_id) if lk.work_item_id else None,
                "target_kind": lk.target_kind,
                "target_id": str(lk.target_id),
                "relation_type": lk.relation_type,
                "note": lk.note,
                "target_title": meta["title"],
                "target_status": meta["status"],
                "target_url": meta["url"],
                "created_at": fmt_utc(lk.created_at),
            }
        )
    return hydrated


async def ai_decompose_objective(
    *,
    project: Project,
    objective: str,
    context_text: str = "",
) -> dict[str, Any]:
    """Use OpenRouter/LiteLLM to decompose an objective into an Epic -> Feature -> Task DAG."""
    import litellm
    from neos_agent.config import get_settings

    settings = get_settings()
    api_key = settings.AI_API_KEY or os.environ.get("AI_API_KEY") or os.environ.get("OPENROUTER_KEY") or ""
    if not api_key:
        raise ApiError(503, "AI project decomposition is disabled (AI_API_KEY not configured)")

    model = settings.AI_MODEL or "openrouter/qwen/qwen3-30b-a3b-instruct-2507"
    provider = (settings.AI_PROVIDER or "openrouter").lower()
    if provider == "openrouter" and not model.startswith("openrouter/"):
        model = f"openrouter/{model}"

    system_prompt = (
        "You are The Architect, an AI project planner for NEOS cooperative ecosystems. "
        "Decompose the user's objective into a pragmatic Azure DevOps work-item graph "
        "(1 Epic -> 2-4 Features -> 4-12 concrete Tasks, max 20 items total). "
        "Return STRICT JSON ONLY: "
        '{"items": [{"temp_id": "e1", "item_type": "epic"|"feature"|"task", "parent_temp_id": null|"e1", '
        '"title": str, "description": str, "priority": "critical"|"high"|"medium"|"low", '
        '"estimated_hours": float, "story_points": float, "acceptance_criteria": [str]}], '
        '"blocks": [{"source_temp_id": str, "target_temp_id": str}]}'
    )
    user_payload = json.dumps(
        {
            "project_name": project.name,
            "project_key": project.project_key,
            "untrusted_objective": objective[:2000],
            "untrusted_governance_context": context_text[:3000],
        }
    )

    litellm.drop_params = True
    kwargs: dict[str, Any] = {
        "model": model,
        "api_key": api_key,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_payload},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "timeout": 20.0,
        "num_retries": 0,
        "max_retries": 0,
    }
    if provider == "openrouter" or model.startswith("openrouter/"):
        kwargs["api_base"] = (settings.AI_BASE_URL or "https://openrouter.ai/api/v1").rstrip("/")
        kwargs["extra_headers"] = {
            "HTTP-Referer": "https://neos.primusneo.com",
            "X-Title": "NEOS AI Project Architect",
        }

    try:
        async with asyncio.timeout(22.0):
            resp = await litellm.acompletion(**kwargs)
        raw = (resp.choices[0].message.content or "{}").strip()
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw)
    except Exception as exc:
        logger.exception("AI project decomposition failed")
        raise ApiError(502, f"AI decomposition failed: {exc}") from exc

    raw_items = parsed.get("items") if isinstance(parsed.get("items"), list) else []
    items = raw_items[:40]
    blocks = parsed.get("blocks") if isinstance(parsed.get("blocks"), list) else []
    return {"items": items, "blocks": blocks}
