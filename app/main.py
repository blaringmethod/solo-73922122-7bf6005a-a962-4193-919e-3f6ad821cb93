"""FastAPI service: shim allocation for exhibition-stand feet.

Run via Docker Compose (see docker-compose.yml) or locally:

    uvicorn app.main:app --reload
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from . import solver
from .db import get_db, init_db
from .models import (
    Foot,
    HeightRecord,
    SheetLine,
    ShimSheet,
    ShimType,
    TighteningRecord,
    utcnow,
)
from .schemas import (
    DeletedOut,
    FootCreate,
    FootDetailOut,
    FootOut,
    HeightCorrection,
    HeightRecordOut,
    SheetLineOut,
    SheetSummaryOut,
    ShimSheetOut,
    ShimTypeCreate,
    ShimTypeOut,
    ShimTypeUpdate,
    StackPieceOut,
    TighteningRecordOut,
    TighteningUpdate,
)

MAX_SHIM_TYPES = 4


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="展台调平配垫服务",
    summary="为展台板脚配垫：少返工、少用片；保留实装记录。",
    description=(
        "尺寸一律以**十分之一毫米**（0.1 mm）为单位。\n\n"
        "典型流程：\n"
        "1. 登记 2～6 个板脚的未垫高度（`POST /feet`）\n"
        "2. 登记至多 4 种垫片及其总片数（`POST /shim-types`）\n"
        "3. 需要时登记已拧紧的脚与实际叠法（`POST /feet/{id}/tightening`）\n"
        "4. 开配垫单（`POST /sheets`）——每脚最多两片，垫后同高，"
        "各厚度用量不超过总片数；先少返工，再少用片\n"
        "5. 发现未垫高度记错时更正（`POST /feet/{id}/height-correction`），"
        "再开单即可得到返工单\n\n"
        "开单只生成建议，不会改动实装记录；无解时也照常留单并说明原因。"
    ),
    lifespan=lifespan,
)


# ------------------------------------------------------------------ helpers


@app.get("/health", tags=["运维"])
def health():
    """存活探针。"""
    return {"status": "ok"}


def _get_or_404(db: Session, model, obj_id: int, what: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{what} {obj_id} 不存在")
    return obj


def _check_labels_free(db: Session, label: str, exclude_id: int | None = None) -> None:
    stmt = select(ShimType).where(ShimType.label == label)
    existing = db.scalar(stmt)
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(status_code=409, detail=f"垫片型号名称 {label!r} 已存在")


def _check_thickness_free(
    db: Session, thickness: int, exclude_id: int | None = None
) -> None:
    existing = db.scalar(
        select(ShimType).where(ShimType.thickness_dmm == thickness)
    )
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(
            status_code=409,
            detail=f"厚度 {thickness}（十分之一毫米）已登记为 {existing.label!r}",
        )


def _check_foot_labels_free(db: Session, label: str) -> None:
    if db.scalar(select(Foot).where(Foot.label == label)) is not None:
        raise HTTPException(status_code=409, detail=f"板脚名称 {label!r} 已存在")


def _validate_stack_ids(db: Session, stack: list[int]) -> None:
    if not stack:
        return
    ids = set(stack)
    found = set(db.scalars(select(ShimType.id).where(ShimType.id.in_(ids))))
    missing = sorted(ids - found)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"实际叠法引用了不存在的垫片型号 id: {missing}",
        )


def _foot_spec(foot: Foot) -> solver.FootSpec:
    return solver.FootSpec(
        id=foot.id,
        label=foot.label,
        unshimmed_height_dmm=foot.unshimmed_height_dmm,
        tightened=foot.tightened,
        actual_stack=tuple(sorted(foot.actual_stack or [])),
    )


def _shim_specs(db: Session) -> tuple[solver.ShimTypeSpec, ...]:
    shims = db.scalars(select(ShimType).order_by(ShimType.id)).all()
    return tuple(
        solver.ShimTypeSpec(
            id=s.id,
            label=s.label,
            thickness_dmm=s.thickness_dmm,
            total_pieces=s.total_pieces,
        )
        for s in shims
    )


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _decorate_sheet(sheet: ShimSheet) -> dict:
    """Turn a stored sheet into the response dict with per-line detail."""
    types = {int(t["id"]): t for t in sheet.shim_types}
    lines = []
    rework_feet = []
    for line in sheet.lines:
        detail = [
            StackPieceOut(
                shim_type_id=type_id,
                label=types.get(type_id, {}).get("label", f"#{type_id}"),
                thickness_dmm=types.get(type_id, {}).get("thickness_dmm", 0),
            )
            for type_id in line.stack
        ]
        if line.rework:
            rework_feet.append(line.foot_label)
        lines.append(SheetLineOut(
            id=line.id,
            foot_id=line.foot_id,
            foot_label=line.foot_label,
            tightened=line.tightened,
            actual_stack=list(line.actual_stack or []),
            required_add_dmm=line.required_add_dmm,
            stack=list(line.stack or []),
            stack_detail=detail,
            rework=line.rework,
        ))
    return {
        "id": sheet.id,
        "created_at": _as_utc(sheet.created_at),
        "feasible": sheet.feasible,
        "reason": sheet.reason,
        "target_height_dmm": sheet.target_height_dmm,
        "rework_count": sheet.rework_count,
        "rework_feet": rework_feet,
        "total_pieces": sheet.total_pieces,
        "candidate_heights_dmm": list(sheet.candidate_heights_dmm or []),
        "shim_types": list(sheet.shim_types or []),
        "usage": dict(sheet.usage or {}),
        "kept_usage": dict(sheet.kept_usage or {}),
        "new_usage": dict(sheet.new_usage or {}),
        "foot_states": list(sheet.foot_states or []),
        "lines": [line.model_dump() for line in lines],
    }


def _load_sheet(db: Session, sheet_id: int) -> dict:
    sheet = db.scalar(
        select(ShimSheet)
        .where(ShimSheet.id == sheet_id)
        .options(selectinload(ShimSheet.lines))
    )
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"配垫单 {sheet_id} 不存在")
    return _decorate_sheet(sheet)


# --------------------------------------------------------------- shim types


@app.post(
    "/shim-types",
    response_model=ShimTypeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["垫片"],
)
def create_shim_type(payload: ShimTypeCreate, db: Session = Depends(get_db)):
    """登记一种垫片。至多 4 种。"""
    existing_count = db.scalar(select(func.count()).select_from(ShimType)) or 0
    if existing_count >= MAX_SHIM_TYPES:
        raise HTTPException(
            status_code=409, detail=f"垫片型号至多 {MAX_SHIM_TYPES} 种"
        )
    _check_labels_free(db, payload.label)
    _check_thickness_free(db, payload.thickness_dmm)
    shim = ShimType(
        label=payload.label,
        thickness_dmm=payload.thickness_dmm,
        total_pieces=payload.total_pieces,
    )
    db.add(shim)
    db.commit()
    db.refresh(shim)
    return shim


@app.get("/shim-types", response_model=list[ShimTypeOut], tags=["垫片"])
def list_shim_types(db: Session = Depends(get_db)):
    """列出全部垫片型号。"""
    return db.scalars(select(ShimType).order_by(ShimType.id)).all()


@app.patch("/shim-types/{shim_id}", response_model=ShimTypeOut, tags=["垫片"])
def update_shim_type(
    shim_id: int, payload: ShimTypeUpdate, db: Session = Depends(get_db)
):
    """更正垫片厚度或总片数。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    if payload.label is not None:
        _check_labels_free(db, payload.label, exclude_id=shim.id)
        shim.label = payload.label
    if payload.thickness_dmm is not None:
        _check_thickness_free(db, payload.thickness_dmm, exclude_id=shim.id)
        shim.thickness_dmm = payload.thickness_dmm
    if payload.total_pieces is not None:
        shim.total_pieces = payload.total_pieces
    db.commit()
    db.refresh(shim)
    return shim


@app.delete(
    "/shim-types/{shim_id}",
    response_model=DeletedOut,
    tags=["垫片"],
)
def delete_shim_type(shim_id: int, db: Session = Depends(get_db)):
    """删除一种垫片（其历史单据快照不受影响）。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    db.delete(shim)
    db.commit()
    return DeletedOut()


# --------------------------------------------------------------------- feet


@app.post(
    "/feet",
    response_model=FootOut,
    status_code=status.HTTP_201_CREATED,
    tags=["板脚"],
)
def create_foot(payload: FootCreate, db: Session = Depends(get_db)):
    """登记一个板脚及其未垫高度。总脚数 2～6。"""
    foot_count = db.scalar(select(func.count()).select_from(Foot)) or 0
    if foot_count >= 6:
        raise HTTPException(status_code=409, detail="板脚至多 6 个")
    _check_foot_labels_free(db, payload.label)
    foot = Foot(label=payload.label, unshimmed_height_dmm=payload.unshimmed_height_dmm)
    db.add(foot)
    db.flush()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.get("/feet", response_model=list[FootOut], tags=["板脚"])
def list_feet(db: Session = Depends(get_db)):
    """列出全部板脚的最新状态。"""
    return db.scalars(select(Foot).order_by(Foot.id)).all()


@app.get("/feet/{foot_id}", response_model=FootDetailOut, tags=["板脚"])
def get_foot(foot_id: int, db: Session = Depends(get_db)):
    """查看一个板脚及其高度、紧固历史（最新在前）。"""
    foot = db.scalar(
        select(Foot)
        .where(Foot.id == foot_id)
        .options(
            selectinload(Foot.height_records),
            selectinload(Foot.tightening_records),
        )
    )
    if foot is None:
        raise HTTPException(status_code=404, detail=f"板脚 {foot_id} 不存在")
    foot.height_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    foot.tightening_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    return foot


@app.delete("/feet/{foot_id}", response_model=DeletedOut, tags=["板脚"])
def delete_foot(foot_id: int, db: Session = Depends(get_db)):
    """删除一个板脚（历史单据保留快照）。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    db.delete(foot)
    db.commit()
    return DeletedOut()


@app.post(
    "/feet/{foot_id}/height-correction",
    response_model=FootOut,
    tags=["板脚"],
)
def correct_height(
    foot_id: int, payload: HeightCorrection, db: Session = Depends(get_db)
):
    """更正未垫高度：更新最新状态并追加一条高度记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    foot.unshimmed_height_dmm = payload.unshimmed_height_dmm
    foot.updated_at = utcnow()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.post(
    "/feet/{foot_id}/tightening",
    response_model=FootOut,
    tags=["板脚"],
)
def record_tightening(
    foot_id: int, payload: TighteningUpdate, db: Session = Depends(get_db)
):
    """登记脚已拧紧及实际叠法；也可传 tightened=false 撤销紧固。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    _validate_stack_ids(db, payload.actual_stack)
    if not payload.tightened and payload.actual_stack:
        raise HTTPException(
            status_code=422, detail="未拧紧的脚不应登记实际叠法"
        )
    foot.tightened = payload.tightened
    foot.actual_stack = sorted(payload.actual_stack)
    foot.updated_at = utcnow()
    db.add(
        TighteningRecord(
            foot_id=foot.id,
            tightened=payload.tightened,
            actual_stack=sorted(payload.actual_stack),
        )
    )
    db.commit()
    db.refresh(foot)
    return foot


@app.get(
    "/feet/{foot_id}/records",
    tags=["板脚"],
)
def list_records(foot_id: int, db: Session = Depends(get_db)):
    """按时间倒序列出一个脚的更正与紧固记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    heights = db.scalars(
        select(HeightRecord)
        .where(HeightRecord.foot_id == foot.id)
        .order_by(HeightRecord.recorded_at.desc(), HeightRecord.id.desc())
    ).all()
    tightenings = db.scalars(
        select(TighteningRecord)
        .where(TighteningRecord.foot_id == foot.id)
        .order_by(TighteningRecord.recorded_at.desc(), TighteningRecord.id.desc())
    ).all()
    return {
        "foot_id": foot.id,
        "foot_label": foot.label,
        "height_records": [HeightRecordOut.model_validate(r) for r in heights],
        "tightening_records": [
            TighteningRecordOut.model_validate(r) for r in tightenings
        ],
    }


# ------------------------------------------------------------------- sheets


@app.post(
    "/sheets",
    response_model=ShimSheetOut,
    status_code=status.HTTP_201_CREATED,
    tags=["配垫单"],
)
def create_sheet(db: Session = Depends(get_db)):
    """按最新记录开一张配垫单。

    * 每脚至多两片，垫后同高，各厚度用量不超过总片数
    * 目标：先尽量减少返工脚数，再尽量减少垫片总片数
    * 保留原叠法的紧固脚继续占用其已实装垫片
    * 只出建议，不改实装记录；无解时同样保留单据并说明原因

    求解分两段：与库存无关的叠法枚举（prepare）在进程内只缓存一套，
    仅改垫片总片数（补料/减料）时直接复用、按新库存重跑选方案；
    板脚高度、紧固状态、实装叠法或垫片厚度一变，缓存即失效并重算，
    保证每张单都反映当前实况。每次调用都落一张新单（含无解单）。
    """
    feet = db.scalars(select(Foot).order_by(Foot.id)).all()
    shims = _shim_specs(db)

    sheet = ShimSheet(
        feasible=False,
        shim_types=[
            {
                "id": s.id,
                "label": s.label,
                "thickness_dmm": s.thickness_dmm,
                "total_pieces": s.total_pieces,
            }
            for s in shims
        ],
        foot_states=[
            {
                "foot_id": f.id,
                "label": f.label,
                "unshimmed_height_dmm": f.unshimmed_height_dmm,
                "tightened": f.tightened,
                "actual_stack": list(f.actual_stack or []),
            }
            for f in feet
        ],
    )

    reason: str | None = None
    if len(feet) < 2 or len(feet) > 6:
        reason = f"板脚数量须为 2～6 个，当前 {len(feet)} 个"
        candidate_heights: tuple[int, ...] = ()
        outcome: solver.SolveOutcome | None = None
    else:
        try:
            outcome = solver.solve_cached([_foot_spec(f) for f in feet], shims)
        except ValueError as exc:  # malformed stored data should not 500
            outcome = None
            reason = f"数据不完整，无法配垫：{exc}"
        candidate_heights = outcome.candidate_heights_dmm if outcome else ()
        if outcome is not None and outcome.plan is None:
            reason = outcome.reason

    label_by_id = {s.id: s.label for s in shims}
    if outcome is not None and outcome.plan is not None:
        plan = outcome.plan
        sheet.feasible = True
        sheet.target_height_dmm = plan.target_height_dmm
        sheet.rework_count = plan.rework_count
        sheet.total_pieces = plan.total_pieces
        sheet.usage = {label_by_id[k]: v for k, v in plan.usage.items()}
        sheet.kept_usage = {label_by_id[k]: v for k, v in plan.kept_usage.items()}
        sheet.new_usage = {label_by_id[k]: v for k, v in plan.new_usage.items()}
        by_id = {f.id: f for f in feet}
        for foot_plan in plan.feet:
            foot = by_id[foot_plan.foot_id]
            sheet.lines.append(
                SheetLine(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack or []),
                    required_add_dmm=foot_plan.required_add_dmm,
                    stack=list(foot_plan.stack),
                    rework=foot_plan.rework,
                )
            )
    else:
        sheet.feasible = False
        sheet.rework_count = 0
        sheet.total_pieces = 0
        sheet.usage = {}
        sheet.kept_usage = {}
        sheet.new_usage = {}
        # Even with no solution, keep one line per current foot so the
        # tightened/actual records remain visible on the sheet.
        for foot in feet:
            sheet.lines.append(
                SheetLine(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack or []),
                    required_add_dmm=None,  # no suggestion was possible
                    stack=[],
                    rework=False,
                )
            )
    sheet.reason = reason
    sheet.candidate_heights_dmm = list(candidate_heights)
    db.add(sheet)
    db.commit()
    return _load_sheet(db, sheet.id)


@app.get("/sheets", response_model=list[SheetSummaryOut], tags=["配垫单"])
def list_sheets(
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)
):
    """列出配垫单（最新在前）。"""
    return db.scalars(
        select(ShimSheet).order_by(ShimSheet.id.desc()).limit(limit)
    ).all()


@app.get("/sheets/{sheet_id}", response_model=ShimSheetOut, tags=["配垫单"])
def get_sheet(sheet_id: int, db: Session = Depends(get_db)):
    """查看一张配垫单的完整内容。"""
    return _load_sheet(db, sheet_id)
