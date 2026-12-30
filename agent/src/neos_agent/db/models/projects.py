"""Ecosystem-shared Projects, dynamic Kanban boards, Azure DevOps work-item graph, and effort tracking."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin, naive_utc_now


def default_status_columns() -> list[dict]:
    """Default Azure DevOps-style Kanban columns mapped to canonical state categories."""
    return [
        {
            "key": "backlog",
            "label": "Backlog",
            "category": "proposed",
            "color_token": "muted",
            "wip_limit": None,
            "sort_order": 10,
            "entry_criteria": "Problem or objective stated",
            "definition_of_done": "Triaged and sized for work",
        },
        {
            "key": "ready",
            "label": "Ready",
            "category": "proposed",
            "color_token": "accent",
            "wip_limit": 8,
            "sort_order": 20,
            "entry_criteria": "Acceptance criteria and domain set",
            "definition_of_done": "Ready to be pulled by a contributor",
        },
        {
            "key": "in_progress",
            "label": "In Progress",
            "category": "in_progress",
            "color_token": "primary",
            "wip_limit": 5,
            "sort_order": 30,
            "entry_criteria": "Assignee assigned",
            "definition_of_done": "Work complete and ready for review",
        },
        {
            "key": "blocked",
            "label": "Blocked",
            "category": "blocked",
            "color_token": "destructive",
            "wip_limit": None,
            "sort_order": 40,
            "entry_criteria": "Blocker link or reason recorded",
            "definition_of_done": "Blocker resolved",
        },
        {
            "key": "review",
            "label": "Review",
            "category": "in_progress",
            "color_token": "warning",
            "wip_limit": 4,
            "sort_order": 50,
            "entry_criteria": "Deliverable linked",
            "definition_of_done": "Peer or steward sign-off complete",
        },
        {
            "key": "done",
            "label": "Done",
            "category": "done",
            "color_token": "success",
            "wip_limit": None,
            "sort_order": 60,
            "entry_criteria": "All acceptance criteria checked",
            "definition_of_done": "Completed and verified",
        },
    ]


class Project(TimestampMixin, Base):
    """Ecosystem-shared project & configurable Kanban board container."""

    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("ecosystem_id", "project_key", name="uq_projects_eco_key"),
        Index("ix_projects_eco_status", "ecosystem_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False, index=True)
    shared_ecosystem_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    domain_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("domains.id", ondelete="SET NULL"), nullable=True, index=True
    )
    project_key: Mapped[str] = mapped_column(String(16), nullable=False)
    next_item_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")  # active|paused|completed|archived
    visibility: Mapped[str] = mapped_column(String(20), nullable=False, default="ecosystem")  # ecosystem|domain|public
    lead_member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True
    )
    created_by_member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True
    )
    swimlane_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="epic")  # none|epic|domain|iteration
    status_columns: Mapped[list] = mapped_column(JSON, nullable=False, default=default_status_columns)
    custom_field_defs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    start_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    target_end_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ProjectIteration(TimestampMixin, Base):
    """Time-boxed iteration / sprint / milestone inside a Project."""

    __tablename__ = "project_iterations"
    __table_args__ = (
        Index("ix_project_iterations_proj_status", "project_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="planned")  # planned|active|completed
    start_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    capacity_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class WorkItem(TimestampMixin, Base):
    """Unified Epic / Feature / Task node with schedule, effort tracking, and dynamic fields."""

    __tablename__ = "work_items"
    __table_args__ = (
        UniqueConstraint("ecosystem_id", "business_id", name="uq_work_items_eco_business_id"),
        Index("ix_work_items_board", "project_id", "status_key", "sort_order"),
        Index("ix_work_items_eco_assignee", "ecosystem_id", "assignee_member_id", "status_category"),
        Index("ix_work_items_eco_due", "ecosystem_id", "due_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False, index=True)
    business_id: Mapped[str] = mapped_column(String(32), nullable=False)
    item_type: Mapped[str] = mapped_column(String(20), nullable=False, default="task")  # epic|feature|task
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    domain_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("domains.id", ondelete="SET NULL"), nullable=True, index=True
    )
    iteration_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("project_iterations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    acceptance_criteria: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status_key: Mapped[str] = mapped_column(String(60), nullable=False, default="backlog")
    status_category: Mapped[str] = mapped_column(String(20), nullable=False, default="proposed")  # proposed|in_progress|blocked|done
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")  # critical|high|medium|low
    sort_order: Mapped[float] = mapped_column(Float, nullable=False, default=1000.0)
    assignee_member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reporter_member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True
    )
    tags: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    custom_fields: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Time, deadlines, and effort tracking
    start_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    story_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    logged_hours: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    remaining_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkItemLink(TimestampMixin, Base):
    """Directed work-item graph edge (blocks, relates_to, duplicates)."""

    __tablename__ = "work_item_links"
    __table_args__ = (
        UniqueConstraint("source_item_id", "target_item_id", "link_type", name="uq_work_item_links_edge"),
        CheckConstraint("source_item_id != target_item_id", name="ck_work_item_links_no_self"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False, index=True)
    source_item_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_item_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    link_type: Mapped[str] = mapped_column(String(24), nullable=False)  # blocks|relates_to|duplicates
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_by_member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True
    )


class ProjectGovernanceLink(TimestampMixin, Base):
    """Polymorphic link connecting Projects/WorkItems to NEOS governance & exchange records."""

    __tablename__ = "project_governance_links"
    __table_args__ = (
        Index("ix_proj_gov_links_target", "target_kind", "target_id"),
        Index("ix_proj_gov_links_item", "work_item_id", "target_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False, index=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    work_item_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("work_items.id", ondelete="CASCADE"), nullable=True, index=True
    )
    target_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    relation_type: Mapped[str] = mapped_column(String(32), nullable=False, default="relates_to")
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_by_member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True
    )


class WorkItemTimeEntry(Base):
    """Immutable contributor effort log entry driving WorkItem.logged_hours."""

    __tablename__ = "work_item_time_entries"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    work_item_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False, index=True)
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        GUID(), ForeignKey("members.id", ondelete="SET NULL"), nullable=True, index=True
    )
    hours: Mapped[float] = mapped_column(Float, nullable=False)
    remaining_hours_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    logged_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=naive_utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=naive_utc_now)
