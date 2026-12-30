"""Add ecosystem projects, iterations, work items, DAG links, governance links, and time entries."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "e5a9c3f7b1d2"
down_revision = "d4f8a2c6e1b9"
branch_labels = None
depends_on = None


def _idx_names(inspector, table_name: str) -> set[str]:
    names = {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}
    names.update(uc["name"] for uc in inspector.get_unique_constraints(table_name) if uc.get("name"))
    return names


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "projects" not in existing:
        op.create_table(
            "projects",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("shared_ecosystem_ids", sa.JSON(), nullable=True),
            sa.Column("domain_id", sa.Uuid(), sa.ForeignKey("domains.id", ondelete="SET NULL"), nullable=True),
            sa.Column("project_key", sa.String(16), nullable=False),
            sa.Column("next_item_seq", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("status", sa.String(24), nullable=False, server_default="active"),
            sa.Column("visibility", sa.String(20), nullable=False, server_default="ecosystem"),
            sa.Column("lead_member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_by_member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("swimlane_mode", sa.String(20), nullable=False, server_default="epic"),
            sa.Column("status_columns", sa.JSON(), nullable=False),
            sa.Column("custom_field_defs", sa.JSON(), nullable=False),
            sa.Column("start_at", sa.DateTime(), nullable=True),
            sa.Column("target_end_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("ecosystem_id", "project_key", name="uq_projects_eco_key"),
        )
        inspector = sa.inspect(bind)
    if "ix_projects_eco_status" not in _idx_names(inspector, "projects"):
        op.create_index("ix_projects_eco_status", "projects", ["ecosystem_id", "status"])

    if "project_iterations" not in existing:
        op.create_table(
            "project_iterations",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("goal", sa.Text(), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="planned"),
            sa.Column("start_at", sa.DateTime(), nullable=True),
            sa.Column("end_at", sa.DateTime(), nullable=True),
            sa.Column("capacity_hours", sa.Float(), nullable=True),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        inspector = sa.inspect(bind)
    if "ix_project_iterations_proj_status" not in _idx_names(inspector, "project_iterations"):
        op.create_index("ix_project_iterations_proj_status", "project_iterations", ["project_id", "status"])

    if "work_items" not in existing:
        op.create_table(
            "work_items",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("business_id", sa.String(32), nullable=False),
            sa.Column("item_type", sa.String(20), nullable=False, server_default="task"),
            sa.Column("parent_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="SET NULL"), nullable=True),
            sa.Column("domain_id", sa.Uuid(), sa.ForeignKey("domains.id", ondelete="SET NULL"), nullable=True),
            sa.Column("iteration_id", sa.Uuid(), sa.ForeignKey("project_iterations.id", ondelete="SET NULL"), nullable=True),
            sa.Column("title", sa.String(300), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("acceptance_criteria", sa.JSON(), nullable=False),
            sa.Column("status_key", sa.String(60), nullable=False, server_default="backlog"),
            sa.Column("status_category", sa.String(20), nullable=False, server_default="proposed"),
            sa.Column("priority", sa.String(16), nullable=False, server_default="medium"),
            sa.Column("sort_order", sa.Float(), nullable=False, server_default="1000"),
            sa.Column("assignee_member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("reporter_member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("tags", sa.JSON(), nullable=False),
            sa.Column("custom_fields", sa.JSON(), nullable=False),
            sa.Column("start_at", sa.DateTime(), nullable=True),
            sa.Column("due_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("story_points", sa.Float(), nullable=True),
            sa.Column("estimated_hours", sa.Float(), nullable=True),
            sa.Column("logged_hours", sa.Float(), nullable=False, server_default="0"),
            sa.Column("remaining_hours", sa.Float(), nullable=True),
            sa.Column("archived_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("ecosystem_id", "business_id", name="uq_work_items_eco_business_id"),
        )
        inspector = sa.inspect(bind)
    wi_idx = _idx_names(inspector, "work_items")
    if "ix_work_items_board" not in wi_idx:
        op.create_index("ix_work_items_board", "work_items", ["project_id", "status_key", "sort_order"])
    if "ix_work_items_eco_assignee" not in wi_idx:
        op.create_index("ix_work_items_eco_assignee", "work_items", ["ecosystem_id", "assignee_member_id", "status_category"])
    if "ix_work_items_eco_due" not in wi_idx:
        op.create_index("ix_work_items_eco_due", "work_items", ["ecosystem_id", "due_at"])

    if "work_item_links" not in existing:
        op.create_table(
            "work_item_links",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("source_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False),
            sa.Column("target_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False),
            sa.Column("link_type", sa.String(24), nullable=False),
            sa.Column("note", sa.String(300), nullable=True),
            sa.Column("created_by_member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("source_item_id", "target_item_id", "link_type", name="uq_work_item_links_edge"),
            sa.CheckConstraint("source_item_id != target_item_id", name="ck_work_item_links_no_self"),
        )
        inspector = sa.inspect(bind)

    if "project_governance_links" not in existing:
        op.create_table(
            "project_governance_links",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("work_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="CASCADE"), nullable=True),
            sa.Column("target_kind", sa.String(32), nullable=False),
            sa.Column("target_id", sa.Uuid(), nullable=False),
            sa.Column("relation_type", sa.String(32), nullable=False, server_default="relates_to"),
            sa.Column("note", sa.String(300), nullable=True),
            sa.Column("created_by_member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        inspector = sa.inspect(bind)
    pgl_idx = _idx_names(inspector, "project_governance_links")
    if "ix_proj_gov_links_target" not in pgl_idx:
        op.create_index("ix_proj_gov_links_target", "project_governance_links", ["target_kind", "target_id"])
    if "ix_proj_gov_links_item" not in pgl_idx:
        op.create_index("ix_proj_gov_links_item", "project_governance_links", ["work_item_id", "target_kind"])

    if "work_item_time_entries" not in existing:
        op.create_table(
            "work_item_time_entries",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("work_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False),
            sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("member_id", sa.Uuid(), sa.ForeignKey("members.id", ondelete="SET NULL"), nullable=True),
            sa.Column("hours", sa.Float(), nullable=False),
            sa.Column("remaining_hours_after", sa.Float(), nullable=True),
            sa.Column("note", sa.String(500), nullable=True),
            sa.Column("logged_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for table in (
        "work_item_time_entries",
        "project_governance_links",
        "work_item_links",
        "work_items",
        "project_iterations",
        "projects",
    ):
        if table in existing:
            op.drop_table(table)
