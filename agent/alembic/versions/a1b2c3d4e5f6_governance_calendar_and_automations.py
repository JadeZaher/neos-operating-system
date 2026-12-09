"""Add governance calendar events, RSVPs, feed tokens, event alerts, and automation rules.

Revision ID: a1b2c3d4e5f6
Revises: c1a9e4b7d2f6
Create Date: 2026-11-19 22:40:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from neos_agent.db.models._base import GUID


revision = "a1b2c3d4e5f6"
down_revision = "c1a9e4b7d2f6"
branch_labels = None
depends_on = None


def _index_names(inspector, table_name: str) -> set[str]:
    names = {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}
    names.update(uc["name"] for uc in inspector.get_unique_constraints(table_name) if uc.get("name"))
    return names


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "governance_events" not in tables:
        op.create_table(
            "governance_events",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("domain_id", GUID(), sa.ForeignKey("domains.id"), nullable=True),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("event_type", sa.String(40), nullable=False, server_default="community_call"),
            sa.Column("start_at", sa.DateTime(), nullable=False),
            sa.Column("end_at", sa.DateTime(), nullable=False),
            sa.Column("timezone", sa.String(80), nullable=False, server_default="UTC"),
            sa.Column("location", sa.String(255), nullable=True),
            sa.Column("meeting_url", sa.String(500), nullable=True),
            sa.Column("visibility", sa.String(20), nullable=False, server_default="ecosystem"),
            sa.Column("is_join_event", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("join_stage", sa.String(20), nullable=False, server_default="optional"),
            sa.Column("linked_record_kind", sa.String(30), nullable=True),
            sa.Column("linked_record_id", GUID(), nullable=True),
            sa.Column("created_by_member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="scheduled"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    inspector = sa.inspect(bind)
    ge_idx = _index_names(inspector, "governance_events")
    if "ix_governance_events_eco_start" not in ge_idx:
        op.create_index("ix_governance_events_eco_start", "governance_events", ["ecosystem_id", "start_at"])
    if "ix_governance_events_join" not in ge_idx:
        op.create_index("ix_governance_events_join", "governance_events", ["ecosystem_id", "is_join_event", "status"])

    if "event_rsvps" not in tables:
        op.create_table(
            "event_rsvps",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("event_id", GUID(), sa.ForeignKey("governance_events.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("member_id", GUID(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="going"),
            sa.Column("reminder_minutes", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("event_id", "user_id", name="uq_event_rsvp_user"),
        )
    inspector = sa.inspect(bind)
    er_idx = _index_names(inspector, "event_rsvps")
    if "ix_event_rsvps_event_id" not in er_idx:
        op.create_index("ix_event_rsvps_event_id", "event_rsvps", ["event_id"])
    if "ix_event_rsvps_user_id" not in er_idx:
        op.create_index("ix_event_rsvps_user_id", "event_rsvps", ["user_id"])

    if "calendar_feed_tokens" not in tables:
        op.create_table(
            "calendar_feed_tokens",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False),
            sa.Column("label", sa.String(120), nullable=False, server_default="Personal calendar feed"),
            sa.Column("include_commitments", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("include_events", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("ecosystem_ids", sa.JSON(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("token_hash", name="uq_calendar_feed_token_hash"),
        )
    inspector = sa.inspect(bind)
    cft_idx = _index_names(inspector, "calendar_feed_tokens")
    if "ix_calendar_feed_tokens_user_id" not in cft_idx:
        op.create_index("ix_calendar_feed_tokens_user_id", "calendar_feed_tokens", ["user_id"])

    if "event_alerts" not in tables:
        op.create_table(
            "event_alerts",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=True),
            sa.Column("source_kind", sa.String(30), nullable=False),
            sa.Column("source_id", GUID(), nullable=False),
            sa.Column("title", sa.String(255), nullable=False),
            sa.Column("remind_before_minutes", sa.Integer(), nullable=False, server_default="60"),
            sa.Column("channels", sa.JSON(), nullable=False, server_default='["in_app"]'),
            sa.Column("fire_at", sa.DateTime(), nullable=False),
            sa.Column("fired_at", sa.DateTime(), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("user_id", "source_kind", "source_id", "remind_before_minutes", name="uq_event_alert_target"),
        )
    inspector = sa.inspect(bind)
    ea_idx = _index_names(inspector, "event_alerts")
    if "ix_event_alerts_user_status" not in ea_idx:
        op.create_index("ix_event_alerts_user_status", "event_alerts", ["user_id", "status", "fire_at"])

    if "automation_rules" not in tables:
        op.create_table(
            "automation_rules",
            sa.Column("id", GUID(), primary_key=True),
            sa.Column("owner_user_id", GUID(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("ecosystem_id", GUID(), sa.ForeignKey("ecosystems.id"), nullable=True),
            sa.Column("scope", sa.String(20), nullable=False, server_default="personal"),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("trigger_type", sa.String(40), nullable=False),
            sa.Column("trigger_config", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("action_type", sa.String(40), nullable=False),
            sa.Column("action_config", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("last_triggered_at", sa.DateTime(), nullable=True),
            sa.Column("trigger_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    inspector = sa.inspect(bind)
    ar_idx = _index_names(inspector, "automation_rules")
    if "ix_automation_rules_owner" not in ar_idx:
        op.create_index("ix_automation_rules_owner", "automation_rules", ["owner_user_id", "enabled"])
    if "ix_automation_rules_eco" not in ar_idx:
        op.create_index("ix_automation_rules_eco", "automation_rules", ["ecosystem_id", "enabled"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for name in ("automation_rules", "event_alerts", "calendar_feed_tokens", "event_rsvps", "governance_events"):
        if name in tables:
            op.drop_table(name)
