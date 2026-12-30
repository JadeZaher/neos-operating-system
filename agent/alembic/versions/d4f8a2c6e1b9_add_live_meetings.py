"""Add meeting_sessions, meeting_transcript_segments, and meeting_action_drafts tables."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "d4f8a2c6e1b9"
down_revision = "c9e1a4d7b2f3"
branch_labels = None
depends_on = None


def _idx_names(inspector, table_name: str) -> set[str]:
    names = {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}
    names.update(uc["name"] for uc in inspector.get_unique_constraints(table_name) if uc.get("name"))
    return names


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "meeting_sessions" not in existing_tables:
        op.create_table(
            "meeting_sessions",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column(
                "event_id",
                sa.Uuid(),
                sa.ForeignKey("governance_events.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("livekit_room_name", sa.String(200), nullable=False, unique=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="live"),
            sa.Column("transcript_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("execution_mode", sa.String(20), nullable=False, server_default="tiered"),
            sa.Column("started_by_user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("started_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("ended_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        inspector = sa.inspect(bind)

    ms_idx = _idx_names(inspector, "meeting_sessions")
    if "ix_meeting_sessions_event_status" not in ms_idx:
        op.create_index("ix_meeting_sessions_event_status", "meeting_sessions", ["event_id", "status"])
    if "ix_meeting_sessions_eco_status" not in ms_idx:
        op.create_index("ix_meeting_sessions_eco_status", "meeting_sessions", ["ecosystem_id", "status"])

    if "meeting_transcript_segments" not in existing_tables:
        op.create_table(
            "meeting_transcript_segments",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column(
                "meeting_session_id",
                sa.Uuid(),
                sa.ForeignKey("meeting_sessions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("sequence_num", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("member_id", sa.Uuid(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("speaker_name", sa.String(200), nullable=False),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("started_ms", sa.Integer(), nullable=True),
            sa.Column("ended_ms", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        inspector = sa.inspect(bind)

    seg_idx = _idx_names(inspector, "meeting_transcript_segments")
    if "ix_meeting_segments_session_seq" not in seg_idx:
        op.create_index(
            "ix_meeting_segments_session_seq",
            "meeting_transcript_segments",
            ["meeting_session_id", "sequence_num"],
        )

    if "meeting_action_drafts" not in existing_tables:
        op.create_table(
            "meeting_action_drafts",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column(
                "meeting_session_id",
                sa.Uuid(),
                sa.ForeignKey("meeting_sessions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("ecosystem_id", sa.Uuid(), sa.ForeignKey("ecosystems.id"), nullable=False),
            sa.Column("target_user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("target_member_id", sa.Uuid(), sa.ForeignKey("members.id"), nullable=True),
            sa.Column("tier", sa.String(24), nullable=False, server_default="confirm_required"),
            sa.Column("mcp_tool_name", sa.String(80), nullable=False),
            sa.Column("mcp_arguments", sa.JSON(), nullable=False),
            sa.Column("summary", sa.String(500), nullable=False),
            sa.Column("source_segment_ids", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("result_payload", sa.JSON(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("confirmed_by_user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("executed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        inspector = sa.inspect(bind)

    draft_idx = _idx_names(inspector, "meeting_action_drafts")
    if "ix_meeting_drafts_session_status" not in draft_idx:
        op.create_index("ix_meeting_drafts_session_status", "meeting_action_drafts", ["meeting_session_id", "status"])
    if "ix_meeting_drafts_target_user" not in draft_idx:
        op.create_index("ix_meeting_drafts_target_user", "meeting_action_drafts", ["target_user_id", "status"])


def downgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    for table in ("meeting_action_drafts", "meeting_transcript_segments", "meeting_sessions"):
        if table in existing_tables:
            op.drop_table(table)
