"""
ИСПРАВЛЕННЫЙ РОУТЕР v4

Исправления:
1. Демонтаж: ищем по equipment.current_location вместо equipment_installation
2. Давления: сначала equip, потом ближайшее любое событие с давлениями
3. Показываем источник давлений (тип события + дата)
"""

from __future__ import annotations

import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from backend.utils.latex import find_xelatex as _find_xelatex
from typing import List, Optional, Tuple

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse

from backend.db import get_db
from backend.web.templates import templates, base_context
from backend.models.wells import Well
from backend.models.equipment import Equipment, EquipmentInstallation
from backend.documents.models import Document, DocumentType
from backend.models.events import Event
from backend.services.pressure_lookup import get_nearest_from_pressure_raw
from backend.documents.services.duplicate_guard import (
    duplicate_choice_page,
    pick_overwrite_target,
)

router = APIRouter(tags=["equipment-documents"])


# ======================================================================================
# Helpers
# ======================================================================================

def _translit(text: str) -> str:
    """Транслитерация кириллицы в латиницу для имён файлов"""
    translit_map = {
        'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
        'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
        'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
        'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch',
        'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
        'А': 'A', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': 'D', 'Е': 'E', 'Ё': 'Yo',
        'Ж': 'Zh', 'З': 'Z', 'И': 'I', 'Й': 'Y', 'К': 'K', 'Л': 'L', 'М': 'M',
        'Н': 'N', 'О': 'O', 'П': 'P', 'Р': 'R', 'С': 'S', 'Т': 'T', 'У': 'U',
        'Ф': 'F', 'Х': 'H', 'Ц': 'Ts', 'Ч': 'Ch', 'Ш': 'Sh', 'Щ': 'Sch',
        'Ъ': '', 'Ы': 'Y', 'Ь': '', 'Э': 'E', 'Ю': 'Yu', 'Я': 'Ya',
    }
    result = []
    for char in text:
        result.append(translit_map.get(char, char))
    return ''.join(result)


def _safe_filename(s: str) -> str:
    """Безопасное имя файла (транслит + очистка)"""
    s = _translit(s)
    s = re.sub(r"[^0-9A-Za-z_\-\.]+", "_", s)
    return s.strip("_") or "doc"


def _parse_dt(dt_str: str, field_name: str) -> datetime:
    try:
        return datetime.fromisoformat(dt_str)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Bad {field_name} формат")


def _to_float_or_none(x) -> Optional[float]:
    """
    Безопасное преобразование в float.
    Поддерживает запятую как десятичный разделитель.
    Возвращает None при невалидном вводе.
    """
    if x is None:
        return None
    x = str(x).strip().replace(",", ".")
    if not x or x == "—" or x.lower() in ("none", "null"):
        return None
    try:
        return float(x)
    except (ValueError, TypeError):
        return None


def _get_pressure_smart(
    db: Session, well_number: str, target_dt: datetime,
    *, well_id: int | None = None,
) -> dict:
    """
    Умный поиск давлений:
    1. Сначала ищем event_type='equip' с давлениями
    2. Если нет — ищем ближайшее событие с давлениями (любого типа)

    Возвращает:
    {
        "tube_pressure": float | None,
        "line_pressure": float | None,
        "source_type": str | None,  # тип события
        "source_time": datetime | None,  # время события
        "source_desc": str | None,  # описание для UI
    }
    """
    result = {
        "tube_pressure": None,
        "line_pressure": None,
        "source_type": None,
        "source_time": None,
        "source_desc": None,
    }

    # 1. Сначала пробуем найти event_type='equip' с давлениями
    equip_event = (
        db.query(Event)
        .filter(Event.well == str(well_number))
        .filter(Event.event_type == "equip")
        .filter(sa.or_(Event.p_tube.isnot(None), Event.p_line.isnot(None)))
        .filter(Event.event_time <= target_dt)
        .order_by(Event.event_time.desc())
        .first()
    )

    if equip_event and (equip_event.p_tube is not None or equip_event.p_line is not None):
        result["tube_pressure"] = equip_event.p_tube
        result["line_pressure"] = equip_event.p_line
        result["source_type"] = "equip"
        result["source_time"] = equip_event.event_time
        result["source_desc"] = f"equip от {equip_event.event_time.strftime('%d.%m.%Y %H:%M')}"
        return result

    # 2. Ищем ближайшее событие с давлениями (до или после target_dt)
    # Сначала ищем ДО целевой даты
    before_event = (
        db.query(Event)
        .filter(Event.well == str(well_number))
        .filter(sa.or_(Event.p_tube.isnot(None), Event.p_line.isnot(None)))
        .filter(Event.event_time <= target_dt)
        .order_by(Event.event_time.desc())
        .first()
    )

    # Потом ищем ПОСЛЕ целевой даты
    after_event = (
        db.query(Event)
        .filter(Event.well == str(well_number))
        .filter(sa.or_(Event.p_tube.isnot(None), Event.p_line.isnot(None)))
        .filter(Event.event_time > target_dt)
        .order_by(Event.event_time.asc())
        .first()
    )

    # Выбираем ближайшее
    best_event = None

    if before_event and after_event:
        delta_before = target_dt - before_event.event_time
        delta_after = after_event.event_time - target_dt
        best_event = before_event if delta_before <= delta_after else after_event
    elif before_event:
        best_event = before_event
    elif after_event:
        best_event = after_event

    # Дельта события (если найдено)
    event_delta = float('inf')
    if best_event:
        event_delta = abs((target_dt - best_event.event_time).total_seconds())
        result["tube_pressure"] = best_event.p_tube
        result["line_pressure"] = best_event.p_line
        result["source_type"] = best_event.event_type
        result["source_time"] = best_event.event_time
        result["source_desc"] = _format_source_desc(
            best_event.event_type, best_event.event_time, target_dt,
        )

    # Проверяем pressure_raw (данные LoRa-датчиков)
    _wid = well_id
    if _wid is None:
        w = db.query(Well).filter(
            sa.cast(Well.number, sa.String) == str(well_number)
        ).first()
        _wid = w.id if w else None

    if _wid is not None:
        raw = get_nearest_from_pressure_raw(_wid, target_dt)
        if raw and raw["delta_seconds"] < event_delta:
            result["tube_pressure"] = raw["p_tube"]
            result["line_pressure"] = raw["p_line"]
            result["source_type"] = "sensor"
            result["source_time"] = raw["measured_at_local"]
            result["source_desc"] = _format_source_desc(
                "датчик", raw["measured_at_local"], target_dt,
            )

    return result


def _format_source_desc(
    source_label: str, source_time: datetime, target_dt: datetime,
) -> str:
    delta = abs((target_dt - source_time).total_seconds())
    if delta < 3600:
        time_diff = f"{int(delta / 60)} мин"
    elif delta < 86400:
        time_diff = f"{int(delta / 3600)} ч"
    else:
        time_diff = f"{int(delta / 86400)} дн"
    direction = "до" if source_time < target_dt else "после"
    return (
        f"{source_label} от "
        f"{source_time.strftime('%d.%m.%Y %H:%M')} "
        f"({time_diff} {direction})"
    )


def _ensure_doc_types(db: Session) -> tuple:
    """Найти или создать DocumentType для install/remove. Возвращает (dt_install, dt_removal)."""
    dt_install = db.query(DocumentType).filter(DocumentType.code == "equipment_install").first()
    dt_removal = db.query(DocumentType).filter(DocumentType.code == "equipment_remove").first()

    if not dt_install:
        dt_install = DocumentType(
            code="equipment_install",
            name_ru="Акт монтажа оборудования",
            category="operational",
            is_periodic=False,
        )
        db.add(dt_install)
        db.commit()
        db.refresh(dt_install)

    if not dt_removal:
        dt_removal = DocumentType(
            code="equipment_remove",
            name_ru="Акт демонтажа оборудования",
            category="operational",
            is_periodic=False,
        )
        db.add(dt_removal)
        db.commit()
        db.refresh(dt_removal)

    return dt_install, dt_removal


def _build_act_draft(
    db: Session,
    *,
    kind: str,
    well: Well,
    equipment_ids: list[int],
    event_datetime: datetime,
    tube_p: float | None = None,
    line_p: float | None = None,
    contract_number: str = "2/24-09 от 24.09.2024",
    note: str | None = None,
    equipment_locations: dict[int, str] | None = None,
    equipment_condition: str = "working",
    territory_state: str = "",
    skip_installation_changes: bool = False,
    created_by: str = "web",
) -> Document:
    """
    Создание черновика акта монтажа/демонтажа.

    Если skip_installation_changes=True — создаёт только документ,
    НЕ меняет Equipment.status и НЕ трогает EquipmentInstallation.
    Используется при авто-создании актов (перемещение уже выполнено)
    и при ручном создании акта на оборудование с другой скважины.
    """
    dt_install, dt_removal = _ensure_doc_types(db)
    doc_type = dt_install if kind == "install" else dt_removal
    doc_number = _next_doc_number(db, doc_type.code, str(well.number))

    if equipment_locations is None:
        equipment_locations = {}

    # Собираем equipment_items
    equipment_items = []
    for eq_id in equipment_ids:
        eq = db.query(Equipment).filter(Equipment.id == eq_id).first()
        if not eq:
            continue

        eq_install_location = None
        active_install = (
            db.query(EquipmentInstallation)
            .filter(
                EquipmentInstallation.equipment_id == eq.id,
                EquipmentInstallation.well_id == well.id,
                EquipmentInstallation.removed_at.is_(None)
            )
            .first()
        )

        if kind == "install":
            eq_install_location = equipment_locations.get(eq_id)
            if not eq_install_location and active_install:
                eq_install_location = active_install.installation_location
        else:
            if active_install:
                eq_install_location = active_install.installation_location

        equipment_items.append({
            "equipment_id": eq.id,
            "name": eq.name,
            "equipment_type": eq.equipment_type,
            "serial_number": eq.serial_number,
            "manufacturer": eq.manufacturer,
            "installation_location": eq_install_location,
            "quantity": 1,
        })

    meta = {
        "act_date": event_datetime.strftime("%Y-%m-%d"),
        "event_dt": event_datetime.isoformat(),
        "contract_number": contract_number,
        "territory_state": territory_state,
        "tube_pressure": tube_p,
        "line_pressure": line_p,
        "note": note,
        "equipment_items": equipment_items,
        "kind": kind,
        "equipment_condition": equipment_condition,
    }
    if skip_installation_changes:
        meta["document_only"] = True

    doc = Document(
        doc_type_id=doc_type.id,
        doc_number=doc_number,
        well_id=well.id,
        status="draft",
        created_by_name=created_by,
        meta=meta,
    )
    db.add(doc)
    db.flush()  # получаем doc.id для привязки к installation

    # Обновление статуса оборудования и installation (если не document-only)
    if not skip_installation_changes:
        for eq_id in equipment_ids:
            eq = db.query(Equipment).filter(Equipment.id == eq_id).first()
            if not eq:
                continue

            if kind == "install":
                eq.status = "installed"
                eq.current_location = f"Скважина {well.number}"

                existing_install = (
                    db.query(EquipmentInstallation)
                    .filter(
                        EquipmentInstallation.equipment_id == eq.id,
                        EquipmentInstallation.well_id == well.id,
                        EquipmentInstallation.removed_at.is_(None)
                    )
                    .first()
                )

                eq_location = equipment_locations.get(eq.id)

                if existing_install:
                    if not existing_install.document_id:
                        existing_install.document_id = doc.id
                    existing_install.tube_pressure_install = tube_p
                    existing_install.line_pressure_install = line_p
                    if eq_location:
                        existing_install.installation_location = eq_location
                else:
                    new_installation = EquipmentInstallation(
                        equipment_id=eq.id,
                        well_id=well.id,
                        document_id=doc.id,
                        installed_at=event_datetime,
                        tube_pressure_install=tube_p,
                        line_pressure_install=line_p,
                        installation_location=eq_location,
                    )
                    db.add(new_installation)
            else:
                # Демонтаж
                eq.status = "available"
                eq.current_location = "Склад"

                installation = (
                    db.query(EquipmentInstallation)
                    .filter(
                        EquipmentInstallation.equipment_id == eq.id,
                        EquipmentInstallation.well_id == well.id,
                        EquipmentInstallation.removed_at.is_(None)
                    )
                    .first()
                )
                if installation:
                    installation.removed_at = event_datetime
                    installation.tube_pressure_remove = tube_p
                    installation.line_pressure_remove = line_p

    return doc


def _next_doc_number(db: Session, doc_type_code: str, well_number: str) -> str:
    """Генерация номера: АУО-51-202601-001 или АДО-51-202601-001"""
    prefix_map = {
        "equipment_install": "АУО",
        "equipment_remove": "АДО",
    }
    prefix = prefix_map.get(doc_type_code, "ОБ")

    now = datetime.now()
    year_month = now.strftime("%Y%m")

    pattern = f"{prefix}-{well_number}-{year_month}-%"

    last_doc = (
        db.query(Document)
        .filter(Document.doc_number.like(pattern))
        .order_by(Document.doc_number.desc())
        .first()
    )

    if last_doc and last_doc.doc_number:
        parts = last_doc.doc_number.split("-")
        if len(parts) == 4:
            try:
                last_seq = int(parts[3])
                next_seq = last_seq + 1
            except:
                next_seq = 1
        else:
            next_seq = 1
    else:
        next_seq = 1

    return f"{prefix}-{well_number}-{year_month}-{next_seq:03d}"


def _tex_escape(s) -> str:
    """Escape special LaTeX characters"""
    if s is None:
        return "—"
    s = str(s)
    s = s.replace("\\", r"\textbackslash{}")
    s = s.replace("&", r"\&")
    s = s.replace("%", r"\%")
    s = s.replace("$", r"\$")
    s = s.replace("#", r"\#")
    s = s.replace("_", r"\_")
    s = s.replace("{", r"\{")
    s = s.replace("}", r"\}")
    s = s.replace("~", r"\textasciitilde{}")
    s = s.replace("^", r"\textasciicircum{}")
    return s


# ======================================================================================
# API: Получение давлений
# ======================================================================================

@router.get("/api/equipment/pressure")
def get_pressure_api(
    well_id: int = Query(...),
    event_dt: str = Query(...),
    db: Session = Depends(get_db),
):
    """API для получения давлений с умным поиском"""
    try:
        dt = datetime.fromisoformat(event_dt)
    except:
        return JSONResponse({
            "tube_pressure": None,
            "line_pressure": None,
            "source_desc": None
        })

    # Получаем скважину
    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return JSONResponse({
            "tube_pressure": None,
            "line_pressure": None,
            "source_desc": "Скважина не найдена"
        })

    # Умный поиск давлений
    pressure_data = _get_pressure_smart(db, str(well.number), dt, well_id=well.id)

    return JSONResponse({
        "tube_pressure": pressure_data["tube_pressure"],
        "line_pressure": pressure_data["line_pressure"],
        "source_type": pressure_data["source_type"],
        "source_time": pressure_data["source_time"].isoformat() if pressure_data["source_time"] else None,
        "source_desc": pressure_data["source_desc"],
    })


# ======================================================================================
# GET: Форма создания акта
# ======================================================================================

@router.get("/documents/equipment/new", response_class=HTMLResponse)
def equipment_doc_new(
    request: Request,
    db: Session = Depends(get_db),
    well_id: int | None = None,
    kind: str | None = None,
):
    """Форма создания акта"""
    wells = db.query(Well).order_by(Well.number.asc()).all()

    dt_install, dt_removal = _ensure_doc_types(db)

    # Если скважина выбрана, но kind не указан — ставим install по умолчанию
    if well_id and not kind:
        kind = "install"

    equipment_classes = []
    pressure_data = {
        "tube_pressure": None,
        "line_pressure": None,
        "source_desc": None,
    }

    if well_id and kind:
        from collections import defaultdict

        well = db.query(Well).filter(Well.id == well_id).first()
        if not well:
            raise HTTPException(status_code=404, detail="Well not found")

        # Получаем давления
        pressure_data = _get_pressure_smart(db, str(well.number), datetime.now(), well_id=well.id)

        if kind == "install":
            # Для монтажа: ВСЁ оборудование
            all_equipment = (
                db.query(Equipment)
                .filter(Equipment.deleted_at.is_(None))
                .order_by(Equipment.name.asc(), Equipment.serial_number.asc())
                .all()
            )

            # Проверяем для каждого оборудования, на какой скважине оно установлено
            for eq in all_equipment:
                eq._installed_on_same_well = False
                eq._installed_on_other_well = False
                eq._installed_well_number = None
                eq._has_existing_doc = False
                eq._installation_location = None
                eq._installed_since_display = None

                if eq.status == 'installed':
                    active_install = (
                        db.query(EquipmentInstallation)
                        .filter(
                            EquipmentInstallation.equipment_id == eq.id,
                            EquipmentInstallation.removed_at.is_(None)
                        )
                        .first()
                    )
                    if active_install:
                        eq._installation_location = active_install.installation_location

                        if active_install.well_id == well_id:
                            eq._installed_on_same_well = True
                            eq._installed_well_number = well.number
                            if active_install.document_id:
                                eq._has_existing_doc = True
                        else:
                            eq._installed_on_other_well = True
                            other_well = db.query(Well).filter(Well.id == active_install.well_id).first()
                            eq._installed_well_number = other_well.number if other_well else active_install.well_id
                            if active_install.installed_at:
                                eq._installed_since_display = active_install.installed_at.strftime("%d.%m.%Y")
        else:
            # ИСПРАВЛЕНО: Для демонтажа ищем по current_location
            # Ищем оборудование где current_location содержит номер скважины
            location_pattern = f"%{well.number}%"

            all_equipment = (
                db.query(Equipment)
                .filter(Equipment.deleted_at.is_(None))
                .filter(Equipment.status == "installed")
                .filter(Equipment.current_location.ilike(location_pattern))
                .order_by(Equipment.name.asc(), Equipment.serial_number.asc())
                .all()
            )

            # Для демонтажа добавляем _installation_location из активной установки
            for eq in all_equipment:
                eq._installation_location = None
                active_install = (
                    db.query(EquipmentInstallation)
                    .filter(
                        EquipmentInstallation.equipment_id == eq.id,
                        EquipmentInstallation.well_id == well_id,
                        EquipmentInstallation.removed_at.is_(None)
                    )
                    .first()
                )
                if active_install:
                    eq._installation_location = active_install.installation_location

        # Загружаем историю установок для каждого оборудования
        for eq in all_equipment:
            history_rows = (
                db.query(EquipmentInstallation)
                .filter(EquipmentInstallation.equipment_id == eq.id)
                .order_by(EquipmentInstallation.installed_at.desc())
                .limit(10)
                .all()
            )
            eq._install_history = []
            for h in history_rows:
                hw = db.query(Well).filter(Well.id == h.well_id).first()
                eq._install_history.append({
                    "well_number": hw.number if hw else h.well_id,
                    "installed_at_display": h.installed_at.strftime("%d.%m.%Y %H:%M") if h.installed_at else "—",
                    "installed_at_iso": h.installed_at.strftime("%Y-%m-%dT%H:%M") if h.installed_at else "",
                    "removed_at_display": h.removed_at.strftime("%d.%m.%Y %H:%M") if h.removed_at else "—",
                    "installation_location": h.installation_location or "—",
                    "document_id": h.document_id,
                    "is_active": h.removed_at is None,
                })

        # Группируем по названию
        grouped = defaultdict(list)
        for eq in all_equipment:
            grouped[eq.name].append(eq)

        for class_name, items in sorted(grouped.items()):
            available_count = sum(1 for eq in items if eq.status == 'available')
            equipment_classes.append({
                "name": class_name,
                "items": items,
                "total": len(items),
                "available": available_count
            })

    # --- Кандидаты для поля «Дата и время» ---
    _evt_labels = {
        "equip": "Установка оборудования",
        "pressure": "Замер давления",
        "reagent": "Вброс реагента",
        "purge": "Продувка скважины",
    }
    _priority = ("equip", "pressure", "reagent", "purge")

    first_events: list[dict] = []
    last_events: list[dict] = []
    install_dates: list[dict] = []

    if well_id:
        well_obj = db.query(Well).filter(Well.id == well_id).first()
        if well_obj:
            well_num_str = str(well_obj.number)

            def _collect(order: str) -> list[dict]:
                sort = Event.event_time.asc() if order == "asc" else Event.event_time.desc()
                result: list[dict] = []
                seen: set[str] = set()
                for etype in _priority:
                    evt = (
                        db.query(Event)
                        .filter(Event.well == well_num_str, Event.event_type == etype)
                        .order_by(sort)
                        .first()
                    )
                    if evt:
                        seen.add(etype)
                        result.append({
                            "dt_iso": evt.event_time.strftime("%Y-%m-%dT%H:%M"),
                            "dt_display": evt.event_time.strftime("%d.%m.%Y %H:%M"),
                            "label": _evt_labels.get(etype, etype),
                            "desc": (evt.description or "")[:80],
                        })
                if len(result) < 4:
                    others = (
                        db.query(Event)
                        .filter(
                            Event.well == well_num_str,
                            Event.event_type.notin_(list(seen)) if seen else True,
                        )
                        .order_by(sort)
                        .limit(4 - len(result))
                        .all()
                    )
                    for evt in others:
                        et = evt.event_type or "other"
                        result.append({
                            "dt_iso": evt.event_time.strftime("%Y-%m-%dT%H:%M"),
                            "dt_display": evt.event_time.strftime("%d.%m.%Y %H:%M"),
                            "label": _evt_labels.get(et, et),
                            "desc": (evt.description or "")[:80],
                        })
                return result

            first_events = _collect("asc")
            last_events = _collect("desc")

            # Даты из таблицы установок оборудования на этой скважине
            installations = (
                db.query(EquipmentInstallation)
                .join(Equipment, Equipment.id == EquipmentInstallation.equipment_id)
                .filter(EquipmentInstallation.well_id == well_id)
                .order_by(EquipmentInstallation.installed_at.desc())
                .limit(6)
                .all()
            )
            for inst in installations:
                eq = inst.equipment
                eq_label = f"{eq.name} {eq.serial_number}" if eq else f"ID {inst.equipment_id}"
                if inst.installed_at:
                    install_dates.append({
                        "dt_iso": inst.installed_at.strftime("%Y-%m-%dT%H:%M"),
                        "dt_display": inst.installed_at.strftime("%d.%m.%Y %H:%M"),
                        "label": "Монтаж",
                        "desc": eq_label,
                    })
                if inst.removed_at:
                    install_dates.append({
                        "dt_iso": inst.removed_at.strftime("%Y-%m-%dT%H:%M"),
                        "dt_display": inst.removed_at.strftime("%d.%m.%Y %H:%M"),
                        "label": "Демонтаж",
                        "desc": eq_label,
                    })

    return templates.TemplateResponse(
        "documents/equipment_new.html",
        {
            **base_context(request),
            "wells": wells,
            "equipment_classes": equipment_classes,
            "dt_install": dt_install,
            "dt_removal": dt_removal,
            "well_id": well_id,
            "kind": kind or "install",
            "auto_tube_pressure": pressure_data.get("tube_pressure"),
            "auto_line_pressure": pressure_data.get("line_pressure"),
            "pressure_source_desc": pressure_data.get("source_desc"),
            # Кандидаты дат
            "first_events": first_events,
            "last_events": last_events,
            "install_dates": install_dates,
        },
    )


# ======================================================================================
# POST: Создание акта
# ======================================================================================

@router.post("/documents/equipment/create")
async def equipment_doc_create(
    request: Request,
    db: Session = Depends(get_db),
    doc_type_id: int = Form(...),
    well_id: int = Form(...),
    kind: str = Form(...),
    event_dt: str = Form(...),
    equipment_ids: List[int] = Form(...),
    tube_pressure: str = Form(None),
    line_pressure: str = Form(None),
    contract_number: str = Form(...),
    territory_state: str = Form(""),
    equipment_condition: str = Form("working"),  # "working" или "not_working"
    note: str = Form(None),
    on_duplicate: str = Form(""),   # "" | "overwrite" | "new"
):
    """Создание акта монтажа/демонтажа.

    Если на эту скважину, тип и дату акт уже есть, генератор не создаёт молча
    второй документ (так копились дубли): возвращает страницу выбора —
    перезаписать существующий или всё-таки завести новый. Подписанные и
    отправленные акты перезаписи не подлежат.
    """
    # Получаем все данные формы для извлечения location_{eq_id}
    form_data = await request.form()
    equipment_locations = {}
    for key, value in form_data.multi_items():
        if key.startswith("location_") and value:
            try:
                eq_id = int(key.replace("location_", ""))
                equipment_locations[eq_id] = value
            except ValueError:
                pass

    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        raise HTTPException(status_code=404, detail="Well not found")

    event_datetime = _parse_dt(event_dt, "event_dt")
    tube_p = _to_float_or_none(tube_pressure)
    line_p = _to_float_or_none(line_pressure)

    # Определяем, есть ли оборудование с другой скважины (document-only)
    skip_ids: set[int] = set()
    if kind == "install":
        for eq_id in equipment_ids:
            active = (
                db.query(EquipmentInstallation)
                .filter(
                    EquipmentInstallation.equipment_id == eq_id,
                    EquipmentInstallation.removed_at.is_(None),
                    EquipmentInstallation.well_id != well_id,
                )
                .first()
            )
            if active:
                skip_ids.add(eq_id)

    # ── акт на эту скважину/тип/дату уже существует? ──────────────────────
    # Раньше генератор молча заводил второй документ — так копились дубли
    # (скв 13: пять актов демонтажа на 12.07.2026). Теперь спрашиваем.
    act_date_str = event_datetime.strftime("%Y-%m-%d")
    existing = [
        d for d in db.query(Document).filter(
            Document.doc_type_id == doc_type_id,
            Document.well_id == well.id,
            Document.deleted_at.is_(None),
        ).all()
        if (d.meta or {}).get("act_date") == act_date_str
    ]
    if existing and on_duplicate not in ("overwrite", "new"):
        return duplicate_choice_page(
            title="Акт за эту дату уже существует",
            intro_html=f"<p>Скважина №{well.number}, дата {act_date_str}:</p>",
            existing=existing,
            row_fmt=lambda d: (
                f"<b>{d.doc_number}</b> — позиций: "
                f"{len((d.meta or {}).get('equipment_items') or [])}, статус: {d.status}"
            ),
            action_url="/documents/equipment/create",
            hidden_fields=[
                (k, v) for k, v in form_data.multi_items() if k != "on_duplicate"
            ],
            noun="акт",
            btn_new_label="Создать новый акт",
        )

    overwrite_target = None
    if existing and on_duplicate == "overwrite":
        overwrite_target = pick_overwrite_target(
            existing,
            forbid_message="Существующий акт подписан или отправлен — перезапись запрещена",
        )

    # Создаём акт через общий helper
    doc = _build_act_draft(
        db,
        kind=kind,
        well=well,
        equipment_ids=equipment_ids,
        event_datetime=event_datetime,
        tube_p=tube_p,
        line_p=line_p,
        contract_number=contract_number,
        note=note,
        equipment_locations=equipment_locations,
        equipment_condition=equipment_condition,
        territory_state=territory_state,
        skip_installation_changes=bool(skip_ids),
        created_by="web",
    )

    # Перезапись: переносим содержимое в существующий акт, новый удаляем,
    # чтобы номер и ссылки на прежний документ не «поехали».
    if overwrite_target is not None:
        overwrite_target.meta = doc.meta
        overwrite_target.pdf_filename = None
        db.query(EquipmentInstallation).filter(
            EquipmentInstallation.document_id == doc.id).update(
            {"document_id": overwrite_target.id}, synchronize_session=False)
        db.delete(doc)
        doc = overwrite_target

    db.commit()

    # Ретро-бэкфилл pressure_raw для LoRa-датчиков, установленных задним числом
    if kind == "install" and not skip_ids:
        try:
            from backend.services.pressure_backfill_service import maybe_backfill_after_install
            for eq_id in equipment_ids:
                eq = db.query(Equipment).filter(Equipment.id == eq_id).first()
                if eq and eq.serial_number:
                    maybe_backfill_after_install(
                        eq.serial_number, well_id, event_datetime,
                    )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                "backfill hook on equipment doc create failed: %s", e,
            )

    return RedirectResponse(url=f"/documents/equipment/{doc.id}", status_code=303)


# ======================================================================================
# GET: Просмотр акта
# ======================================================================================

@router.get("/documents/equipment/{doc_id}", response_class=HTMLResponse)
def equipment_doc_detail(
    doc_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Страница просмотра акта оборудования"""
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    equipment_items = []
    if doc.meta and "equipment_items" in doc.meta:
        for item in doc.meta["equipment_items"]:
            eq = db.query(Equipment).filter(Equipment.id == item.get("equipment_id")).first()
            equipment_items.append({
                "name": item.get("name"),
                "serial_number": item.get("serial_number"),
                "quantity": item.get("quantity", 1),
                "equipment": eq
            })

    return templates.TemplateResponse(
        "documents/equipment_detail.html",
        {
            **base_context(request),
            "doc": doc,
            "equipment_items": equipment_items,
        },
    )


# ======================================================================================
# POST: Генерация PDF
# ======================================================================================

@router.post("/documents/equipment/{doc_id}/generate-pdf")
def equipment_doc_generate_pdf(
    doc_id: int,
    db: Session = Depends(get_db),
):
    """Генерация PDF для акта оборудования"""
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.status not in ["draft", "generated"]:
        raise HTTPException(status_code=400, detail="Only drafts or generated documents can have PDF regenerated")

    meta = doc.meta or {}
    kind = meta.get("kind", "install")

    # Единый шаблон
    template_path = Path("backend/templates/latex/equipment_act.tex")
    if not template_path.exists():
        raise HTTPException(status_code=404, detail="Template equipment_act.tex not found")

    with open(template_path, "r", encoding="utf-8") as f:
        latex_source = f.read()

    well = doc.well
    event_dt = datetime.fromisoformat(meta.get("event_dt", datetime.now().isoformat()))

    # Условные переменные
    if kind == "install":
        act_title = "монтажа оборудования"
        action_verb = "установлено"
        action_context = "для проведения работ в рамках выполнения условий"

        # Текст о состоянии для монтажа
        condition_text = "Переданное оборудование находится в рабочем состоянии."
    else:
        act_title = "демонтажа оборудования"
        action_verb = "демонтировано"
        action_context = "использовавшееся для проведения работ в рамках выполнения условий"

        # Текст о состоянии для демонтажа
        equipment_condition = meta.get("equipment_condition", "working")
        condition_status = "рабочем" if equipment_condition == "working" else "нерабочем"

        condition_text = f"Демонтированное оборудование передано Подрядчику.\n\n"
        condition_text += f"На момент передачи оборудование находится в {condition_status} состоянии."

    # Замены
    replacements = {
        r"\VAR{act_number}": doc.doc_number or "—",
        r"\VAR{act_title}": act_title,
        r"\VAR{act_date}": event_dt.strftime("%d.%m.%Y"),
        r"\VAR{event_date}": event_dt.strftime("%d.%m.%Y"),
        r"\VAR{event_time}": event_dt.strftime("%H:%M"),
        r"\VAR{well_number}": str(well.number) if well else "—",
        r"\VAR{action_verb}": action_verb,
        r"\VAR{action_context}": action_context,
        r"\VAR{contract_number}": _tex_escape(meta.get("contract_number", "—")),
        r"\VAR{tube_pressure}": str(meta.get("tube_pressure") or "—"),
        r"\VAR{line_pressure}": str(meta.get("line_pressure") or "—"),
        r"\VAR{note}": _tex_escape(meta.get("note") or "—"),
    }

    for old, new in replacements.items():
        latex_source = latex_source.replace(old, new)

    # Таблица оборудования
    equipment_rows = []
    for idx, item in enumerate(meta.get("equipment_items", []), 1):
        # Объединяем тип и название: "SMOD — Твердый пенообразователь"
        eq_type = item.get('equipment_type') or ''
        name = item.get('name') or ''
        if eq_type and name:
            type_name = _tex_escape(f"{eq_type} — {name}")
        elif eq_type:
            type_name = _tex_escape(eq_type)
        elif name:
            type_name = _tex_escape(name)
        else:
            type_name = "—"

        serial = _tex_escape(item.get('serial_number', '—'))
        location = _tex_escape(item.get('installation_location', '—'))
        qty = item.get('quantity', 1)
        row = f"{idx} & {type_name} & {serial} & {location} & {qty} \\\\\n\\hline"
        equipment_rows.append(row)

    equipment_table = "\n".join(equipment_rows) if equipment_rows else "— & — & — & — & — \\\\\n\\hline"

    # Заменяем всю секцию между маркерами
    # Разбиваем по началу, находим конец, и вставляем таблицу
    start_marker = "%%% EQUIPMENT_START"
    end_marker = "%%% EQUIPMENT_END"

    if start_marker in latex_source and end_marker in latex_source:
        before = latex_source.split(start_marker)[0]
        after = latex_source.split(end_marker)[1]
        latex_source = f"{before}{start_marker}\n{equipment_table}\n{end_marker}{after}"
    else:
        raise HTTPException(status_code=500, detail="EQUIPMENT markers not found in template")

    # Заменяем секцию с текстом о состоянии оборудования
    condition_start = "%%% CONDITION_TEXT_START"
    condition_end = "%%% CONDITION_TEXT_END"

    if condition_start in latex_source and condition_end in latex_source:
        before = latex_source.split(condition_start)[0]
        after = latex_source.split(condition_end)[1]
        latex_source = f"{before}{condition_start}\n{condition_text}\n{condition_end}{after}"
    else:
        raise HTTPException(status_code=500, detail="CONDITION_TEXT markers not found in template")

    # Директория
    output_dir = Path("backend/static/generated/pdf")
    output_dir.mkdir(parents=True, exist_ok=True)

    # Транслитерация имени
    safe_name = _safe_filename(doc.doc_number or f"doc_{doc.id}")
    tex_file = output_dir / f"{safe_name}.tex"

    with open(tex_file, "w", encoding="utf-8") as f:
        f.write(latex_source)

    # Компиляция (close_fds=False + без cwd= → posix_spawn, избегаем SIGSEGV)
    try:
        result = subprocess.run(
            [
                _find_xelatex(),
                "-interaction=nonstopmode",
                "-halt-on-error",
                f"-output-directory={output_dir.resolve()}",
                str(tex_file.resolve()),
            ],
            capture_output=True,
            timeout=60,
            close_fds=False,
        )

        if result.returncode != 0:
            # Читаем лог-файл для детальной информации
            log_file = output_dir / f"{safe_name}.log"
            log_content = ""
            if log_file.exists():
                log_content = log_file.read_text(encoding="utf-8", errors="ignore")

            # Также выводим в консоль для отладки
            print("="*80)
            print("LaTeX compilation FAILED")
            print("="*80)
            print("STDOUT:")
            print(result.stdout)
            print("-"*80)
            print("STDERR:")
            print(result.stderr)
            print("-"*80)
            if log_content:
                print("LOG FILE (last 3000 chars):")
                print(log_content[-3000:])
            print("="*80)

            raise HTTPException(
                status_code=500,
                detail=f"LaTeX compilation failed.\n\nSTDOUT:\n{result.stdout}\n\nSTDERR:\n{result.stderr}\n\nLOG:\n{log_content[-3000:]}"
            )

    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="LaTeX compilation timeout")

    doc.pdf_filename = f"generated/pdf/{safe_name}.pdf"
    doc.latex_source = latex_source
    doc.status = "generated"
    db.commit()

    return RedirectResponse(url=f"/documents/equipment/{doc.id}", status_code=303)


# ======================================================================================
# POST: Подписание
# ======================================================================================

@router.post("/documents/equipment/{doc_id}/sign")
def equipment_doc_sign(
    doc_id: int,
    db: Session = Depends(get_db),
    signer_name: str = Form(""),
    signer_position: str = Form(""),
):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.status != "generated":
        raise HTTPException(status_code=400, detail="Only generated documents can be signed")

    doc.status = "signed"
    doc.signed_at = datetime.now()
    doc.signed_by_name = signer_name.strip() or "Представитель Заказчика"
    doc.signed_by_position = signer_position.strip() or None
    db.commit()

    return RedirectResponse(url=f"/documents/equipment/{doc.id}", status_code=303)


# ======================================================================================
# POST: Изменение статуса
# ======================================================================================

@router.post("/documents/equipment/{doc_id}/change-status")
def equipment_doc_change_status(
    doc_id: int,
    db: Session = Depends(get_db),
    new_status: str = Form(...),
):
    """Изменение статуса документа (для канбана)"""
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    # Разрешённые переходы
    allowed_transitions = {
        "draft": ["generated"],
        "generated": ["draft", "signed"],  # Можно вернуть в черновик для редактирования
        "signed": ["sent", "archived"],
        "sent": ["archived"],
        "archived": ["signed"],
    }

    current_status = doc.status
    if new_status not in allowed_transitions.get(current_status, []):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot change status from {current_status} to {new_status}"
        )

    # Обновляем статус
    doc.status = new_status

    # Если возвращаем из архива - убираем дату архивации
    if new_status == "signed" and current_status == "archived":
        if hasattr(doc, 'archived_at'):
            doc.archived_at = None

    # Если архивируем - ставим дату
    if new_status == "archived":
        if hasattr(doc, 'archived_at'):
            doc.archived_at = datetime.now()

    db.commit()

    return RedirectResponse(url=f"/documents/equipment/{doc.id}", status_code=303)


# ======================================================================================
# GET: Редактирование
# ======================================================================================

@router.get("/documents/equipment/{doc_id}/edit", response_class=HTMLResponse)
def equipment_doc_edit(
    doc_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.status != "draft":
        raise HTTPException(status_code=400, detail="Only drafts can be edited")

    meta = doc.meta or {}
    kind = meta.get('kind', 'install')
    return RedirectResponse(url=f"/documents/equipment/new?well_id={doc.well_id}&kind={kind}")


# ======================================================================================
# POST: Удаление
# ======================================================================================

@router.post("/documents/equipment/{doc_id}/delete")
def equipment_doc_delete(
    doc_id: int,
    db: Session = Depends(get_db),
):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    # Для черновиков - возвращаем оборудование в статус "available"
    if doc.status == "draft" and doc.meta and "equipment_items" in doc.meta:
        kind = doc.meta.get("kind", "install")

        for item in doc.meta["equipment_items"]:
            eq_id = item.get("equipment_id")
            if not eq_id:
                continue

            eq = db.query(Equipment).filter(Equipment.id == eq_id).first()
            if not eq:
                continue

            if kind == "install":
                eq.status = "available"
                eq.current_location = "Склад"

                db.query(EquipmentInstallation).filter(
                    EquipmentInstallation.document_id == doc.id
                ).delete()

    db.delete(doc)
    db.commit()

    return RedirectResponse(url="/documents", status_code=303)


# ======================================================================================
# POST: API добавления оборудования
# ======================================================================================

@router.post("/api/equipment/add")
async def add_equipment_api(
    request: Request,
    db: Session = Depends(get_db),
):
    data = await request.json()

    name = data.get("name")
    serial_number = data.get("serial_number")
    manufacturer = data.get("manufacturer", "")

    if not name or not serial_number:
        raise HTTPException(status_code=400, detail="Name and serial required")

    existing = db.query(Equipment).filter(Equipment.serial_number == serial_number).first()
    if existing:
        raise HTTPException(status_code=400, detail="Serial number already exists")

    equipment = Equipment(
        name=name,
        serial_number=serial_number,
        manufacturer=manufacturer,
        status="available",
        current_location="Склад"
    )

    db.add(equipment)
    db.commit()
    db.refresh(equipment)

    return {"success": True, "id": equipment.id}