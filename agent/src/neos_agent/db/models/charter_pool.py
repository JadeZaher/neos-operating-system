"""Generalized multi-ecosystem 9-section Circle Charter & Pool models."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ._base import Base, GUID, TimestampMixin


class CircleCharter(TimestampMixin, Base):
    __tablename__ = "circle_charters"
    __table_args__ = (
        Index("ix_circle_charters_eco_status", "ecosystem_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    domain_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("domains.id"), nullable=True
    )
    author_member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pool_draft")
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    sections: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    required_badges: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    joining_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    completeness: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    locked_by_member_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("members.id"), nullable=True
    )


class CircleCharterMember(TimestampMixin, Base):
    __tablename__ = "circle_charter_members"
    __table_args__ = (
        UniqueConstraint("charter_id", "member_id", name="uq_charter_member"),
        Index("ix_circle_charter_members_charter_id", "charter_id"),
        Index("ix_circle_charter_members_member_id", "member_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    charter_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("circle_charters.id", ondelete="CASCADE"), nullable=False
    )
    member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False, default="member")


class CircleCharterSolutionMark(TimestampMixin, Base):
    __tablename__ = "circle_charter_solution_marks"
    __table_args__ = (
        UniqueConstraint("charter_id", "member_id", "solution_key", name="uq_charter_sol_mark"),
        Index("ix_circle_charter_solution_marks_charter_id", "charter_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    charter_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("circle_charters.id", ondelete="CASCADE"), nullable=False
    )
    member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    solution_key: Mapped[str] = mapped_column(String(120), nullable=False)


class CircleCharterPetition(TimestampMixin, Base):
    __tablename__ = "circle_charter_petitions"
    __table_args__ = (
        Index("ix_circle_charter_petitions_eco_target", "ecosystem_id", "target_charter_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(GUID(), primary_key=True, default=uuid.uuid4)
    ecosystem_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("ecosystems.id"), nullable=False)
    target_charter_id: Mapped[uuid.UUID] = mapped_column(
        GUID(), ForeignKey("circle_charters.id", ondelete="CASCADE"), nullable=False
    )
    petitioner_member_id: Mapped[uuid.UUID] = mapped_column(GUID(), ForeignKey("members.id"), nullable=False)
    source_charter_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("circle_charters.id"), nullable=True
    )
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    reviewed_by_member_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        GUID(), ForeignKey("members.id"), nullable=True
    )
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
