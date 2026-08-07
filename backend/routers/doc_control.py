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

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from backend.auth import hash_password, verify_password
from backend.db import get_db
from backend.models.users import DashboardUser
from backend.services.doc_control_service import (
    browse_directories, compute_checklist, compute_financial_control,
    compute_financial_history, compute_full_checklist, export_documents_to_folder,
    get_monthly_doc_status, update_monthly_report_status
)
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
    # Список скважин для формы "По этапам"
    from backend.models.wells import Well
    wells = db.query(Well).order_by(Well.number).all()
    ctx = base_context(request)
    ctx.update({
        "request": request,
        "year": year, "month": month,
        "unlocked": _is_unlocked(request),
        "has_password": bool(user.doc_control_password_hash),
        "msg": msg, "msg_type": msg_type,
        "wells": wells,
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


@router.get("/api/doc-control/history")
def doc_control_history(request: Request, db: Session = Depends(get_db)):
    """История актов: сводная таблица скважины × месяцы."""
    _require_unlocked(request)
    return compute_financial_history(db)


@router.get("/api/doc-control/full")
def doc_control_full(request: Request, db: Session = Depends(get_db)):
    """Полный чек-лист обязательных документов по всем скважинам."""
    _require_unlocked(request)
    return compute_full_checklist(db)


@router.get("/api/doc-control/optimization-termination-check")
def doc_control_optimization_termination_check(request: Request, db: Session = Depends(get_db)):
    """Несоответствия «продолжить/прекратить» по актам Оптимизации, вся история
    (ТЗ docs/tz/TZ_work_termination_control.md §4.2)."""
    _require_unlocked(request)
    from backend.services.doc_control_service import compute_optimization_termination_check
    return compute_optimization_termination_check(db)


@router.post("/api/doc-control/export")
def doc_control_export(request: Request,
                       path: str = Body(...),
                       wells: list[str] | None = Body(None),
                       db: Session = Depends(get_db)):
    """Выгрузка PDF-актов в локальную папку (для выбранных скважин)."""
    _require_unlocked(request)
    if not path or not path.strip():
        raise HTTPException(status_code=400, detail="Путь не указан")
    log.info("doc-control: export to %s wells=%s by user_id=%s",
             path, wells, request.session.get("user_id"))
    try:
        return export_documents_to_folder(db, path.strip(), wells)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/doc-control/browse")
def doc_control_browse(request: Request, path: str = "/"):
    """Просмотр директорий на сервере для выбора папки экспорта."""
    _require_unlocked(request)
    return browse_directories(path)


@router.get("/api/doc-control/duplicates")
def doc_control_duplicates(request: Request, db: Session = Depends(get_db)):
    """Кандидаты в дубликаты документов (тип+скважина+дата/период), only-read."""
    _require_unlocked(request)
    from backend.services.doc_control_service import find_document_duplicates
    return find_document_duplicates(db)


# ─────────────────────── автогенерация актов монтажа ───────────────────────

@router.get("/api/doc-control/pending-installs")
def doc_control_pending_installs(request: Request, db: Session = Depends(get_db)):
    """Получить список установок БЕЗ актов, сгруппированных по (скважина, дата)."""
    _require_unlocked(request)
    from backend.services.doc_control_service import get_pending_install_groups
    return {"groups": get_pending_install_groups(db)}


@router.post("/api/doc-control/auto-create-acts")
def doc_control_auto_create_acts(
    request: Request,
    group_keys: list[str] = Body(...),
    add_gateway_row: bool = Body(True),
    db: Session = Depends(get_db),
):
    """Автоматически создать акты монтажа для выбранных групп."""
    _require_unlocked(request)
    from backend.services.doc_control_service import auto_create_install_acts
    log.info("doc-control: auto-create acts for %s groups by user_id=%s",
             len(group_keys), request.session.get("user_id"))
    return auto_create_install_acts(db, group_keys, add_gateway_row)


# ─────────────────────── автогенерация актов демонтажа ───────────────────────

@router.get("/api/doc-control/pending-removals")
def doc_control_pending_removals(request: Request, db: Session = Depends(get_db)):
    """Получить список демонтажей БЕЗ актов, сгруппированных по (скважина, дата)."""
    _require_unlocked(request)
    from backend.services.doc_control_service import get_pending_removal_groups
    return {"groups": get_pending_removal_groups(db)}


@router.post("/api/doc-control/auto-create-removal-acts")
def doc_control_auto_create_removal_acts(
    request: Request,
    group_keys: list[str] = Body(...),
    add_gateway_row: bool = Body(True),
    db: Session = Depends(get_db),
):
    """Автоматически создать акты демонтажа для выбранных групп."""
    _require_unlocked(request)
    from backend.services.doc_control_service import auto_create_removal_acts
    log.info("doc-control: auto-create removal acts for %s groups by user_id=%s",
             len(group_keys), request.session.get("user_id"))
    return auto_create_removal_acts(db, group_keys, add_gateway_row)


# ─────────────────────── акты по этапам скважины ───────────────────────

@router.get("/api/doc-control/stages/{well_id}")
def doc_control_get_stages(
    request: Request,
    well_id: int,
    db: Session = Depends(get_db),
):
    """Получить этапы скважины с датами для выбора при создании акта."""
    _require_unlocked(request)
    from backend.services.doc_control_service import get_stage_dates_for_well
    return get_stage_dates_for_well(db, well_id)


@router.get("/api/doc-control/act-preview")
def doc_control_act_preview(
    request: Request,
    well_id: int,
    stage_date: str,
    include_gateway: bool = False,
    db: Session = Depends(get_db),
):
    """
    Предпросмотр данных акта: датчики, давления, шлюз.
    Вызывается перед созданием акта чтобы показать пользователю что подтянется.
    """
    _require_unlocked(request)
    from datetime import datetime
    from backend.services.doc_control_service import (
        _find_sensors_for_well, _get_pressure_on_date, _find_gateway_serial
    )
    from backend.models.equipment import Equipment

    act_date = datetime.strptime(stage_date, "%Y-%m-%d").date()

    # Датчики
    sensors = _find_sensors_for_well(db, well_id, act_date)

    # Давления
    pressures = _get_pressure_on_date(well_id, act_date)

    # Шлюз
    gateway_serial = None
    gateway_model = "ШУ 50-36-550"
    if include_gateway:
        gateway_serial = _find_gateway_serial(db, well_id, act_date)
        if gateway_serial:
            gw_equip = db.query(Equipment).filter(Equipment.serial_number == gateway_serial).first()
            if gw_equip and gw_equip.name:
                gateway_model = gw_equip.name

    return {
        "sensors": {
            "tube": sensors.get("tube"),
            "line": sensors.get("line"),
        },
        "pressures": pressures,
        "gateway": {
            "serial": gateway_serial,
            "model": gateway_model,
        } if include_gateway else None,
    }


@router.post("/api/doc-control/create-act-from-stage")
def doc_control_create_act_from_stage(
    request: Request,
    well_id: int = Body(...),
    stage_date: str = Body(...),
    kind: str = Body(...),  # 'install' | 'remove'
    include_gateway: bool = Body(False),
    db: Session = Depends(get_db),
):
    """
    Создать акт монтажа/демонтажа по дате этапа скважины.

    - kind='install': акт монтажа по началу этапа (Наблюдение)
    - kind='remove': акт демонтажа по концу этапа
    - include_gateway: добавить шлюз устьевой (если есть Адаптация)
    """
    _require_unlocked(request)
    from backend.services.doc_control_service import create_act_from_stage
    log.info("doc-control: create %s act for well_id=%s date=%s by user_id=%s",
             kind, well_id, stage_date, request.session.get("user_id"))
    result = create_act_from_stage(db, well_id, stage_date, kind, include_gateway)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


# ─────────────────────── эффективность скважин ───────────────────────

@router.get("/api/doc-control/effectiveness")
def doc_control_effectiveness(request: Request, db: Session = Depends(get_db)):
    """Получить данные эффективности всех скважин."""
    _require_unlocked(request)
    from backend.models.wells import Well
    wells = db.query(Well).all()
    return {
        "wells": [
            {
                "well_id": w.id,
                "well_number": w.number or w.name,
                "status": getattr(w, "effectiveness_status", None) or "",
                "note": getattr(w, "effectiveness_note", None) or "",
            }
            for w in wells
        ]
    }


@router.post("/api/doc-control/effectiveness/{well_id}")
def doc_control_update_effectiveness(
    request: Request,
    well_id: int,
    status: str = Body(""),
    note: str = Body(""),
    has_report: bool | None = Body(None),
    report_approved: bool | None = Body(None),
    db: Session = Depends(get_db),
):
    """Обновить данные эффективности скважины.

    status: "" | "observation_only" | "ineffective"
    has_report: флаг наличия отчёта
    report_approved: флаг утверждения отчёта
    """
    _require_unlocked(request)
    from backend.models.wells import Well
    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        raise HTTPException(status_code=404, detail="Скважина не найдена")
    # Валидация статуса
    valid_statuses = ("", "observation_only", "ineffective")
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Неверный статус: {status}")
    well.effectiveness_status = status if status else None
    well.effectiveness_note = note.strip() if note else None
    # Обновляем флаги отчёта, если переданы
    if has_report is not None:
        well.has_report = has_report
    if report_approved is not None:
        well.report_approved = report_approved
    db.commit()
    log.info("doc-control: effectiveness well_id=%s status=%s has_report=%s approved=%s by user_id=%s",
             well_id, status, has_report, report_approved, request.session.get("user_id"))
    return {"ok": True}


# ─────────────────────── помесячный контроль документов ───────────────────────

@router.get("/api/doc-control/monthly-status")
def doc_control_monthly_status(request: Request, db: Session = Depends(get_db)):
    """Получить помесячный статус документов для всех скважин и этапов."""
    _require_unlocked(request)
    return get_monthly_doc_status(db)


@router.post("/api/doc-control/monthly-status/{well_id}")
def doc_control_update_monthly_status(
    request: Request,
    well_id: int,
    stage: str = Body(...),
    year: int = Body(...),
    month: int = Body(...),
    report_ready: bool | None = Body(None),
    report_approved: bool | None = Body(None),
    db: Session = Depends(get_db),
):
    """Обновить ручной статус отчёта за месяц.

    stage: "adaptation" | "optimization"
    """
    _require_unlocked(request)
    try:
        result = update_monthly_report_status(
            db, well_id, stage, year, month,
            report_ready=report_ready, report_approved=report_approved
        )
        log.info("doc-control: monthly status well_id=%s stage=%s %d-%02d ready=%s approved=%s by user_id=%s",
                 well_id, stage, year, month, report_ready, report_approved, request.session.get("user_id"))
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ─── Чек-лист оператора: печать/подпись документов по скважине ───

@router.get("/api/doc-control/checklist/{well_id}")
def doc_control_checklist(request: Request, well_id: int, db: Session = Depends(get_db)):
    """Чек-лист документов скважины: перечень актов + отметки печать/подпись."""
    _require_unlocked(request)
    from backend.services.doc_control_service import get_well_checklist
    return get_well_checklist(db, well_id)


@router.post("/api/doc-control/checklist/{document_id}")
def doc_control_checklist_mark(
    request: Request,
    document_id: int,
    printed: bool | None = Body(None),
    signed: bool | None = Body(None),
    db: Session = Depends(get_db),
):
    """Сохранить отметку «распечатано»/«подписано» по документу (upsert)."""
    _require_unlocked(request)
    from backend.services.doc_control_service import set_document_checklist_mark
    try:
        result = set_document_checklist_mark(
            db, document_id, printed, signed, request.session.get("user_id"))
        log.info("doc-control: checklist mark document_id=%s printed=%s signed=%s by user_id=%s",
                 document_id, printed, signed, request.session.get("user_id"))
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ─── Вкладка «Работы по месяцам» (ТЗ: docs/tz/TZ_monthly_works_tab.md) ───

@router.get("/api/doc-control/monthly-works")
def doc_control_monthly_works(request: Request, year: int, month: int,
                              db: Session = Depends(get_db)):
    """Свод фактических работ за месяц + пометки оператора.

    Не путать с /monthly-status: там документы, здесь работы.
    """
    _require_unlocked(request)
    if not 1 <= month <= 12:
        raise HTTPException(status_code=400, detail="month должен быть 1..12")
    from backend.services.doc_control_service import (
        compute_monthly_works, get_previous_month_notes,
    )
    data = compute_monthly_works(db, year, month)
    # Черновик из прошлого месяца (§9 п.4) — только подсказка, в БД не пишется.
    data["prev_month_draft"] = get_previous_month_notes(db, year, month)
    return data


@router.post("/api/doc-control/monthly-works/{well_id}")
def doc_control_save_monthly_note(request: Request, well_id: int,
                                  year: int = Body(...), month: int = Body(...),
                                  effectiveness_mark: str | None = Body(None),
                                  comment: str | None = Body(None),
                                  db: Session = Depends(get_db)):
    """Сохранить пометку об эффективности работ за месяц (upsert)."""
    _require_unlocked(request)
    from backend.services.doc_control_service import save_monthly_note
    try:
        return save_monthly_note(db, well_id, year, month,
                                 effectiveness_mark, comment,
                                 request.session.get("user_id"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/api/doc-control/monthly-works/export")
def doc_control_monthly_works_export(request: Request, year: int, month: int,
                                     db: Session = Depends(get_db)):
    """Выгрузка вкладки в .xlsx (§9 п.5)."""
    _require_unlocked(request)
    from backend.services.doc_control_service import export_monthly_works_xlsx
    path = export_monthly_works_xlsx(db, year, month)
    return FileResponse(
        path, filename=path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
