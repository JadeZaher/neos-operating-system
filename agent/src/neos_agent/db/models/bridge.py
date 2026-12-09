"""Bridge Rooms integration models: ecosystem links, zero-PII member pairing, draft confirmations, durable notice outbox, and key-bound onboarding handoffs."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin


class EcosystemBridgeLink(TimestampMixin, Base):
    __tablename__ = "ecosystem_bridge_links"
    __table_args__ = (
        Index("ix_ecosystem_bridge_links_ecosystem_id", "ecosystem_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    bridge_api_url: Mapped[str] = mapped_column(String(500), nullable=False)
    inbound_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    outbound_signing_secret: Mapped[str] = mapped_column(Text, nullable=False)
    notice_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    key_custody_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="direct_only")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by_member_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("members.id"), nullable=True
    )


class MemberBridgeLink(TimestampMixin, Base):
    __tablename__ = "member_bridge_links"
    __table_args__ = (
        Index("ix_member_bridge_links_eco_member", "ecosystem_id", "member_id"),
        Index("ix_member_bridge_links_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    room_actor_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, unique=True)
    pair_code_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    pair_code_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    allow_room_drafts_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    bridge_room_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    encrypted_bridge_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class BridgeDraftConfirmation(TimestampMixin, Base):
    __tablename__ = "bridge_draft_confirmations"
    __table_args__ = (
        Index("ix_bridge_draft_confirmations_user_status", "user_id", "status"),
        Index("ix_bridge_draft_confirmations_eco_id", "ecosystem_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    auth_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("auth_sessions.id"), nullable=True
    )
    room_id: Mapped[str] = mapped_column(String(200), nullable=False)
    thread_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    action_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    draft_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    executed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    bridge_response_ref: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class BridgeNoticeOutbox(TimestampMixin, Base):
    __tablename__ = "bridge_notice_outbox"
    __table_args__ = (
        Index("ix_bridge_notice_outbox_state_due", "state", "due_at"),
        Index("ix_bridge_notice_outbox_eco_id", "ecosystem_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    bridge_link_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("ecosystem_bridge_links.id"), nullable=False
    )
    event_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)


class BridgeOnboardingHandoff(TimestampMixin, Base):
    __tablename__ = "bridge_onboarding_handoffs"
    __table_args__ = (
        Index("ix_bridge_onboarding_handoffs_eco_id", "ecosystem_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    room_id: Mapped[str] = mapped_column(String(200), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    bound_pubkey_thumbprint: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    pin_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    expected_did: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    recommended_domain_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("domains.id"), nullable=True
    )
    recommended_team_id: Mapped[Optional[uuid.UUID]] = mapped_column(GUID(), nullable=True)
    starter_draft_payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    human_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    claimed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("users.id"), nullable=True
    )
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
