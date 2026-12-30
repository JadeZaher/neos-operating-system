"""Unit tests for Ecosystem Projects, dynamic Kanban columns, Azure DevOps graph, rollups, and voice commands."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import neos_agent.db.course_models  # noqa: F401
from neos_agent.api.errors import ApiError
from neos_agent.db.models import (
    Agreement,
    Base,
    Domain,
    Ecosystem,
    Member,
    Project,
    ProjectGovernanceLink,
    User,
    WorkItem,
    WorkItemLink,
)
from neos_agent.db.models.projects import default_status_columns
from neos_agent.services.meet_voice import parse_fast_voice_command
from neos_agent.services.projects import (
    assert_no_blocks_cycle,
    assert_no_parent_cycle,
    compute_project_rollups,
    validate_custom_field_defs,
    validate_governance_target,
    validate_item_custom_fields,
    validate_status_columns,
)


def test_dynamic_status_columns_and_custom_fields():
    cols = validate_status_columns(default_status_columns())
    assert len(cols) == 6
    assert any(c["category"] == "proposed" for c in cols)
    assert any(c["category"] == "done" for c in cols)

    # Reject missing 'done' category
    with pytest.raises(ApiError):
        validate_status_columns([
            {"key": "a", "label": "A", "category": "proposed"},
            {"key": "b", "label": "B", "category": "in_progress"},
        ])

    defs = validate_custom_field_defs([
        {"key": "risk", "label": "Risk", "field_type": "select", "options": ["low", "high"], "required": True, "applies_to": ["task"]},
        {"key": "budget", "label": "Budget", "field_type": "number"},
    ])
    proj = Project(
        id=uuid.uuid4(),
        ecosystem_id=uuid.uuid4(),
        project_key="GOV",
        name="Governance Ops",
        status_columns=cols,
        custom_field_defs=defs,
    )
    valid = validate_item_custom_fields(proj, "task", {"risk": "high", "budget": "1200"})
    assert valid == {"risk": "high", "budget": 1200.0}

    with pytest.raises(ApiError):
        validate_item_custom_fields(proj, "task", {"budget": 100})  # missing required 'risk'


@pytest.mark.asyncio
async def test_work_item_graph_rollups_cycles_and_governance_links():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        eco = Ecosystem(id=uuid.uuid4(), name="OmniOne", status="active")
        dom = Domain(id=uuid.uuid4(), ecosystem_id=eco.id, domain_id="treasury", name="Treasury", status="active")
        ag = Agreement(id=uuid.uuid4(), ecosystem_id=eco.id, agreement_id="AGR-1", title="Treasury Charter", type="uaf", status="active", text="Rules")
        user = User(id=uuid.uuid4(), username="lead_u", display_name="Lead")
        member = Member(id=uuid.uuid4(), user_id=user.id, ecosystem_id=eco.id, member_id="M1", display_name="Lead", current_status="active", role="admin")
        proj = Project(id=uuid.uuid4(), ecosystem_id=eco.id, domain_id=dom.id, project_key="TRE", name="Treasury Launch", lead_member_id=member.id)
        s.add_all([eco, dom, ag, user, member, proj])
        await s.flush()

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        epic = WorkItem(id=uuid.uuid4(), project_id=proj.id, ecosystem_id=eco.id, business_id="TRE-1", item_type="epic", title="Launch Treasury", status_key="in_progress", status_category="in_progress")
        t1 = WorkItem(id=uuid.uuid4(), project_id=proj.id, ecosystem_id=eco.id, business_id="TRE-2", item_type="task", parent_id=epic.id, title="Setup Multisig", status_key="done", status_category="done", story_points=3, estimated_hours=4, logged_hours=4, remaining_hours=0, start_at=now, due_at=now + timedelta(days=2))
        t2 = WorkItem(id=uuid.uuid4(), project_id=proj.id, ecosystem_id=eco.id, business_id="TRE-3", item_type="task", parent_id=epic.id, title="Publish Ledger", status_key="in_progress", status_category="in_progress", story_points=5, estimated_hours=8, logged_hours=2, remaining_hours=6, start_at=now + timedelta(days=1), due_at=now + timedelta(days=5))
        t3 = WorkItem(id=uuid.uuid4(), project_id=proj.id, ecosystem_id=eco.id, business_id="TRE-4", item_type="task", parent_id=epic.id, title="Audit Sign-off", status_key="backlog", status_category="proposed", story_points=2, estimated_hours=4, logged_hours=0, remaining_hours=4)
        s.add_all([epic, t1, t2, t3])
        await s.flush()

        # t2 blocks t3 -> t3 should compute is_blocked=True because t2 is not done
        lk = WorkItemLink(id=uuid.uuid4(), ecosystem_id=eco.id, source_item_id=t2.id, target_item_id=t3.id, link_type="blocks")
        s.add(lk)
        await s.flush()

        # Cycle check: t3 blocking t2 must raise 409
        with pytest.raises(ApiError):
            await assert_no_blocks_cycle(s, eco.id, t3.id, t2.id)

        # Parent cycle check: epic parent = t1 must raise 409
        with pytest.raises(ApiError):
            await assert_no_parent_cycle(s, epic.id, t1.id, proj.id)

        # Governance link validation
        meta = await validate_governance_target(s, ecosystem_id=eco.id, target_kind="agreement", target_id=ag.id)
        assert meta["title"] == "Treasury Charter"
        assert meta["url"] == f"/agreements/{ag.id}"

        rollups, proj_rollup = compute_project_rollups([epic, t1, t2, t3], [lk])
        assert rollups[t3.id]["is_blocked"] is True
        assert rollups[epic.id]["children_total"] == 3
        assert rollups[epic.id]["children_done"] == 1
        assert rollups[epic.id]["story_points"] == 10.0
        assert rollups[epic.id]["estimated_hours"] == 16.0
        assert rollups[epic.id]["logged_hours"] == 6.0
        assert rollups[epic.id]["remaining_hours"] == 10.0
        assert proj_rollup["blocked_items"] == 1
        assert proj_rollup["story_points"] == 10.0

    await engine.dispose()


def test_kanban_voice_commands_and_catalog():
    from neos_agent.services.node_admin_catalog import EVIDENCE, WRITABLE

    assert {"projects", "project_iterations", "work_items", "work_item_links", "project_governance_links"} <= set(WRITABLE)
    assert "work_item_time_entries" in EVIDENCE

    eco = str(uuid.uuid4())
    c1 = parse_fast_voice_command("Hey NEOS, create task Draft land lease checklist in project GOV", ecosystem_id=eco)
    assert len(c1) == 1 and c1[0]["mcp_tool_name"] == "create_work_item"
    assert c1[0]["mcp_arguments"]["project_id"] == "GOV"

    c2 = parse_fast_voice_command("move task GOV-14 to in progress", ecosystem_id=eco)
    assert len(c2) == 1 and c2[0]["mcp_tool_name"] == "update_work_item"
    assert c2[0]["mcp_arguments"]["status_key"] == "in_progress"

    c3 = parse_fast_voice_command("log 2.5 hours on GOV-14 for drafting", ecosystem_id=eco)
    assert len(c3) == 1 and c3[0]["mcp_tool_name"] == "log_work_item_effort"
    assert c3[0]["mcp_arguments"]["hours"] == 2.5
