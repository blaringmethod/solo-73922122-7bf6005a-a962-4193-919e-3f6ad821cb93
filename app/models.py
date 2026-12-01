"""ORM models.

The current state of each foot is stored on the ``Foot`` row (latest record),
while ``HeightRecord``/``TighteningRecord`` keep the audit trail.  Shim sheets
are snapshots: they store labels, stacks and usage so later edits to the stand
do not rewrite history.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ShimType(Base):
    __tablename__ = "shim_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    thickness_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    total_pieces: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Foot(Base):
    __tablename__ = "feet"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    unshimmed_height_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    tightened: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # List of shim-type ids, one entry per physically installed piece.
    actual_stack: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    height_records: Mapped[list["HeightRecord"]] = relationship(
        back_populates="foot", cascade="all, delete-orphan"
    )
    tightening_records: Mapped[list["TighteningRecord"]] = relationship(
        back_populates="foot", cascade="all, delete-orphan"
    )


class HeightRecord(Base):
    __tablename__ = "height_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    foot_id: Mapped[int] = mapped_column(
        ForeignKey("feet.id", ondelete="CASCADE"), nullable=False, index=True
    )
    height_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    foot: Mapped[Foot] = relationship(back_populates="height_records")


class TighteningRecord(Base):
    __tablename__ = "tightening_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    foot_id: Mapped[int] = mapped_column(
        ForeignKey("feet.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tightened: Mapped[bool] = mapped_column(Boolean, nullable=False)
    actual_stack: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    foot: Mapped[Foot] = relationship(back_populates="tightening_records")


class ShimSheet(Base):
    __tablename__ = "shim_sheets"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    feasible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    target_height_dmm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rework_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_pieces: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    candidate_heights_dmm: Mapped[list[int]] = mapped_column(JSON, default=list)
    # Snapshot of the shim catalogue: [{id,label,thickness_dmm,total_pieces}]
    shim_types: Mapped[list[dict]] = mapped_column(JSON, default=list)
    # {"<shim_type_id>": count}
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    kept_usage: Mapped[dict] = mapped_column(JSON, default=dict)
    new_usage: Mapped[dict] = mapped_column(JSON, default=dict)
    # Snapshot of every foot's state at issue time: [{...}]
    foot_states: Mapped[list[dict]] = mapped_column(JSON, default=list)

    lines: Mapped[list["SheetLine"]] = relationship(
        back_populates="sheet",
        cascade="all, delete-orphan",
        order_by="SheetLine.id",
    )


class SheetLine(Base):
    __tablename__ = "sheet_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    sheet_id: Mapped[int] = mapped_column(
        ForeignKey("shim_sheets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    foot_id: Mapped[int | None] = mapped_column(
        ForeignKey("feet.id", ondelete="SET NULL"), nullable=True
    )
    foot_label: Mapped[str] = mapped_column(String(50), nullable=False)
    tightened: Mapped[bool] = mapped_column(Boolean, nullable=False)
    actual_stack: Mapped[list[int]] = mapped_column(JSON, default=list)
    required_add_dmm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stack: Mapped[list[int]] = mapped_column(JSON, default=list)
    rework: Mapped[bool] = mapped_column(Boolean, nullable=False)

    sheet: Mapped[ShimSheet] = relationship(back_populates="lines")
