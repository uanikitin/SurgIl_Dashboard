"""
/api/pressure-masks — CRUD для масок коррекции давления + авто-детекция.
/pressure-masks     — HTML-страница управления масками.
"""
from __future__ import annotations

import logging
import time as time_module
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from backend.deps import get_current_user
from backend.services.pressure_cache import pressure_chart_cache

router = APIRouter(prefix="/api/pressure-masks", tags=["pressure-masks"])
pages_router = APIRouter(tags=["pressure-masks-pages"])
log = logging.getLogger(__name__)

KUNGRAD_OFFSET = timedelta(hours=5)

templates = Jinja2Templates(directory="backend/templates")
# base.html использует {{ time() }} для cache-busting CSS/JS.
# Каждый Jinja2Templates-экземпляр независим — регистрируем глобал локально.
templates.env.globals["time"] = lambda: int(time_module.time())

# ──────────────────── Справочники ────────────────────

VALID_SENSORS = ("p_tube", "p_line", "both")
VALID_METHODS = (
    "median_1d", "median_3d", "delta_reconstruct", "delta_noise",
    "interpolate", "interpolate_noise", "bridge_median",
    "seasonal_reconstruct", "spectral_reconstruct",
    "exclude", "zero_flow", "zero_all", "note",
)
VALID_PROBLEM_TYPES = (
    "hydrate", "comm_loss", "sensor_fault", "manual", "degradation", "purge",
    "pipeline_maintenance", "gsp_switch", "well_shutdown", "gdis",
)


# ──────────────────── HTML PAGE ────────────────────


@pages_router.get("/pressure-masks", response_class=HTMLResponse)
def pressure_masks_page(
    request: Request,
    current_user: str = Depends(get_current_user),
):
    from backend.settings import settings
    from backend.db import SessionLocal
    from backend.models.wells import Well

    is_admin = current_user == settings.ADMIN_USERNAME

    db = SessionLocal()
    try:
        wells = (
            db.query(Well.id, Well.name, Well.number)
            .order_by(Well.number)
            .all()
        )
        wells_list = [{"id": w.id, "name": w.name, "number": w.number} for w in wells]
    finally:
        db.close()

    return templates.TemplateResponse(
        "pressure_masks.html",
        {
            "request": request,
            "current_user": current_user,
            "is_admin": is_admin,
            "wells": wells_list,
        },
    )


def _mask_to_dict(m) -> dict:
    return {
        "id": m.id,
        "well_id": m.well_id,
        "problem_type": m.problem_type,
        "affected_sensor": m.affected_sensor,
        "correction_method": m.correction_method,
        "dt_start": (m.dt_start + KUNGRAD_OFFSET).isoformat() if m.dt_start else None,
        "dt_end": (m.dt_end + KUNGRAD_OFFSET).isoformat() if m.dt_end else None,
        "manual_delta_p": m.manual_delta_p,
        "is_active": m.is_active,
        "is_verified": m.is_verified,
        "verified_at": m.verified_at.isoformat() if m.verified_at else None,
        "verified_by": m.verified_by,
        "source": m.source,
        "detection_confidence": m.detection_confidence,
        "batch_id": m.batch_id,
        "reason": m.reason,
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "meta": m.meta or {},
    }


# ──────────────────── LIST ────────────────────


@router.get("")
def list_masks(
    well_id: int = Query(...),
    dt_from: str | None = Query(None, description="ISO date/datetime, Kungrad TZ"),
    dt_to: str | None = Query(None, description="ISO date/datetime, Kungrad TZ"),
    verified_only: bool = Query(False, description="Only verified masks"),
):
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    db = SessionLocal()
    try:
        q = db.query(PressureMask).filter(PressureMask.well_id == well_id)

        # Date range filter (convert Kungrad → UTC for DB query)
        if dt_from:
            try:
                dt_f = datetime.fromisoformat(dt_from.replace("Z", "+00:00"))
                if dt_f.tzinfo is None:
                    dt_f = dt_f - KUNGRAD_OFFSET  # Kungrad → UTC
                q = q.filter(PressureMask.dt_end >= dt_f)
            except ValueError:
                pass
        if dt_to:
            try:
                dt_t = datetime.fromisoformat(dt_to.replace("Z", "+00:00"))
                if dt_t.tzinfo is None:
                    dt_t = dt_t - KUNGRAD_OFFSET  # Kungrad → UTC
                q = q.filter(PressureMask.dt_start <= dt_t)
            except ValueError:
                pass

        if verified_only:
            q = q.filter(PressureMask.is_verified == True, PressureMask.is_active == True)

        rows = q.order_by(PressureMask.dt_start).all()
        return [_mask_to_dict(r) for r in rows]
    finally:
        db.close()


# ──────────────────── PREVIEW (без сохранения) ────────────────────


@router.post("/preview")
def preview_mask(data: dict):
    """
    Предпросмотр реконструкции без сохранения маски.

    Возвращает:
    - points: массив {t, value} — реконструированные значения
    - raw_points: массив {t, value} — исходные (сырые) значения для сравнения
    - stats: статистика реконструкции
    """
    from backend.services.pressure_mask_service import preview_reconstruction

    required = ("well_id", "affected_sensor", "correction_method", "dt_start", "dt_end")
    for field in required:
        if not data.get(field):
            raise HTTPException(400, f"{field} is required")

    try:
        dt_start = datetime.fromisoformat(data["dt_start"].replace("Z", "")) - KUNGRAD_OFFSET
        dt_end = datetime.fromisoformat(data["dt_end"].replace("Z", "")) - KUNGRAD_OFFSET
    except ValueError:
        raise HTTPException(400, "Invalid dt_start/dt_end format")

    # Собираем meta
    meta = {}
    if data.get("noise_floor") is not None:
        meta["noise_floor"] = float(data["noise_floor"])
    if data.get("noise_freq") is not None:
        meta["noise_freq"] = int(data["noise_freq"])
    if data.get("offset_atm") is not None:
        meta["offset_atm"] = float(data["offset_atm"])
    if data.get("seasonal_period") is not None:
        meta["seasonal_period"] = int(data["seasonal_period"])
    if data.get("seasonal_strength") is not None:
        meta["seasonal_strength"] = float(data["seasonal_strength"])
    if data.get("num_bands") is not None:
        meta["num_bands"] = int(data["num_bands"])
    if data.get("amplitude_scale") is not None:
        meta["amplitude_scale"] = float(data["amplitude_scale"])
    if data.get("ref_start"):
        meta["ref_start"] = data["ref_start"]
    if data.get("ref_end"):
        meta["ref_end"] = data["ref_end"]

    mask_dict = {
        "id": 0,  # temporary
        "well_id": data["well_id"],
        "problem_type": data.get("problem_type", "manual"),
        "affected_sensor": data["affected_sensor"],
        "correction_method": data["correction_method"],
        "dt_start": dt_start,
        "dt_end": dt_end,
        "manual_delta_p": data.get("noise_factor", data.get("seasonal_noise")),
        "meta": meta,
    }

    result = preview_reconstruction(
        well_id=data["well_id"],
        dt_start=dt_start,
        dt_end=dt_end,
        mask=mask_dict,
    )

    return result


# ──────────────────── AUTO-DETECT (read-only) ────────────────────
# (до /{mask_id}, иначе "detect" перехватится как mask_id)


@router.get("/detect")
def detect(
    well_id: int = Query(...),
    days: int = Query(30, ge=1, le=365),
):
    """Запуск базовой эвристики детекции аномалий давления (без сохранения)."""
    from backend.services.pressure_mask_service import detect_anomalies

    results = detect_anomalies(well_id, days=days)
    return {"well_id": well_id, "days": days, "anomalies": results}


# ──────────────────── AUTO-DETECT + CREATE ────────────────────


@router.post("/auto-detect")
def auto_detect(data: dict):
    """Run all detectors and create mask records for found anomalies."""
    from backend.services.pressure_mask_service import auto_create_masks

    well_id = data.get("well_id")
    if not well_id:
        raise HTTPException(400, "well_id is required")
    days = data.get("days", 7)

    result = auto_create_masks(well_id=well_id, days=days)
    return result


# ──────────────────── PENDING (unverified) ────────────────────


@router.get("/pending")
def list_pending(well_id: int = Query(...)):
    """List unverified active masks for a well."""
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    db = SessionLocal()
    try:
        rows = (
            db.query(PressureMask)
            .filter(
                PressureMask.well_id == well_id,
                PressureMask.is_active == True,
                PressureMask.is_verified == False,
            )
            .order_by(PressureMask.dt_start)
            .all()
        )
        return [_mask_to_dict(r) for r in rows]
    finally:
        db.close()


# ──────────────────── VERIFY BATCH ────────────────────


@router.post("/verify-batch")
def verify_batch(data: dict):
    """
    Approve or reject masks in batch.

    Body: {mask_ids: [1,2,3], action: "approve"|"reject"}
    """
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    mask_ids = data.get("mask_ids", [])
    action = data.get("action")

    if not mask_ids:
        raise HTTPException(400, "mask_ids is required")
    if action not in ("approve", "reject"):
        raise HTTPException(400, "action must be 'approve' or 'reject'")

    db = SessionLocal()
    try:
        masks = (
            db.query(PressureMask)
            .filter(PressureMask.id.in_(mask_ids))
            .all()
        )
        if not masks:
            raise HTTPException(404, "No masks found")

        now = datetime.utcnow()
        updated = 0
        for m in masks:
            if action == "approve":
                m.is_verified = True
                m.verified_at = now
                m.verified_by = data.get("verified_by", "operator")
            else:
                m.is_active = False
            updated += 1

        db.commit()
        return {"ok": True, "action": action, "updated": updated}
    finally:
        db.close()


# ──────────────────── SUMMARY ────────────────────


@router.get("/summary")
def mask_summary(
    well_id: int = Query(...),
    dt_start: str = Query(...),
    dt_end: str = Query(...),
):
    """Get mask summary for a period (for reports)."""
    from backend.services.pressure_mask_service import get_mask_summary_for_period

    try:
        start = datetime.fromisoformat(dt_start) - KUNGRAD_OFFSET
        end = datetime.fromisoformat(dt_end) - KUNGRAD_OFFSET
    except ValueError:
        raise HTTPException(400, "Invalid date format")

    return get_mask_summary_for_period(well_id, start, end)


# ──────────────────── GET ONE ────────────────────


@router.get("/{mask_id}")
def get_mask(mask_id: int):
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    db = SessionLocal()
    try:
        m = db.query(PressureMask).filter(PressureMask.id == mask_id).first()
        if not m:
            raise HTTPException(404, "Mask not found")
        return _mask_to_dict(m)
    finally:
        db.close()


# ──────────────────── CREATE ────────────────────


@router.post("")
def create_mask(data: dict, current_user: str = Depends(get_current_user)):
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    required = ("well_id", "affected_sensor", "correction_method", "dt_start", "dt_end")
    for field in required:
        if not data.get(field):
            raise HTTPException(400, f"{field} is required")

    if data["affected_sensor"] not in VALID_SENSORS:
        raise HTTPException(400, f"affected_sensor must be one of: {VALID_SENSORS}")

    if data["correction_method"] not in VALID_METHODS:
        raise HTTPException(400, f"correction_method must be one of: {VALID_METHODS}")

    problem_type = data.get("problem_type", "manual")
    if problem_type not in VALID_PROBLEM_TYPES:
        raise HTTPException(400, f"problem_type must be one of: {VALID_PROBLEM_TYPES}")

    # Фронтенд передаёт время в Кунграде — конвертируем в UTC
    try:
        dt_start = datetime.fromisoformat(data["dt_start"]) - KUNGRAD_OFFSET
        dt_end = datetime.fromisoformat(data["dt_end"]) - KUNGRAD_OFFSET
    except ValueError:
        raise HTTPException(400, "Invalid dt_start/dt_end format")

    if dt_end <= dt_start:
        raise HTTPException(400, "dt_end must be after dt_start")

    # Ручная маска от оператора: сразу помечаем как verified,
    # чтобы она применялась к графику и расчёту дебита без дополнительного шага approve.
    # Автодетектор создаёт маски через auto_create_masks() в сервисе — там своя логика
    # is_verified=False + ручной approve. Этот endpoint — только для ручного ввода.
    # Клиент может явно передать is_verified=false, если хочет сохранить черновик.
    is_verified = bool(data.get("is_verified", True))

    db = SessionLocal()
    try:
        # Собираем meta для seasonal_reconstruct / spectral_reconstruct
        meta = {}
        if data.get("noise_floor") is not None:
            meta["noise_floor"] = float(data["noise_floor"])
        if data.get("noise_freq") is not None:
            meta["noise_freq"] = int(data["noise_freq"])
        if data.get("offset_atm") is not None:
            meta["offset_atm"] = float(data["offset_atm"])
        if data.get("seasonal_period") is not None:
            meta["seasonal_period"] = int(data["seasonal_period"])
        if data.get("seasonal_strength") is not None:
            meta["seasonal_strength"] = float(data["seasonal_strength"])
        # Spectral params
        if data.get("num_bands") is not None:
            meta["num_bands"] = int(data["num_bands"])
        if data.get("amplitude_scale") is not None:
            meta["amplitude_scale"] = float(data["amplitude_scale"])
        if data.get("ref_start"):
            meta["ref_start"] = data["ref_start"]
        if data.get("ref_end"):
            meta["ref_end"] = data["ref_end"]

        m = PressureMask(
            well_id=data["well_id"],
            problem_type=problem_type,
            affected_sensor=data["affected_sensor"],
            correction_method=data["correction_method"],
            dt_start=dt_start,
            dt_end=dt_end,
            manual_delta_p=data.get("noise_factor",
                           data.get("seasonal_noise",
                           data.get("manual_delta_p"))),
            is_active=data.get("is_active", True),
            reason=data.get("reason"),
            source="manual",
            is_verified=is_verified,
            verified_by=current_user if is_verified else None,
            verified_at=datetime.utcnow() if is_verified else None,
            meta=meta if meta else None,
        )
        db.add(m)
        db.commit()
        db.refresh(m)

        # Инвалидируем кэш графика давления для этой скважины,
        # чтобы новая маска сразу применялась при отрисовке графика.
        pressure_chart_cache.invalidate_well(m.well_id)
        log.info("[create_mask] invalidated chart cache for well_id=%d", m.well_id)

        return _mask_to_dict(m)
    finally:
        db.close()


# ──────────────────── UPDATE ────────────────────


@router.put("/{mask_id}")
def update_mask(mask_id: int, data: dict):
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    db = SessionLocal()
    try:
        m = db.query(PressureMask).filter(PressureMask.id == mask_id).first()
        if not m:
            raise HTTPException(404, "Mask not found")

        editable_fields = (
            "problem_type", "affected_sensor", "correction_method",
            "manual_delta_p", "is_active", "reason",
        )
        for field in editable_fields:
            if field in data:
                setattr(m, field, data[field])

        if "dt_start" in data:
            m.dt_start = datetime.fromisoformat(data["dt_start"]) - KUNGRAD_OFFSET
        if "dt_end" in data:
            m.dt_end = datetime.fromisoformat(data["dt_end"]) - KUNGRAD_OFFSET

        # Обновляем meta для seasonal_reconstruct / spectral_reconstruct
        meta = dict(m.meta or {})
        if data.get("noise_floor") is not None:
            meta["noise_floor"] = float(data["noise_floor"])
        if data.get("noise_freq") is not None:
            meta["noise_freq"] = int(data["noise_freq"])
        if data.get("offset_atm") is not None:
            meta["offset_atm"] = float(data["offset_atm"])
        if data.get("seasonal_period") is not None:
            meta["seasonal_period"] = int(data["seasonal_period"])
        if data.get("seasonal_strength") is not None:
            meta["seasonal_strength"] = float(data["seasonal_strength"])
        # Spectral params
        if data.get("num_bands") is not None:
            meta["num_bands"] = int(data["num_bands"])
        if data.get("amplitude_scale") is not None:
            meta["amplitude_scale"] = float(data["amplitude_scale"])
        if data.get("ref_start"):
            meta["ref_start"] = data["ref_start"]
        elif "ref_start" in data:  # явно сброшено
            meta.pop("ref_start", None)
        if data.get("ref_end"):
            meta["ref_end"] = data["ref_end"]
        elif "ref_end" in data:  # явно сброшено
            meta.pop("ref_end", None)
        if meta:
            m.meta = meta

        db.commit()
        db.refresh(m)

        # Инвалидируем кэш графика давления при изменении маски
        pressure_chart_cache.invalidate_well(m.well_id)
        log.info("[update_mask] invalidated chart cache for well_id=%d", m.well_id)

        return _mask_to_dict(m)
    finally:
        db.close()


# ──────────────────── TOGGLE ────────────────────


@router.patch("/{mask_id}/toggle")
def toggle_mask(mask_id: int):
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    db = SessionLocal()
    try:
        m = db.query(PressureMask).filter(PressureMask.id == mask_id).first()
        if not m:
            raise HTTPException(404, "Mask not found")
        m.is_active = not m.is_active
        db.commit()

        # Инвалидируем кэш графика давления при переключении маски
        pressure_chart_cache.invalidate_well(m.well_id)
        log.info("[toggle_mask] invalidated chart cache for well_id=%d", m.well_id)

        return {"ok": True, "id": m.id, "is_active": m.is_active}
    finally:
        db.close()


# ──────────────────── DELETE ────────────────────


@router.delete("/{mask_id}")
def delete_mask(mask_id: int):
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    db = SessionLocal()
    try:
        m = db.query(PressureMask).filter(PressureMask.id == mask_id).first()
        if not m:
            raise HTTPException(404, "Mask not found")
        well_id = m.well_id  # сохраняем до удаления
        db.delete(m)
        db.commit()

        # Инвалидируем кэш графика давления при удалении маски
        pressure_chart_cache.invalidate_well(well_id)
        log.info("[delete_mask] invalidated chart cache for well_id=%d", well_id)

        return {"ok": True, "id": mask_id}
    finally:
        db.close()


