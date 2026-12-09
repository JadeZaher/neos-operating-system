"""RFC 7282 Rough Consensus, counter-options (ProposalAlternative), structured templates, and remote-equitable temperature polls."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import Boolean, ForeignKey, Index, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin


class ProposalAlternative(TimestampMixin, Base):
    __tablename__ = "proposal_alternatives"
    __table_args__ = (
        Index("ix_proposal_alternatives_eco_proposal", "ecosystem_id", "proposal_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    proposal_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("proposals.id"), nullable=False)
    author_member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    proposed_change: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")


class ProposalTemplate(TimestampMixin, Base):
    __tablename__ = "proposal_templates"
    __table_args__ = (
        UniqueConstraint("ecosystem_id", "slug", name="uq_proposal_template_eco_slug"),
        Index("ix_proposal_templates_eco_active", "ecosystem_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    proposal_type: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    fields: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class ProposalTemperaturePoll(TimestampMixin, Base):
    __tablename__ = "proposal_temperature_polls"
    __table_args__ = (
        UniqueConstraint("proposal_id", "member_id", name="uq_temp_poll_proposal_member"),
        Index("ix_proposal_temperature_polls_eco_proposal", "ecosystem_id", "proposal_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    proposal_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("proposals.id"), nullable=False)
    member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    signal: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
