"""Pydantic request/response schemas (public API, /docs friendly)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Dmm = Annotated[int, Field(description="尺寸，单位十分之一毫米（0.1 mm）")]


class UtcTimestampModel(BaseModel):
    """SQLite round-trips datetimes without tzinfo; present them as UTC."""

    @model_validator(mode="after")
    def _normalise_timestamps(self):
        for name in ("created_at", "updated_at", "recorded_at"):
            value = getattr(self, name, None)
            if isinstance(value, datetime) and value.tzinfo is None:
                setattr(self, name, value.replace(tzinfo=timezone.utc))
        return self


# ---------------------------------------------------------------- shim types


class ShimTypeCreate(BaseModel):
    label: Annotated[str, Field(min_length=1, max_length=50)]
    thickness_dmm: Annotated[Dmm, Field(gt=0, le=10000)]
    total_pieces: Annotated[int, Field(ge=0, le=10000)]


class ShimTypeUpdate(BaseModel):
    label: Annotated[str | None, Field(min_length=1, max_length=50)] = None
    thickness_dmm: Annotated[Dmm | None, Field(gt=0, le=10000)] = None
    total_pieces: Annotated[int | None, Field(ge=0, le=10000)] = None


class ShimTypeOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    thickness_dmm: int
    total_pieces: int
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------- feet


class FootCreate(BaseModel):
    label: Annotated[str, Field(min_length=1, max_length=50)]
    unshimmed_height_dmm: Annotated[Dmm, Field(ge=0, le=100000)]


class HeightCorrection(BaseModel):
    unshimmed_height_dmm: Annotated[Dmm, Field(ge=0, le=100000)]


class TighteningUpdate(BaseModel):
    tightened: bool = True
    actual_stack: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_stack(self):
        if len(self.actual_stack) > 2:
            raise ValueError("每脚实际叠法最多两片")
        if any(piece <= 0 for piece in self.actual_stack):
            raise ValueError("垫片型号 id 必须为正整数")
        return self


class FootOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    unshimmed_height_dmm: int
    tightened: bool
    actual_stack: list[int]
    created_at: datetime
    updated_at: datetime


class HeightRecordOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    height_dmm: int
    recorded_at: datetime


class TighteningRecordOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tightened: bool
    actual_stack: list[int]
    recorded_at: datetime


class FootDetailOut(FootOut):
    height_records: list[HeightRecordOut]
    tightening_records: list[TighteningRecordOut]


# ------------------------------------------------------------------ sheets


class StackPieceOut(BaseModel):
    shim_type_id: int
    label: str
    thickness_dmm: int


class SheetLineOut(BaseModel):
    id: int
    foot_id: int | None
    foot_label: str
    tightened: bool
    actual_stack: list[int]
    required_add_dmm: int | None
    stack: list[int]
    stack_detail: list[StackPieceOut]
    rework: bool


class ShimSheetOut(UtcTimestampModel):
    id: int
    created_at: datetime
    feasible: bool
    reason: str | None
    target_height_dmm: int | None
    rework_count: int
    rework_feet: list[str]
    total_pieces: int
    candidate_heights_dmm: list[int]
    shim_types: list[dict]
    usage: dict[str, int]
    kept_usage: dict[str, int]
    new_usage: dict[str, int]
    foot_states: list[dict]
    lines: list[SheetLineOut]


class SheetSummaryOut(UtcTimestampModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    feasible: bool
    reason: str | None
    target_height_dmm: int | None
    rework_count: int
    total_pieces: int


class DeletedOut(BaseModel):
    deleted: bool = True
