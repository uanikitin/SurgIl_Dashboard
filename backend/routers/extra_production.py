"""Роутер «Дополнительная добыча газа» (/extra-production).

Страница читает материализованную таблицу `daily_production`
(`get_extra_production_report`) — быстро, без пересчёта. Пересчёт запускается
явно кнопкой «Пересчитать» → `POST /api/extra-production/rebuild`.
Только для администратора — та же проверка, что у соседних аналитических
страниц (`doc_control.py`, `financial_acts.py`).

Цена газа (USD за 1 тыс.м³) и курс доллара ведутся с историей в
`contract_price` (`work_type='gas_price_usd'` / `'usd_rate'`), значение
берётся действующее НА ВЫБРАННУЮ ДАТУ. Управление историей — с этой же
страницы (`POST/DELETE /api/extra-production/price`).
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.settings import settings
from backend.services.daily_production_service import (
    GAS_PRICE_WORK_TYPE, USD_RATE_WORK_TYPE,
    build_daily_production_xlsx, get_daily_production_view,
    get_extra_production_report, rebuild_daily_production,
)
from backend.web.templates import base_context, templates

router = APIRouter()
log = logging.getLogger(__name__)

PRICE_WORK_TYPES = (GAS_PRICE_WORK_TYPE, USD_RATE_WORK_TYPE)

# Гостевой доступ по паролю: страницу показывают куратору, у которого нет
# учётной записи. Пароль даёт доступ ТОЛЬКО к этой странице, не к дашборду.
GUEST_TTL_HOURS = 12
_GUEST_KEY = "extra_production_unlocked_at"


def _guest_password() -> str:
    """Пароль страницы: свой из .env, иначе админский (settings.ADMIN_PASSWORD)."""
    return settings.EXTRA_PRODUCTION_PASSWORD or settings.ADMIN_PASSWORD


def _is_guest_unlocked(request: Request) -> bool:
    ts = request.session.get(_GUEST_KEY)
    try:
        return bool(ts) and (time.time() - float(ts)) < GUEST_TTL_HOURS * 3600
    except (TypeError, ValueError):
        return False


def _has_access(request: Request) -> bool:
    return request.session.get("is_admin", False) or _is_guest_unlocked(request)


def _require_admin(request: Request):
    """Доступ к странице и её API: админ-сессия либо гостевой пароль."""
    if not _has_access(request):
        raise HTTPException(status_code=403, detail="Требуется пароль")


def _require_real_admin(request: Request):
    """Изменение данных (цена, курс, пересчёт) — только настоящий админ."""
    if not request.session.get("is_admin", False):
        raise HTTPException(status_code=403, detail="Только для администратора")


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Неверная дата: {value!r}")


@router.get("/extra-production/access")
def extra_production_access_form(request: Request, error: str | None = None):
    """Ввод пароля для гостя (куратора) — учётная запись не нужна."""
    if _has_access(request):
        return RedirectResponse(url="/extra-production", status_code=303)
    ctx = base_context(request)
    ctx["error"] = error
    return templates.TemplateResponse("extra_production_access.html", ctx)


@router.post("/extra-production/access")
def extra_production_access_submit(request: Request, password: str = Form(...)):
    if password != _guest_password():
        log.warning("[extra-production] неверный пароль, ip=%s",
                    request.client.host if request.client else "?")
        return RedirectResponse(url="/extra-production/access?error=1", status_code=303)
    request.session[_GUEST_KEY] = time.time()
    log.info("[extra-production] гостевой доступ открыт, ip=%s",
             request.client.host if request.client else "?")
    return RedirectResponse(url="/extra-production", status_code=303)


@router.get("/extra-production")
def extra_production_page(
    request: Request, date_from: str | None = None, date_to: str | None = None,
    rate_date: str | None = None, signed_only: bool = False,
    db: Session = Depends(get_db),
):
    if not _has_access(request):
        return RedirectResponse(url="/extra-production/access", status_code=303)
    data = get_extra_production_report(
        db,
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        rate_date=_parse_date(rate_date),
        signed_only=signed_only,
    )
    ctx = base_context(request)
    ctx.update({
        "data": data,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "rate_date": rate_date or data["price_date"],
        "signed_only": signed_only,
    })
    return templates.TemplateResponse("extra_production.html", ctx)


@router.post("/api/extra-production/rebuild")
def extra_production_rebuild(
    request: Request, date_from: str | None = None, date_to: str | None = None,
    apply_masks: bool = True, db: Session = Depends(get_db),
):
    """Пересчёт. `apply_masks=false` — считать по сырым показаниям датчика,
    без ручных масок оператора (сверочный режим, CODEMAP §0a)."""
    _require_real_admin(request)
    return rebuild_daily_production(
        db,
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        apply_masks=apply_masks,
    )


@router.post("/api/extra-production/price")
def extra_production_price_add(
    request: Request, work_type: str, value: float, effective_from: str,
    note: str | None = None, db: Session = Depends(get_db),
):
    """Добавить значение цены газа / курса, действующее с указанной даты."""
    _require_real_admin(request)
    if work_type not in PRICE_WORK_TYPES:
        raise HTTPException(status_code=400, detail=f"Неизвестный тип: {work_type!r}")
    if value <= 0:
        raise HTTPException(status_code=400, detail="Значение должно быть больше нуля")
    eff = _parse_date(effective_from)
    db.execute(text("""
        INSERT INTO contract_price
            (work_type, well_id, price_per_unit, effective_from, contract_ref, created_at)
        VALUES (:wt, NULL, :val, :eff, :note, NOW())
    """), {"wt": work_type, "val": value, "eff": eff, "note": note})
    db.commit()
    return {"ok": True}


@router.delete("/api/extra-production/price/{price_id}")
def extra_production_price_delete(
    request: Request, price_id: int, db: Session = Depends(get_db),
):
    _require_real_admin(request)
    db.execute(text("""
        DELETE FROM contract_price
        WHERE id = :i AND work_type = ANY(:types)
    """), {"i": price_id, "types": list(PRICE_WORK_TYPES)})
    db.commit()
    return {"ok": True}


@router.get("/api/extra-production/export-excel")
def extra_production_export_excel(
    request: Request, date_from: str | None = None, date_to: str | None = None,
    rate_date: str | None = None, db: Session = Depends(get_db),
):
    _require_admin(request)
    d_from = _parse_date(date_from)
    d_to = _parse_date(date_to)
    report = get_extra_production_report(
        db, date_from=d_from, date_to=d_to, rate_date=_parse_date(rate_date),
    )
    data = get_daily_production_view(db, date_from=d_from, date_to=d_to)
    wb = build_daily_production_xlsx(
        data,
        gas_price_usd=report["gas_price_usd"],
        usd_rate=report["usd_rate"],
    )

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"extra_production_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )
