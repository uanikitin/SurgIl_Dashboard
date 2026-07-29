"""Роутер «Контроль полноты документации» (/doc-control).

Двухуровневый доступ (ТЗ docs/tz/TZ_doc_control.md §2):
  1. admin-сессия (request.session['is_admin']) — как financial_acts;
  2. персональный второй пароль (dashboard_users.doc_control_password_hash),
     разблокировка в сессии с TTL 60 мин; успешная разблокировка пишется
     в лог приложения (минимальный журнал, ТЗ §2.3).
"""
from __future__ import annotations

import logging
import time
from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from backend.auth import hash_password, verify_password
from backend.db import get_db
from backend.models.users import DashboardUser
from backend.services.doc_control_service import compute_checklist, compute_financial_control
from backend.web.templates import templates, base_context

router = APIRouter()
log = logging.getLogger(__name__)

DOC_CONTROL_TTL_MIN = 60  # повторный ввод второго пароля через час (ТЗ §2.2)
_SESSION_KEY = "doc_control_unlocked_at"


def _require_admin(request: Request):
    if not request.session.get("is_admin", False):
        raise HTTPException(status_code=403, detail="Только для администратора")


def _current_user(request: Request, db: Session) -> DashboardUser:
    user = (db.query(DashboardUser)
            .filter(DashboardUser.id == request.session.get("user_id")).first())
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Нет активной сессии")
    return user


def _is_unlocked(request: Request) -> bool:
    ts = request.session.get(_SESSION_KEY)
    try:
        return bool(ts) and (time.time() - float(ts)) < DOC_CONTROL_TTL_MIN * 60
    except (TypeError, ValueError):
        return False


def _require_unlocked(request: Request):
    _require_admin(request)
    if not _is_unlocked(request):
        raise HTTPException(status_code=403,
                            detail="Требуется второй пароль (страница /doc-control)")


def _redirect(year: int, month: int, msg: str, msg_type: str = "success"):
    return RedirectResponse(
        url=f"/doc-control?year={year}&month={month}&msg={quote(msg)}&msg_type={msg_type}",
        status_code=303,
    )


# ─────────────────────── страница ───────────────────────

@router.get("/doc-control")
def doc_control_page(request: Request, year: int | None = None, month: int | None = None,
                     msg: str | None = None, msg_type: str | None = None,
                     db: Session = Depends(get_db)):
    _require_admin(request)
    user = _current_user(request, db)
    today = date.today()
    year = year or today.year
    month = month or today.month
    ctx = base_context(request)
    ctx.update({
        "request": request,
        "year": year, "month": month,
        "unlocked": _is_unlocked(request),
        "has_password": bool(user.doc_control_password_hash),
        "msg": msg, "msg_type": msg_type,
    })
    return templates.TemplateResponse("doc_control.html", ctx)


# ─────────────────────── второй пароль ───────────────────────

@router.post("/doc-control/unlock")
def doc_control_unlock(request: Request, password: str = Form(...),
                       year: int = Form(...), month: int = Form(...),
                       db: Session = Depends(get_db)):
    _require_admin(request)
    user = _current_user(request, db)
    if not user.doc_control_password_hash:
        return _redirect(year, month, "Второй пароль ещё не задан", "error")
    if not verify_password(password, user.doc_control_password_hash):
        log.warning("doc-control: неверный второй пароль user_id=%s username=%s ip=%s",
                    user.id, user.username, request.client.host if request.client else "-")
        return _redirect(year, month, "Неверный пароль", "error")
    request.session[_SESSION_KEY] = time.time()
    # Минимальный журнал разблокировки (ТЗ §2.3) — лог приложения
    log.info("doc-control: разблокирован user_id=%s username=%s ip=%s",
             user.id, user.username, request.client.host if request.client else "-")
    return _redirect(year, month, "Доступ открыт")


@router.post("/doc-control/set-password")
def doc_control_set_password(request: Request, new_password: str = Form(...),
                             current_password: str = Form(""),
                             year: int = Form(...), month: int = Form(...),
                             db: Session = Depends(get_db)):
    _require_admin(request)
    user = _current_user(request, db)
    new_password = new_password.strip()
    if len(new_password) < 6:
        return _redirect(year, month, "Пароль слишком короткий (мин. 6 символов)", "error")
    # смена уже заданного пароля — только со знанием текущего
    if user.doc_control_password_hash and not verify_password(
            current_password, user.doc_control_password_hash):
        return _redirect(year, month, "Текущий второй пароль неверен", "error")
    first_time = not user.doc_control_password_hash
    user.doc_control_password_hash = hash_password(new_password)
    db.commit()
    request.session[_SESSION_KEY] = time.time()
    log.info("doc-control: %s второй пароль user_id=%s username=%s",
             "задан" if first_time else "изменён", user.id, user.username)
    return _redirect(year, month, "Второй пароль задан" if first_time else "Второй пароль изменён")


# ─────────────────────── данные ───────────────────────

@router.get("/api/doc-control/data")
def doc_control_data(request: Request, year: int, month: int,
                     db: Session = Depends(get_db)):
    _require_unlocked(request)
    if not (1 <= month <= 12 and 2000 <= year <= 2100):
        raise HTTPException(status_code=400, detail="Некорректный период")
    return compute_checklist(db, year, month)


@router.get("/api/doc-control/financial")
def doc_control_financial(request: Request, year: int, month: int,
                          db: Session = Depends(get_db)):
    """Финансовый контроль: сравнение ожидаемого и фактического в актах."""
    _require_unlocked(request)
    if not (1 <= month <= 12 and 2000 <= year <= 2100):
        raise HTTPException(status_code=400, detail="Некорректный период")
    return compute_financial_control(db, year, month)
