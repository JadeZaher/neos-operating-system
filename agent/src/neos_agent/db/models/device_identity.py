"""Progressive device-bound identity models: Tier -1 guest journeys, Tier 0 multi-key device lineage, Tier 1+ external identity links, and DB-backed ticket replay nonces."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin


class DeviceGuestJourney(TimestampMixin, Base):
    __tablename__ = "device_guest_journeys"
    __table_args__ = (
        Index("ix_device_guest_journeys_eco_id", "ecosystem_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    pubkey_did: Mapped[str] = mapped_column(String(500), nullable=False, unique=True, index=True)
    ecosystem_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("ecosystems.id"), nullable=True
    )
    micro_actions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    claimed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("users.id"), nullable=True
    )
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class UserDeviceKey(TimestampMixin, Base):
    __tablename__ = "user_device_keys"
    __table_args__ = (
        Index("ix_user_device_keys_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    key_did: Mapped[str] = mapped_column(String(500), nullable=False, unique=True, index=True)
    key_alg: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="Primary device")
    is_non_extractable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    prev_key_digest: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    linkage_signature: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class UserExternalIdentity(TimestampMixin, Base):
    __tablename__ = "user_external_identities"
    __table_args__ = (
        UniqueConstraint("provider", "issuer", "subject", name="uq_user_ext_identity_iss_sub"),
        Index("ix_user_external_identities_user_id", "user_id"),
        Index("ix_user_external_identities_correlation_id", "correlation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("users.id"), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    issuer: Mapped[str] = mapped_column(String(500), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    correlation_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    verified_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    metadata_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    linked_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ExternalTicketNonce(TimestampMixin, Base):
    __tablename__ = "external_ticket_nonces"
    __table_args__ = (
        UniqueConstraint("provider", "nonce", name="uq_ext_ticket_nonce"),
        Index("ix_external_ticket_nonces_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
