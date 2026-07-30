from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from ..db import get_db
from ..models.wells import Well

from datetime import datetime
from fastapi import Form
from fastapi.responses import RedirectResponse


from backend.services.equipment_loader import EQUIPMENT_LIST, EQUIPMENT_BY_CODE
router = APIRouter(prefix="/api/wells", tags=["Wells"])



@router.get("")
def list_wells(db: Session = Depends(get_db)):
    """
    Список всех скважин.

    Пока без фильтров: просто всё, что есть в таблице wells.
    Используем для:
      - выпадающего меню выбора скважины
      - плиток на главной странице
    """
    rows = db.query(Well).order_by(Well.name.asc()).all()
    return rows


@router.get("/nav")
def wells_nav(db: Session = Depends(get_db)):
    """Lightweight list for navigation panel: id, number, status, status_color."""
    from backend.models.well_status import WellStatus
    from backend.config.status_registry import css_by_label, STATUS_BY_CODE, STATUS_LIST

    wells = db.query(Well).order_by(Well.number.asc()).all()
    well_ids = [w.id for w in wells]

    active = {}
    if well_ids:
        rows = db.query(WellStatus).filter(
            WellStatus.well_id.in_(well_ids),
            WellStatus.dt_end.is_(None),
        ).all()
        active = {s.well_id: s.status for s in rows}

    result = []
    for w in wells:
        status_label = active.get(w.id)
        css_code = css_by_label(status_label)
        color = STATUS_BY_CODE.get(css_code, {}).get("color", "#94a3b8")
        result.append({
            "id": w.id,
            "number": w.number or str(w.id),
            "name": w.name or "",
            "status": status_label or "",
            "color": color,
        })

    # Status display order for frontend grouping
    status_order = [s["label"] for s in STATUS_LIST]
    return {"wells": result, "status_order": status_order}


@router.get("/{well_id}")
def get_well(well_id: int, db: Session = Depends(get_db)):
    """
    Получить одну скважину по её ID.
    Нужна для страницы конкретной скважины и детальной информации.
    """
    row = db.query(Well).filter(Well.id == well_id).first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Скважина {well_id} не найдена")
    return row


def _safe_float(val):
    """Convert to float, return None for NaN/Inf (not JSON-serializable)."""
    import math
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (ValueError, TypeError):
        return None


@router.get("/{well_id}/technical-data")
def get_well_technical_data(well_id: int, db: Session = Depends(get_db)):
    """
    Технические данные скважины: конструкция, перфорация, оборудование.
    Используется в wizard'е отчёта адаптации (Шаг 1).
    """
    from sqlalchemy import text

    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        raise HTTPException(status_code=404, detail=f"Скважина {well_id} не найдена")

    result = {
        "construction": None,
        "perforation": [],
        "equipment": [],
    }

    # 1. Конструкция (последняя запись по data_as_of)
    try:
        row = db.execute(text("""
            SELECT id, prod_casing_diam_mm, prod_casing_depth_m,
                   current_bottomhole_m, horizon, tubing_diam_mm,
                   tubing_shoe_depth_m, packer_depth_m, adapter_depth_m,
                   pattern_stuck_depth_m, choke_diam_mm, data_as_of
            FROM well_construction
            WHERE TRIM(well_no) = :wno
            ORDER BY data_as_of DESC NULLS LAST, id DESC
            LIMIT 1
        """), {"wno": str(well.number).strip()}).fetchone()
    except Exception:
        row = None

    construction_id = None
    if row:
        construction_id = row[0]
        result["construction"] = {
            "prod_casing_diam_mm": _safe_float(row[1]),
            "prod_casing_depth_m": _safe_float(row[2]),
            "current_bottomhole_m": _safe_float(row[3]),
            "horizon": str(row[4]) if row[4] else None,
            "tubing_diam_mm": _safe_float(row[5]),
            "tubing_shoe_depth_m": _safe_float(row[6]),
            "packer_depth_m": _safe_float(row[7]),
            "adapter_depth_m": _safe_float(row[8]),
            "pattern_stuck_depth_m": _safe_float(row[9]),
            "choke_diam_mm": _safe_float(row[10]),
            "data_as_of": str(row[11]) if row[11] else None,
        }

    # 2. Интервалы перфорации
    if construction_id:
        try:
            rows = db.execute(text("""
                SELECT interval_index, top_depth_m, bottom_depth_m
                FROM well_perforation_interval
                WHERE well_construction_id = :cid
                ORDER BY interval_index, top_depth_m
            """), {"cid": construction_id}).fetchall()
            result["perforation"] = [
                {
                    "interval_index": r[0],
                    "top_depth_m": _safe_float(r[1]),
                    "bottom_depth_m": _safe_float(r[2]),
                }
                for r in rows
            ]
        except Exception:
            pass

    # 3. Установленное оборудование
    try:
        rows = db.execute(text("""
            SELECT e.equipment_type, e.name, ei.installed_at, ei.document_id
            FROM equipment_installation ei
            JOIN equipment e ON e.id = ei.equipment_id
            WHERE ei.well_id = :wid AND ei.removed_at IS NULL
            ORDER BY ei.installed_at DESC
        """), {"wid": well_id}).fetchall()
        result["equipment"] = [
            {
                "type": r[0],
                "name": r[1],
                "installed_at": str(r[2])[:10] if r[2] else None,
                "document_id": r[3],
            }
            for r in rows
        ]
    except Exception:
        pass

    return result