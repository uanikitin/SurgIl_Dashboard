from __future__ import annotations

from datetime import datetime, date, time
from calendar import monthrange
from typing import Iterable

import sqlalchemy as sa
from sqlalchemy.orm import Session

from backend.documents.models import Document, DocumentItem
from backend.models.wells import Well
from backend.models.reagent_catalog import ReagentCatalog

# Если у тебя события реагентов лежат в таблице events:
from backend.models.events import Event  # <-- поправь импорт под свой проект

from backend.models.well_status import WellStatus

# Этап скважины на дату (правило дня перехода) — см. doc_control_service.
from backend.services.doc_control_service import _resolve_well_stage, STAGES


def stage_at_moment(db: Session, well_id: int, ts: datetime) -> str | None:
    """Этап скважины на МОМЕНТ вброса (не на календарный день).

    Для суток в финансовых актах день перехода целиком относится к новому
    статусу (`_resolve_well_stage`). Для отдельного вброса это неверно:
    скв 136, 13.07.2026 — Оптимизация шла до 21:43, вбросы в 09:50–15:05
    были ещё в Оптимизации, но по дневному правилу весь день уходил в
    «Не обслуживается» и в акте появлялся прочерк. Здесь сравниваем время.

    Если на момент вброса скважина всё же не в одном из трёх этапов (Простой,
    «Не обслуживается», нет записи) — прочерка в акте быть не должно: вброс
    относим к БЛИЖАЙШЕМУ по времени этапу, сначала к предыдущему (работы
    только что шли), иначе к следующему.
    """
    st = status_at_moment(db, well_id, ts)
    if st in STAGES:
        return st
    if not well_id or ts is None:
        return None
    prev = (db.query(WellStatus)
            .filter(WellStatus.well_id == well_id, WellStatus.status.in_(STAGES),
                    WellStatus.dt_start <= ts)
            .order_by(WellStatus.dt_start.desc()).first())
    if prev:
        return prev.status
    nxt = (db.query(WellStatus)
           .filter(WellStatus.well_id == well_id, WellStatus.status.in_(STAGES),
                   WellStatus.dt_start > ts)
           .order_by(WellStatus.dt_start.asc()).first())
    return nxt.status if nxt else None


def status_at_moment(db: Session, well_id: int, ts: datetime) -> str | None:
    """Сырой статус скважины (любой, включая «Простой») на момент времени."""
    if not well_id or ts is None:
        return None
    st = (db.query(WellStatus)
          .filter(WellStatus.well_id == well_id,
                  WellStatus.dt_start <= ts,
                  sa.or_(WellStatus.dt_end.is_(None), WellStatus.dt_end > ts))
          .order_by(WellStatus.dt_start.desc())
          .first())
    return st.status if st else None


def _dt_range_for_month(year: int, month: int) -> tuple[datetime, datetime]:
    last_day = monthrange(year, month)[1]
    dt_from = datetime.combine(date(year, month, 1), time.min)
    dt_to = datetime.combine(date(year, month, last_day), time.max)
    return dt_from, dt_to


# --- Группа реагента (пенный/ингибирующий) — ТЗ B2 ---

WORK_TYPE_FOAM = "Дозирование пенного реагента"
WORK_TYPE_INHIBITOR = "Дозирование ингибирующего реагента"

_GROUP_LABEL_RU = {"foam": "Пенные реагенты", "inhibitor": "Ингибирующие реагенты"}

# Реагент, которого нет в reagent_catalog (или без указанной act_group),
# считается пенным по умолчанию — в каталоге пенных 15 наименований против
# 2 ингибирующих (Super Foam, Antifreeze), см. ТЗ B2.
_DEFAULT_REAGENT_GROUP = "foam"


def load_reagent_group_map(db: Session) -> dict[str, str]:
    """name(lower,strip) -> act_group ('foam'|'inhibitor') из reagent_catalog."""
    rows = (
        db.query(ReagentCatalog.name, ReagentCatalog.act_group)
        .filter(ReagentCatalog.act_group.in_(("foam", "inhibitor")))
        .all()
    )
    return {(name or "").strip().lower(): grp for name, grp in rows if name}


def resolve_reagent_group(reagent_name: str | None, group_map: dict[str, str]) -> str:
    """Группа реагента по reagent_catalog.act_group (см. _DEFAULT_REAGENT_GROUP)."""
    key = (reagent_name or "").strip().lower()
    return group_map.get(key, _DEFAULT_REAGENT_GROUP)


def work_type_label(group: str) -> str:
    """Формулировка «Вид работ» для строки акта (ед. число, ТЗ B2)."""
    return WORK_TYPE_INHIBITOR if group == "inhibitor" else WORK_TYPE_FOAM


def group_label_ru(group: str) -> str:
    """Заголовок группы для сводного акта (Часть A)."""
    return _GROUP_LABEL_RU.get(group, _GROUP_LABEL_RU["foam"])


def get_monthly_dosing_events(db: Session, year: int, month: int) -> list[Event]:
    """Все события дозирования реагента за месяц по ВСЕМ скважинам.

    Тот же фильтр событий, что в get_wells_with_events (reagent IS NOT NULL,
    непустая строка, event_time в границах месяца) — переиспользуется для
    сводного акта дозирования (Часть A ТЗ), третий вариант выборки не пишем.
    """
    dt_from, dt_to = _dt_range_for_month(year, month)
    return (
        db.query(Event)
        .filter(Event.event_time >= dt_from)
        .filter(Event.event_time <= dt_to)
        .filter(Event.reagent.isnot(None))
        .filter(sa.func.length(sa.cast(Event.reagent, sa.String)) > 0)
        .order_by(Event.well.asc(), Event.event_time.asc())
        .all()
    )


def refill_reagent_expense_items(
    db: Session,
    doc_id: int,
    *,
    allowed_statuses: Iterable[str] | None = None,
    source: str = "events",  # на будущее можно сделать "reagent_supplies"
) -> int:
    """
    Пересобирает строки акта расхода реагентов:
    - удаляет старые document_items
    - выбирает события за период
    - учитывает статусы (если используешь интервалы статусов)
    - вставляет строки по порядку времени
    Возвращает число добавленных строк.
    """
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise ValueError("Document not found")

    if not doc.well_id:
        raise ValueError("Document has no well_id")

    if not doc.period_year or not doc.period_month:
        raise ValueError("Document has no period")

    year = int(doc.period_year)
    month = int(doc.period_month)
    dt_from, dt_to = _dt_range_for_month(year, month)

    # 1) чистим старые строки
    db.query(DocumentItem).filter(DocumentItem.document_id == doc_id).delete()
    db.flush()

    # 2) выбираем события реагентов
    # Предположение: в Event есть поля:
    # - well_id (или well как строка) -> поправим при необходимости
    # - event_time
    # - reagent (название)
    # - qty (кол-во)
    # - stage (этап)
    q = db.query(Event).filter(
        Event.event_time >= dt_from,
        Event.event_time <= dt_to,
    )

    # Привязка к скважине: предпочитаем well_id, иначе по строковому well
    w = db.query(Well).filter(Well.id == doc.well_id).first()
    if not w:
        raise ValueError("Well not found for document")
    if hasattr(Event, "well_id"):
        q = q.filter(Event.well_id == doc.well_id)
    else:
        # fallback: сравним по номеру скважины
        q = q.filter(sa.cast(Event.well, sa.String) == sa.cast(w.number, sa.String))

    # События реагента: минимальный фильтр
    if hasattr(Event, "reagent"):
        q = q.filter(Event.reagent.isnot(None)).filter(sa.func.length(sa.cast(Event.reagent, sa.String)) > 0)
    if hasattr(Event, "qty"):
        q = q.filter(Event.qty.isnot(None)).filter(Event.qty > 0)

    events = q.order_by(Event.event_time.asc()).all()

    group_map = load_reagent_group_map(db)

    # 3) пишем document_items.
    # Этап (ТЗ B1) — реальный этап СКВАЖИНЫ на дату вброса (Наблюдение/
    # Адаптация/Оптимизация), не сырой Event.stage/geo_status (там статус
    # доставки телеграм-события, а не этап скважины — источник «мусора»
    # received/success/timeout/skipped/error). allowed_statuses теперь
    # сверяется с этим же резолвленным этапом.
    line = 1
    for e in events:
        ev_dt = getattr(e, "event_time", None)
        ev_date = ev_dt.date() if ev_dt else None
        stage = (_resolve_well_stage(db, doc.well_id, ev_date) if ev_date else None) or "—"

        if allowed_statuses and stage not in set(allowed_statuses):
            continue

        reagent_name = (getattr(e, "reagent", None) or "").strip()
        group = resolve_reagent_group(reagent_name, group_map)

        item = DocumentItem(
            document_id=doc_id,
            line_number=line,
            work_type=work_type_label(group),
            event_time=ev_dt,
            event_time_str=ev_dt.strftime("%d.%m.%Y %H:%M") if ev_dt else None,
            quantity=int(getattr(e, "qty", 1) or 1),
            reagent_name=reagent_name or None,
            stage=stage,
            event_id=getattr(e, "id", None),
            notes=None,
        )
        db.add(item)
        line += 1

    db.flush()
    return line - 1


def get_wells_with_events(db: Session, year: int, month: int) -> list[int]:
    """
    Возвращает список well_id скважин, у которых есть реагентные события за указанный месяц.
    Реагентное событие = запись в events с reagent IS NOT NULL и qty > 0.
    """
    dt_from, dt_to = _dt_range_for_month(year, month)

    # Получаем список номеров скважин (строковые) с реагентными событиями
    well_numbers_rows = (
        db.query(Event.well)
        .filter(Event.event_time >= dt_from)
        .filter(Event.event_time <= dt_to)
        .filter(Event.reagent.isnot(None))
        .filter(sa.func.length(sa.cast(Event.reagent, sa.String)) > 0)
        .distinct()
        .all()
    )

    well_numbers_set = {str(r[0]).strip() for r in well_numbers_rows if r and r[0]}

    if not well_numbers_set:
        return []

    # Конвертируем номера скважин в well_id
    wells = (
        db.query(Well.id)
        .filter(sa.cast(Well.number, sa.String).in_(well_numbers_set))
        .all()
    )

    return [w[0] for w in wells]