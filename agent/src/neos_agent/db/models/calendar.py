"""Governance calendar events, RSVPs, external iCal feed tokens, event alerts, and automation rules."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin, naive_utc_now


class GovernanceEvent(TimestampMixin, Base):
    __tablename__ = "governance_events"
    __table_args__ = (
        Index("ix_governance_events_eco_start", "ecosystem_id", "start_at"),
        Index("ix_governance_events_join", "ecosystem_id", "is_join_event", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    domain_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("domains.id"), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False, default="community_call")
    start_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    timezone: Mapped[str] = mapped_column(String(80), nullable=False, default="UTC")
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    meeting_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    visibility: Mapped[str] = mapped_column(String(20), nullable=False, default="ecosystem")
    is_join_event: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    join_stage: Mapped[str] = mapped_column(String(20), nullable=False, default="optional")
    linked_record_kind: Mapped[str | None] = mapped_column(String(30), nullable=True)
    linked_record_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), nullable=True)
    created_by_member_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("members.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="scheduled")


class EventRsvp(TimestampMixin, Base):
    __tablename__ = "event_rsvps"
    __table_args__ = (
        UniqueConstraint("event_id", "user_id", name="uq_event_rsvp_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("governance_events.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False, index=True)
    member_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("members.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="going")
    reminder_minutes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


GovernanceEventRsvp = EventRsvp


class CalendarFeedToken(Base):
    __tablename__ = "calendar_feed_tokens"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="Personal calendar feed")
    include_commitments: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    include_events: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    ecosystem_ids: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=naive_utc_now, server_default=func.now(), nullable=False)


class EventAlert(TimestampMixin, Base):
    __tablename__ = "event_alerts"
    __table_args__ = (
        Index("ix_event_alerts_user_status", "user_id", "status", "fire_at"),
        UniqueConstraint("user_id", "source_kind", "source_id", "remind_before_minutes", name="uq_event_alert_target"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    ecosystem_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=True)
    source_kind: Mapped[str] = mapped_column(String(30), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(GUID(), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    remind_before_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    channels: Mapped[list] = mapped_column(JSON, nullable=False, default=lambda: ["in_app"])
    fire_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    fired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")


class AutomationRule(TimestampMixin, Base):
    __tablename__ = "automation_rules"
    __table_args__ = (
        Index("ix_automation_rules_owner", "owner_user_id", "enabled"),
        Index("ix_automation_rules_eco", "ecosystem_id", "enabled"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    ecosystem_id: Mapped[uuid.UUID | None] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=True)
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default="personal")
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    trigger_type: Mapped[str] = mapped_column(String(40), nullable=False)
    trigger_config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    action_type: Mapped[str] = mapped_column(String(40), nullable=False)
    action_config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    trigger_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
