"""Live meeting sessions, speaker-attributed transcript segments, and staged MCP action drafts."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin, naive_utc_now


class MeetingSession(TimestampMixin, Base):
    """A live LiveKit governance meeting anchored to a GovernanceEvent."""

    __tablename__ = "meeting_sessions"
    __table_args__ = (
        Index("ix_meeting_sessions_event_status", "event_id", "status"),
        Index("ix_meeting_sessions_eco_status", "ecosystem_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("governance_events.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    livekit_room_name: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="live")  # live | ended
    # Opt-in per-meeting toggle for persisting speaker-attributed transcripts
    transcript_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Tiered execution mode: "tiered" (non-destructive advice/notes auto-log; proposals/consent/agreements/shares require 1-tap confirm)
    execution_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="tiered")
    started_by_user_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("users.id"), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=naive_utc_now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MeetingTranscriptSegment(Base):
    """Immutable speaker-attributed transcript turn linked to a MeetingSession."""

    __tablename__ = "meeting_transcript_segments"
    __table_args__ = (
        Index("ix_meeting_segments_session_seq", "meeting_session_id", "sequence_num"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    meeting_session_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("meeting_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sequence_num: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    user_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("users.id"), nullable=True, index=True)
    member_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("members.id"), nullable=True)
    speaker_name: Mapped[str] = mapped_column(String(200), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    started_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ended_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=naive_utc_now)


class MeetingActionDraft(TimestampMixin, Base):
    """AI-extracted MCP governance action staged for 1-tap speaker confirmation (or auto-executed if tiered-safe)."""

    __tablename__ = "meeting_action_drafts"
    __table_args__ = (
        Index("ix_meeting_drafts_session_status", "meeting_session_id", "status"),
        Index("ix_meeting_drafts_target_user", "target_user_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    meeting_session_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("meeting_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    target_user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    target_member_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("members.id"), nullable=True)
    # Tier classification: "auto_log" (non-destructive advice/notes) | "confirm_required" (proposals, consent, agreements, shares/needs)
    tier: Mapped[str] = mapped_column(String(24), nullable=False, default="confirm_required")
    mcp_tool_name: Mapped[str] = mapped_column(String(80), nullable=False)
    mcp_arguments: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    source_segment_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # pending | executed | dismissed | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    result_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("users.id"), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
