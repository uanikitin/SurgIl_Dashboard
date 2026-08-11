"""
Service Cycles Router — циклы обслуживания скважины.

Prefix: /api/service-cycles. Tags: ["service-cycles"].

Цикл — один заход на скважину (например, «2024-2025» и «2026»). Внутри цикла
живёт полный набор глав: Наблюдение (точка отсчёта), Заказчик, Адаптация,
Периоды. Блоки привязаны через `params.cycle_id`, отчёты за период —
через `period_report.cycle_id`.

Endpoints:
  GET    /{well_id}/list        — список циклов скважины
  POST   /{well_id}             — создать цикл
  PUT    /{cycle_id}            — обновить цикл
  DELETE /{cycle_id}            — удалить цикл (только если пустой)
  POST   /{cycle_id}/attach     — привязать к циклу блоки, попадающие в его даты
"""
from __future__ import annotations

import logging
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.deps import get_current_admin, get_current_user
from backend.models.customer_report_block import CustomerReportBlock
from backend.models.period_report import PeriodReport
from backend.models.well_service_cycle import WellServiceCycle

router = APIRouter(prefix="/api/service-cycles", tags=["service-cycles"])
log = logging.getLogger(__name__)


class CycleIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    equipment_installed_at: Optional[date] = None
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    comment: Optional[str] = None


class CycleOut(BaseModel):
    id: int
    well_id: int
    title: str
    equipment_installed_at: Optional[date]
    date_from: Optional[date]
    date_to: Optional[date]
    comment: Optional[str]
    blocks_count: int = 0
    period_reports_count: int = 0

    class Config:
        from_attributes = True


def _counts(db: Session, cycle_id: int) -> tuple[int, int]:
    blocks = db.execute(
        text("SELECT count(*) FROM customer_report_block "
             "WHERE (params->>'cycle_id')::int = :cid"),
        {"cid": cycle_id},
    ).scalar() or 0
    reports = db.query(PeriodReport).filter(PeriodReport.cycle_id == cycle_id).count()
    return int(blocks), int(reports)


def _out(db: Session, c: WellServiceCycle) -> CycleOut:
    blocks, reports = _counts(db, c.id)
    return CycleOut(
        id=c.id, well_id=c.well_id, title=c.title,
        equipment_installed_at=c.equipment_installed_at,
        date_from=c.date_from, date_to=c.date_to, comment=c.comment,
        blocks_count=blocks, period_reports_count=reports,
    )


@router.get("/{well_id}/list", response_model=List[CycleOut])
def list_cycles(
    well_id: int,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    rows = (
        db.query(WellServiceCycle)
        .filter(WellServiceCycle.well_id == well_id)
        .order_by(WellServiceCycle.date_from.asc().nullsfirst(), WellServiceCycle.id.asc())
        .all()
    )
    return [_out(db, c) for c in rows]


@router.post("/{well_id}", response_model=CycleOut)
def create_cycle(
    well_id: int,
    body: CycleIn,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_admin),
):
    # Цикл — независимый контейнер исследования в рамках скважины. Циклов
    # может быть сколько угодно, они НЕ закрывают друг друга и могут
    # перекрываться по датам (напр. сравнение 2024 и 2026 внутри одного
    # цикла). Принадлежность блока циклу — явная (params.cycle_id), не по дате.
    c = WellServiceCycle(well_id=well_id, **body.model_dump())
    db.add(c)
    db.commit()
    db.refresh(c)
    return _out(db, c)


@router.put("/{cycle_id}", response_model=CycleOut)
def update_cycle(
    cycle_id: int,
    body: CycleIn,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_admin),
):
    c = db.query(WellServiceCycle).filter(WellServiceCycle.id == cycle_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Цикл не найден")
    for k, v in body.model_dump().items():
        setattr(c, k, v)
    db.commit()
    db.refresh(c)
    return _out(db, c)


@router.delete("/{cycle_id}")
def delete_cycle(
    cycle_id: int,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_admin),
):
    c = db.query(WellServiceCycle).filter(WellServiceCycle.id == cycle_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Цикл не найден")

    blocks, reports = _counts(db, cycle_id)
    if blocks or reports:
        raise HTTPException(
            status_code=400,
            detail=(f"К циклу привязано блоков: {blocks}, отчётов за период: {reports}. "
                    f"Сначала отвяжите их."),
        )

    db.delete(c)
    db.commit()
    return {"ok": True}


@router.post("/{cycle_id}/attach")
def attach_blocks(
    cycle_id: int,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_admin),
):
    """
    Привязать к циклу блоки скважины, попадающие в его даты.

    Нужно для уже накопленных блоков, созданных до появления циклов.
    Берутся только непривязанные (без params.cycle_id) блоки, у которых
    params.date_from попадает в [date_from, date_to] цикла.
    Блоки без дат не трогаем — привязать их автоматически не к чему.
    """
    c = db.query(WellServiceCycle).filter(WellServiceCycle.id == cycle_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Цикл не найден")
    if not c.date_from:
        raise HTTPException(status_code=400, detail="У цикла не задана дата начала")

    res = db.execute(
        text("""
            UPDATE customer_report_block
            SET params = params || jsonb_build_object('cycle_id', :cid)
            WHERE well_id = :wid
              AND NOT (params ? 'cycle_id')
              AND params->>'date_from' IS NOT NULL
              AND left(params->>'date_from', 10) >= :dfrom
              AND (CAST(:dto AS text) IS NULL
                   OR left(params->>'date_from', 10) <= CAST(:dto AS text))
        """),
        {
            "cid": cycle_id, "wid": c.well_id,
            "dfrom": c.date_from.isoformat(),
            "dto": c.date_to.isoformat() if c.date_to else None,
        },
    )
    attached_blocks = res.rowcount

    rep = db.execute(
        text("""
            UPDATE period_report
            SET cycle_id = :cid
            WHERE well_id = :wid
              AND cycle_id IS NULL
              AND period_start >= :dfrom
              AND (CAST(:dto AS date) IS NULL OR period_start <= CAST(:dto AS date))
        """),
        {
            "cid": cycle_id, "wid": c.well_id,
            "dfrom": c.date_from,
            "dto": c.date_to,
        },
    )
    attached_reports = rep.rowcount

    db.commit()
    log.info("cycle %d: attached %d blocks, %d period reports",
             cycle_id, attached_blocks, attached_reports)
    return {
        "ok": True,
        "attached_blocks": attached_blocks,
        "attached_period_reports": attached_reports,
    }
