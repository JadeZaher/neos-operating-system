"""Opt-in AZOA agreement enforcement models: ecosystem config, member opt-in preferences, agreement bindings, transactional outbox, and active revocable effects."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin


class AzoaEcosystemConfig(TimestampMixin, Base):
    __tablename__ = "azoa_ecosystem_configs"

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("ecosystems.id"), nullable=False, unique=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    azoa_base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    azoa_tenant_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    azoa_api_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    azoa_oidc_client_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    require_steward_stepup: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class AzoaMemberPreference(TimestampMixin, Base):
    __tablename__ = "azoa_member_preferences"
    __table_args__ = (
        UniqueConstraint("ecosystem_id", "member_id", name="uq_azoa_member_pref"),
        Index("ix_azoa_member_preferences_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    enforcement_opt_in_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AzoaAgreementBinding(TimestampMixin, Base):
    __tablename__ = "azoa_agreement_bindings"
    __table_args__ = (
        Index("ix_azoa_agreement_bindings_eco_agreement", "ecosystem_id", "agreement_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    proposal_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("proposals.id"), nullable=True
    )
    agreement_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("agreements.id"), nullable=True
    )
    min_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0")
    binding_type: Mapped[str] = mapped_column(String(64), nullable=False)
    config_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    revoke_on: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    require_stepup: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class AzoaEnforcementOutbox(TimestampMixin, Base):
    __tablename__ = "azoa_enforcement_outbox"
    __table_args__ = (
        Index("ix_azoa_enforcement_outbox_eco_state", "ecosystem_id", "state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    binding_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("azoa_agreement_bindings.id"), nullable=True
    )
    member_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("members.id"), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    stepup_envelope_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    azoa_receipt_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class AzoaActiveEffect(TimestampMixin, Base):
    __tablename__ = "azoa_active_effects"
    __table_args__ = (
        Index("ix_azoa_active_effects_eco_member", "ecosystem_id", "member_id"),
        Index("ix_azoa_active_effects_agreement", "agreement_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    agreement_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("agreements.id"), nullable=True
    )
    agreement_version: Mapped[str] = mapped_column(String(32), nullable=False)
    binding_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("azoa_agreement_bindings.id"), nullable=True
    )
    member_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("members.id"), nullable=True
    )
    effect_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    external_resource_id: Mapped[str] = mapped_column(String(255), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
