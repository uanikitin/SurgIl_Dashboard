"""
Сервис генерации отчёта об адаптации скважины.

Отчёт сравнивает два этапа работы скважины:
  - Наблюдение (должен быть закрыт)
  - Адаптация (может быть открыт — тогда берётся date.today())

Этап 1 (текущий): сбор данных, валидация, расчёт дельт, автовыводы.
Этапы 2-4: роутер, HTML-форма, LaTeX-шаблон, графики.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models.wells import Well
from backend.services.daily_report_service import (
    KUNGRAD_OFFSET,
    TEMP_DIR,
    _load_masked_hourly,
    _compute_month_flow_from_raw,
    _ensure_dirs,
    _robust_trend,
)

log = logging.getLogger(__name__)


STATUS_OBSERVATION = "Наблюдение"
STATUS_ADAPTATION = "Адаптация"

# Дефолтная длительность этапа адаптации при автодетекте (от первого вброса)
DEFAULT_ADAPT_DURATION_DAYS = 10


# ═══════════════════════════════════════════════════════════════════
# Обогащение событий данными из БД
# ═══════════════════════════════════════════════════════════════════

def _enrich_events_from_db(
    db: Session,
    events: list[dict],
    well_number: str,
) -> list[dict]:
    """Обогатить события данными из таблицы events.

    Для событий из snapshot, которые не содержат p_tube, p_line, reagent, qty,
    description — подтягиваем их из БД по времени события.

    Args:
        db: SQLAlchemy session
        events: список событий (из snapshot.adaptation.events_for_chart)
        well_number: номер скважины (строка)

    Returns:
        Обогащённый список событий (мутирует in-place и возвращает)
    """
    if not events:
        return events

    # Собираем все времена событий для одного запроса
    event_times = []
    for ev in events:
        t = ev.get("t") or ev.get("ts") or ev.get("event_time")
        if t:
            # Время в snapshot — в Kungrad-local (ISO string)
            event_times.append(str(t)[:19])  # YYYY-MM-DDTHH:MM:SS

    if not event_times:
        return events

    # Загружаем все события из БД для этой скважины и времён
    try:
        rows = db.execute(text("""
            SELECT
                TO_CHAR(event_time, 'YYYY-MM-DD"T"HH24:MI') as t,
                event_type, reagent, qty, description, p_tube, p_line
            FROM events
            WHERE well = :wno
              AND event_type IN ('purge', 'reagent', 'equip', 'other')
        """), {"wno": well_number}).fetchall()

        # Индексируем по времени (первые 16 символов: YYYY-MM-DDTHH:MM)
        db_events = {}
        for r in rows:
            key = str(r[0])[:16] if r[0] else None
            if key:
                db_events[key] = {
                    "event_type": r[1],
                    "reagent": r[2],
                    "qty": float(r[3]) if r[3] else None,
                    "description": r[4],
                    "p_tube": float(r[5]) if r[5] else None,
                    "p_line": float(r[6]) if r[6] else None,
                }

        # Обогащаем события
        for ev in events:
            t = ev.get("t") or ev.get("ts") or ev.get("event_time")
            if not t:
                continue
            key = str(t)[:16]
            if key in db_events:
                db_ev = db_events[key]
                # Добавляем только отсутствующие поля
                if ev.get("reagent") is None or ev.get("reagent") == "":
                    ev["reagent"] = db_ev.get("reagent") or ""
                if ev.get("qty") is None:
                    ev["qty"] = db_ev.get("qty")
                    ev["amount"] = db_ev.get("qty")
                if ev.get("description") is None or ev.get("description") == "":
                    ev["description"] = db_ev.get("description") or ""
                if ev.get("p_tube") is None:
                    ev["p_tube"] = db_ev.get("p_tube")
                if ev.get("p_line") is None:
                    ev["p_line"] = db_ev.get("p_line")
                # Обновляем label если пустой
                if not ev.get("label"):
                    ev["label"] = ev.get("reagent") or ev.get("description") or ""
    except Exception as e:
        log.warning("_enrich_events_from_db failed: %s", e)

    return events


# ═══════════════════════════════════════════════════════════════════
# Нормализация дат/времени
# ═══════════════════════════════════════════════════════════════════

def _to_dt(value, end_of_day: bool = False) -> datetime:
    """Привести date/datetime к datetime.

    - datetime → возвращаем как есть
    - date → combine с 00:00:00 (начало) или 23:59:59 (конец)
    - str (ISO) → парсим
    """
    if isinstance(value, datetime):
        # Убираем tzinfo если есть (работаем с naive Kungrad-local)
        if value.tzinfo is not None:
            value = value.replace(tzinfo=None)
        return value
    if isinstance(value, date):
        t = time(23, 59, 59) if end_of_day else time(0, 0)
        return datetime.combine(value, t)
    if isinstance(value, str):
        # Поддерживаем ISO: 'YYYY-MM-DD' или 'YYYY-MM-DDTHH:MM' или 'YYYY-MM-DDTHH:MM:SS'
        s = value.strip()
        if "T" in s or " " in s:
            return datetime.fromisoformat(s.replace(" ", "T"))
        d = date.fromisoformat(s)
        t = time(23, 59, 59) if end_of_day else time(0, 0)
        return datetime.combine(d, t)
    raise TypeError(f"Unsupported datetime value: {value!r}")


def _duration_hours(dt_from: datetime, dt_to: datetime) -> float:
    """Длительность в часах (может быть дробной)."""
    return max((dt_to - dt_from).total_seconds() / 3600.0, 0)


def _convert_chart_to_chart_data(chart: dict | None) -> list[dict] | None:
    """Конвертирует snapshot.chart (column-arrays) в chart_data (row-objects).

    snapshot.chart: {dates: [...], p_wellhead: [...], p_flowline: [...], ...}
    chart_data:     [{t: "...", p_tube: ..., p_line: ..., dp: ..., q: ...}, ...]
    """
    if not chart or not isinstance(chart, dict):
        return None
    dates = chart.get("dates") or []
    if not dates:
        return None

    p_wellhead = chart.get("p_wellhead") or []
    p_flowline = chart.get("p_flowline") or []
    dp = chart.get("dp") or []
    q_total = chart.get("q_gas_total") or chart.get("q") or []

    result = []
    for i, t in enumerate(dates):
        result.append({
            "t": t,
            "p_tube": p_wellhead[i] if i < len(p_wellhead) else None,
            "p_line": p_flowline[i] if i < len(p_flowline) else None,
            "dp": dp[i] if i < len(dp) else None,
            "q": q_total[i] if i < len(q_total) else None,
        })
    return result


def _calc_avg_from_chart(chart: dict | None, key: str) -> float | None:
    """Вычисляет среднее из chart column-array."""
    if not chart or not isinstance(chart, dict):
        return None
    values = chart.get(key) or []
    valid = [v for v in values if v is not None and isinstance(v, (int, float)) and v > 0]
    if not valid:
        return None
    return round(sum(valid) / len(valid), 4)


def _duration_days_str(dt_from: datetime, dt_to: datetime) -> str:
    """Человеко-читаемая длительность: '3 сут.' или '1 сут. 12 ч'."""
    hours = _duration_hours(dt_from, dt_to)
    days = int(hours // 24)
    rem_h = int(round(hours - days * 24))
    if rem_h == 24:
        days += 1
        rem_h = 0
    if days == 0:
        return f"{rem_h} ч"
    if rem_h == 0:
        return f"{days} сут."
    return f"{days} сут. {rem_h} ч"


# ═══════════════════════════════════════════════════════════════════
# Автодетект этапов по журналу событий
# ═══════════════════════════════════════════════════════════════════

def suggest_stages_from_events(
    db: Session, well_id: int,
    default_adapt_days: int = DEFAULT_ADAPT_DURATION_DAYS,
) -> dict[str, Any]:
    """Предложить даты этапов по событиям:

    - Этап наблюдения: от первого события установки оборудования
      (event_type='equip') до дня перед первым вбросом реагента.
    - Этап адаптации: от первого вброса реагента, длительностью
      default_adapt_days суток (но не позже сегодняшнего дня).

    Возвращает dict с ключами obs_from/obs_to/adapt_from/adapt_to (date | None)
    и rationale (краткое текстовое обоснование каждого источника).
    """
    well_no_row = db.execute(text(
        "SELECT number FROM wells WHERE id = :wid"
    ), {"wid": well_id}).fetchone()
    if not well_no_row:
        return {"ok": False, "error": f"Скважина id={well_id} не найдена"}
    well_no = str(well_no_row[0])

    # Первое событие оборудования (установка манометра и т.п.)
    equip_row = db.execute(text("""
        SELECT MIN(event_time) FROM events
        WHERE well = :wno AND event_type = 'equip'
    """), {"wno": well_no}).fetchone()
    equip_first = equip_row[0] if equip_row else None

    # Первый вброс реагента
    reagent_row = db.execute(text("""
        SELECT MIN(event_time) FROM events
        WHERE well = :wno AND event_type = 'reagent'
    """), {"wno": well_no}).fetchone()
    reagent_first = reagent_row[0] if reagent_row else None

    # Последнее событие (любое) — граница этапа
    last_row = db.execute(text("""
        SELECT MAX(event_time) FROM events
        WHERE well = :wno
    """), {"wno": well_no}).fetchone()
    last_event = last_row[0] if last_row else None

    rationale: dict[str, str] = {}
    result = {
        "obs_from": None, "obs_to": None,
        "adapt_from": None, "adapt_to": None,
        "rationale": rationale,
        "default_adapt_days": default_adapt_days,
    }

    if reagent_first:
        # Адаптация: от первого вброса + default_adapt_days (но не позже сейчас)
        now = datetime.now()
        adapt_from = reagent_first
        adapt_to_default = adapt_from + timedelta(days=default_adapt_days)
        adapt_to = min(adapt_to_default, now)
        # Если есть события после (вбросы продолжаются) — можно до последнего
        if last_event and last_event > adapt_from and last_event <= now:
            adapt_to = max(adapt_to, last_event)
        result["adapt_from"] = adapt_from
        result["adapt_to"] = adapt_to
        rationale["adapt_from"] = (
            f"первый вброс реагента: {adapt_from.strftime('%d.%m.%Y %H:%M')}"
        )
        rationale["adapt_to"] = (
            f"по умолчанию +{default_adapt_days} сут. или до последнего события "
            f"({adapt_to.strftime('%d.%m.%Y %H:%M')})"
        )

        # Наблюдение: от первого equip-события до момента первого вброса
        if equip_first and equip_first < reagent_first:
            result["obs_from"] = equip_first
            result["obs_to"] = reagent_first  # конец наблюдения = начало адаптации
            rationale["obs_from"] = (
                f"первое событие установки оборудования: "
                f"{equip_first.strftime('%d.%m.%Y %H:%M')}"
            )
            rationale["obs_to"] = (
                f"время первого вброса реагента: "
                f"{result['obs_to'].strftime('%d.%m.%Y %H:%M')}"
            )
        elif equip_first:
            # Оборудование установлено одновременно с вбросом — окно 1 час
            result["obs_from"] = equip_first
            result["obs_to"] = equip_first + timedelta(hours=1)
            rationale["obs_from"] = (
                f"установка оборудования и вброс почти одновременно "
                f"({equip_first.strftime('%d.%m.%Y %H:%M')}) — минимальное окно"
            )
    elif equip_first:
        # Вбросов нет — только наблюдение (от установки до сейчас)
        result["obs_from"] = equip_first
        result["obs_to"] = last_event or datetime.now()
        rationale["obs_from"] = (
            f"первое событие установки: "
            f"{equip_first.strftime('%d.%m.%Y %H:%M')}"
        )
        rationale["obs_to"] = "последнее событие или текущий момент"

    return result


# ═══════════════════════════════════════════════════════════════════
# Валидация этапов
# ═══════════════════════════════════════════════════════════════════

@dataclass
class StageValidation:
    """Результат валидации этапов скважины перед созданием отчёта."""
    ok: bool
    error: str | None = None       # блокирующая ошибка
    warnings: list[str] = None     # предупреждения (не блокирующие)
    obs_from: datetime | None = None
    obs_to: datetime | None = None
    adapt_from: datetime | None = None
    adapt_to: datetime | None = None
    obs_note: str | None = None
    adapt_note: str | None = None

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


def validate_stages(db: Session, well_id: int) -> StageValidation:
    """Проверить корректность этапов наблюдения/адаптации.

    Правила:
    1. Нет записи "Наблюдение" → блокировать.
    2. Есть "Наблюдение" без dt_end и нет "Адаптация" → блокировать.
    3. Есть "Наблюдение" без dt_end и есть "Адаптация" →
       закрыть наблюдение датой начала адаптации + warning.
    4. Даты перекрываются (adapt_from < obs_to) →
       укоротить obs_to = adapt_from - 1 день + warning.
    5. "Адаптация" без dt_end → взять date.today() + warning.
    """
    # Последние по dt_start записи обоих статусов.
    # Конвертируем TIMESTAMPTZ в naive Kungrad-local (UTC+5).
    obs_row = db.execute(text("""
        SELECT (dt_start AT TIME ZONE 'Asia/Tashkent')::timestamp,
               (dt_end   AT TIME ZONE 'Asia/Tashkent')::timestamp,
               note
        FROM well_status
        WHERE well_id = :wid AND status = :st
        ORDER BY dt_start DESC
        LIMIT 1
    """), {"wid": well_id, "st": STATUS_OBSERVATION}).fetchone()

    adapt_row = db.execute(text("""
        SELECT (dt_start AT TIME ZONE 'Asia/Tashkent')::timestamp,
               (dt_end   AT TIME ZONE 'Asia/Tashkent')::timestamp,
               note
        FROM well_status
        WHERE well_id = :wid AND status = :st
        ORDER BY dt_start DESC
        LIMIT 1
    """), {"wid": well_id, "st": STATUS_ADAPTATION}).fetchone()

    # Правило 1: нет наблюдения
    if not obs_row:
        return StageValidation(
            ok=False,
            error="У скважины нет этапа наблюдения в журнале статусов. Отчёт невозможен.",
        )

    # obs_from/obs_to/adapt_from/adapt_to — теперь datetime (или None)
    obs_from, obs_to, obs_note = obs_row[0], obs_row[1], obs_row[2]

    # Санация: dt_end < dt_start — очевидная ошибка в БД, трактуем как 1 сутки
    obs_reversed_warning: str | None = None
    if obs_to is not None and obs_to < obs_from:
        obs_reversed_warning = (
            f"В журнале статусов конец наблюдения "
            f"({obs_to.strftime('%d.%m.%Y %H:%M')}) раньше начала "
            f"({obs_from.strftime('%d.%m.%Y %H:%M')}). Используется 1 сутки."
        )
        obs_to = obs_from + timedelta(days=1)

    # Правила 2-3: наблюдение не закрыто
    if obs_to is None:
        if not adapt_row:
            return StageValidation(
                ok=False,
                error=(
                    "Этап наблюдения не закрыт и отсутствует этап адаптации. "
                    "Отчёт об адаптации не имеет смысла."
                ),
            )
        # Правило 3: автоматически закрыть наблюдение началом адаптации
        result = StageValidation(ok=True, obs_from=obs_from, obs_note=obs_note)
        if obs_reversed_warning:
            result.warnings.append(obs_reversed_warning)
        result.warnings.append(
            f"Этап наблюдения автоматически закрыт по началу адаптации "
            f"({adapt_row[0].strftime('%d.%m.%Y %H:%M')})."
        )
        # Гарантируем минимум 1 сутки (если adapt_from слишком рано)
        min_obs_to = obs_from + timedelta(hours=1)
        obs_to = max(adapt_row[0], min_obs_to)
    else:
        result = StageValidation(ok=True, obs_from=obs_from, obs_note=obs_note)
        if obs_reversed_warning:
            result.warnings.append(obs_reversed_warning)

    # Блок 2: адаптации нет → блокировать
    if not adapt_row:
        return StageValidation(
            ok=False,
            error="Этап адаптации отсутствует. Отчёт об адаптации невозможен.",
        )

    adapt_from, adapt_to, adapt_note = adapt_row[0], adapt_row[1], adapt_row[2]

    # Санация некорректных дат адаптации (dt_end < dt_start)
    if adapt_to is not None and adapt_to < adapt_from:
        result.warnings.append(
            f"В журнале статусов конец адаптации "
            f"({adapt_to.strftime('%d.%m.%Y %H:%M')}) раньше начала "
            f"({adapt_from.strftime('%d.%m.%Y %H:%M')}). Используется 1 сутки."
        )
        adapt_to = adapt_from + timedelta(days=1)

    # Правило 5: адаптация не закрыта → берём сегодня 23:59:59
    if adapt_to is None:
        adapt_to = datetime.combine(date.today(), time(23, 59, 59))
        result.warnings.append(
            f"Этап адаптации не закрыт, используется текущая дата "
            f"({adapt_to.strftime('%d.%m.%Y')}) как конец периода."
        )

    # Правило 4: перекрытие (adapt_from <= obs_to)
    if adapt_from <= obs_to:
        new_obs_to = adapt_from  # граница наблюдения = начало адаптации
        if new_obs_to <= obs_from:
            # Гарантируем минимум 1 час наблюдения
            new_obs_to = obs_from + timedelta(hours=1)
            result.warnings.append(
                f"Этапы начинаются почти одновременно — наблюдение "
                f"сведено к минимальному окну."
            )
        else:
            result.warnings.append(
                f"Периоды перекрывались. Этап наблюдения укорочен до "
                f"{new_obs_to.strftime('%d.%m.%Y %H:%M')} (приоритет адаптации)."
            )
        obs_to = new_obs_to

    result.obs_to = obs_to
    result.adapt_from = adapt_from
    result.adapt_to = adapt_to
    result.adapt_note = adapt_note
    return result


# ═══════════════════════════════════════════════════════════════════
# Сбор статистики этапа (raw числа)
# ═══════════════════════════════════════════════════════════════════

def collect_stage_stats(
    db: Session, well: Well, choke_mm: float | None,
    date_from: date | datetime, date_to: date | datetime,
    render_charts: bool = False, chart_tag: str = "",
    highlight_windows: list[dict] | None = None,
    dp_threshold: float = 0.1,
) -> dict[str, Any]:
    """Собрать статистику скважины за период (наблюдение или адаптация).

    Использует pressure_raw → clean_pressure → verified masks → hourly.
    Дебит считается через _compute_month_flow_from_raw (pipeline scenario_service).

    Args:
        date_from/date_to: date или datetime (Kungrad-local). Если date — берутся
            границы суток 00:00 / 23:59:59.
        render_charts: если True, рендерит PNG-графики и кладёт пути в результат.
        chart_tag: суффикс для имени PNG (например, "obs" или "adapt").

    Возвращает dict с числовыми значениями (raw). None означает «нет данных».
    """
    from backend.services.flow_rate.data_access import get_pressure_data
    from backend.services.flow_rate.cleaning import clean_pressure
    from backend.services.flow_rate.calculator import (
        calculate_flow_rate, calculate_cumulative,
    )

    # Нормализация: всегда работаем с datetime (Kungrad-local naive)
    dt_from = _to_dt(date_from, end_of_day=False)
    dt_to = _to_dt(date_to, end_of_day=True)

    duration_h = _duration_hours(dt_from, dt_to)
    # Для отображения: целое число суток, округление вверх если есть остаток
    duration_days = max(1, int((duration_h + 23.9999) // 24))
    duration_label = _duration_days_str(dt_from, dt_to)

    utc_start = dt_from - KUNGRAD_OFFSET
    utc_end = dt_to - KUNGRAD_OFFSET

    # 1. Почасовые давления (маски уже применены)
    hourly = _load_masked_hourly(well.id, utc_start, utc_end)

    p_tube_median = None
    p_line_median = None
    dp_median = None
    p_tube_avg = None
    p_line_avg = None
    dp_avg = None
    working_hours = 0
    hours_with_data = 0
    utilization_pct = None
    dp_trend = None
    p_tube_trend = None
    p_line_trend = None
    q_trend = None
    # Продувки (из summary)
    purge_venting_count_summary = 0
    purge_venting_hours = 0.0
    purge_buildup_hours = 0.0
    purge_loss_total = None   # суммарные потери газа при стравливании (тыс.м³), ТЗ п.6
    purge_cycles_detail: list[dict] = []  # детали по каждой продувке (для таблицы «Анализ продувок»)

    if not hourly.empty:
        pt_all = hourly["p_tube"].dropna()
        pl_all = hourly["p_line"].dropna()
        dp_all = (hourly["p_tube"] - hourly["p_line"]).dropna()

        if len(pt_all) > 0:
            p_tube_median = float(pt_all.median())
        if len(pl_all) > 0:
            p_line_median = float(pl_all.median())
        if len(dp_all) > 0:
            dp_median = float(dp_all.median())

        hours_with_data = len(hourly)
        working_mask = (
            hourly["p_tube"].notna()
            & hourly["p_line"].notna()
            & ((hourly["p_tube"] - hourly["p_line"]) > 0.1)
        )
        working_hours = int(working_mask.sum())
        downtime_hours = max(hours_with_data - working_hours, 0)
        utilization_pct = (
            working_hours / hours_with_data * 100.0 if hours_with_data > 0 else None
        )

        # Тренды считаются ТОЛЬКО на working-hours (p_tube > p_line, ΔP > 0.1).
        # Закрытая скважина / аномальные пики при закрытии исключаются —
        # иначе линия тренда тянется по верхушкам.
        # Метод: Theil-Sen (медианный slope) + Mann-Kendall (значимость) + 95% CI.
        working = hourly[working_mask]
        if len(working) >= 4:
            t0 = working.index.min()
            hours_x = (
                (working.index - t0).total_seconds() / 3600.0
            ).tolist()
            dp_trend = _robust_trend(
                (working["p_tube"] - working["p_line"]).tolist(), hours_x,
            )
            p_tube_trend = _robust_trend(working["p_tube"].tolist(), hours_x)
            p_line_trend = _robust_trend(working["p_line"].tolist(), hours_x)
    else:
        downtime_hours = 0

    # 2. Дебит через ЕДИНЫЙ pipeline страницы скважины
    # (compute_full_flow → clean → verified-маски → smooth → calculate_flow_rate
    #  → purge → cumulative → build_summary). Точки ПОСЛЕ масок, без двойного
    #  усреднения и без фильтра «median > 0», который выкидывал простойные дни.
    # Все агрегаты (median, mean, cumulative, КИВ, downtime, медианы P) берутся
    # из summary — они идентичны тому, что показывает /well/{number} и /api/flow-rate/calculate.
    flow_median = None         # median по точкам после масок
    flow_avg = None            # mean по точкам после масок
    flow_cumulative = None     # накопленный дебит за период
    actual_avg_flow = None     # cum / observation_days — среднесуточный календарный
    working_days = 0
    q_max = None
    q_min = None
    q_max_time = None   # datetime (Kungrad-local) пика

    df_flow = None   # DataFrame с колонкой flow_rate для графика

    # Список интервалов простоя — для рисования красных зон на фронте.
    # Объект формата [{start: "ISO", end: "ISO", duration_min: float}].
    # Заполняется из full_pipeline → detect_downtime_periods.
    downtime_periods_list: list[dict[str, Any]] = []

    if choke_mm and choke_mm > 0:
        try:
            from backend.services.flow_rate.full_pipeline import compute_full_flow
            full = compute_full_flow(
                well_id=well.id,
                dt_start=utc_start,
                dt_end=utc_end,
                smooth=True,
                dp_threshold=dp_threshold,
            )
            summary_flow = full["summary"]
            # Список простоев (Кунградское время — индекс df уже в Кунграде)
            dt_periods_df = full.get("downtime_periods")
            if dt_periods_df is not None and not dt_periods_df.empty:
                for _, row in dt_periods_df.iterrows():
                    downtime_periods_list.append({
                        "start": row["start"].isoformat(timespec="minutes"),
                        "end":   row["end"].isoformat(timespec="minutes"),
                        "duration_min": float(row["duration_min"]),
                    })
            flow_median     = summary_flow.get("median_flow_rate")
            flow_avg        = summary_flow.get("mean_flow_rate")
            flow_cumulative = summary_flow.get("cumulative_flow")
            actual_avg_flow = summary_flow.get("actual_avg_flow")

            # Простой и КИВ — берём ФАКТИЧЕСКИЙ простой через detect_downtime_periods
            # (поле downtime_total_hours), а не "downtime_hours" (это продувки = purge_flag).
            # КИВ и working_hours пересчитываем от него.
            dt_total = summary_flow.get("downtime_total_hours")
            if dt_total is not None and duration_h and duration_h > 0:
                downtime_hours  = float(dt_total)
                working_hours   = max(0.0, duration_h - downtime_hours)
                utilization_pct = working_hours / duration_h * 100.0
            else:
                # Fallback на часовой mask из hourly (как раньше)
                ut_pct = summary_flow.get("utilization_pct")
                if ut_pct is not None:
                    utilization_pct = ut_pct

            # Медианы И средние давлений (по точкам после масок).
            p_t_med = summary_flow.get("median_p_tube")
            p_l_med = summary_flow.get("median_p_line")
            dp_med  = summary_flow.get("median_dp")
            if p_t_med is not None: p_tube_median = float(p_t_med)
            if p_l_med is not None: p_line_median = float(p_l_med)
            if dp_med  is not None: dp_median     = float(dp_med)
            p_t_avg = summary_flow.get("mean_p_tube")
            p_l_avg = summary_flow.get("mean_p_line")
            dp_av   = summary_flow.get("mean_dp")
            if p_t_avg is not None: p_tube_avg = float(p_t_avg)
            if p_l_avg is not None: p_line_avg = float(p_l_avg)
            if dp_av   is not None: dp_avg     = float(dp_av)
            # Продувки (детекция через PurgeDetector)
            pvc = summary_flow.get("purge_venting_count")
            pvh = summary_flow.get("purge_venting_hours")
            pbh = summary_flow.get("purge_buildup_hours")
            if pvc is not None: purge_venting_count_summary = int(pvc)
            if pvh is not None: purge_venting_hours = float(pvh)
            if pbh is not None: purge_buildup_hours = float(pbh)
            # Суммарные потери газа при стравливании в атмосферу (тыс.м³) — ТЗ п.6.
            plt = summary_flow.get("purge_loss_total")
            if plt is not None: purge_loss_total = float(plt)
        except ValueError as e:
            log.warning(
                "collect_stage_stats: full_pipeline no data for %s (%s..%s): %s",
                well.number, date_from, date_to, e,
            )
        except Exception:
            log.exception(
                "collect_stage_stats: full_pipeline failed for well %s (%s..%s)",
                well.number, date_from, date_to,
            )

        # Часовой df_flow для chart_data, q_max/min, q_trend — оставляем как есть.
        # На фронте графики используют часовое разрешение из соображений
        # производительности и консистентности с hourly-pressure.
        if not hourly.empty:
            df_flow = _compute_hourly_flow(hourly, choke_mm, dp_threshold=dp_threshold)
            if df_flow is not None and not df_flow.empty:
                q_series = df_flow["flow_rate"].dropna()
                q_working = q_series[q_series > 0]
                if len(q_working) > 0:
                    q_max = float(q_working.max())
                    q_min = float(q_working.min())
                    q_max_ts_utc = q_working.idxmax()
                    q_max_time = q_max_ts_utc + KUNGRAD_OFFSET
                if len(q_working) >= 4:
                    t0 = q_working.index.min()
                    hours_x = (
                        (q_working.index - t0).total_seconds() / 3600.0
                    ).tolist()
                    q_trend = _robust_trend(q_working.tolist(), hours_x)

    # 3. События за период (продувки, вбросы реагентов)
    local_start = dt_from
    local_end = dt_to

    # Один полный цикл продувки = 3 события (start/press/stop). Считаем
    # уникальные циклы по числу маркеров 'start' (а для легаси-данных без
    # phase — каждое событие как один цикл).
    event_counts = db.execute(text("""
        SELECT
            COUNT(*) FILTER (
                WHERE event_type = 'purge'
                  AND (purge_phase = 'start' OR purge_phase IS NULL)
            ) AS purges,
            COUNT(*) FILTER (WHERE event_type = 'reagent') AS reagents,
            COALESCE(SUM(qty) FILTER (WHERE event_type = 'reagent'), 0) AS reagent_qty
        FROM events
        WHERE well = :wno
          AND event_time >= :start AND event_time <= :end
    """), {
        "wno": str(well.number), "start": local_start, "end": local_end,
    }).fetchone()

    purge_count = int(event_counts[0] or 0) if event_counts else 0

    # ── Продувки из СОБЫТИЙ БД (ПЕРВИЧНЫЙ источник): группируем start→press→stop.
    #    Давления (P до/дно/после), времена и описание — из САМИХ событий (p_tube),
    #    НЕ из curve-snapping детектора (детектор давал нелогичные значения). ──
    _pe_rows = db.execute(text("""
        SELECT event_time, purge_phase, p_tube, description FROM events
        WHERE well = :wno AND event_type = 'purge'
          AND event_time >= :start AND event_time <= :end
        ORDER BY event_time
    """), {"wno": str(well.number), "start": local_start, "end": local_end}).fetchall()

    def _pmins(a, b):
        return round((b - a).total_seconds() / 60.0, 1) if (a and b) else None

    def _pflt(v):
        return round(float(v), 1) if v is not None else None

    _cycles_raw = []
    _cur = None
    for _r in _pe_rows:
        _ph = (_r[1] or "start")
        if _ph == "start" or _cur is None:
            if _cur is not None:
                _cycles_raw.append(_cur)
            _cur = {"start_t": _r[0], "p_start": _pflt(_r[2]), "descr": (_r[3] or "").strip(),
                    "press_t": None, "p_bottom": None, "stop_t": None, "p_end": None}
        elif _ph == "press":
            _cur["press_t"] = _r[0]; _cur["p_bottom"] = _pflt(_r[2])
        elif _ph == "stop":
            _cur["stop_t"] = _r[0]; _cur["p_end"] = _pflt(_r[2])
    if _cur is not None:
        _cycles_raw.append(_cur)

    purge_cycles_detail = []
    for _c in _cycles_raw:
        _complete = bool(_c.get("press_t") and _c.get("stop_t"))
        _venting = _pmins(_c.get("start_t"), _c.get("press_t"))
        _buildup = _pmins(_c.get("press_t"), _c.get("stop_t"))
        purge_cycles_detail.append({
            "start":       _c["start_t"].isoformat(timespec="minutes") if _c.get("start_t") else None,
            "venting_min": _venting,
            "buildup_min": _buildup,
            "total_min":   (round((_venting or 0) + (_buildup or 0), 1) if _complete else None),
            "p_start":     _c.get("p_start"),
            "p_bottom":    _c.get("p_bottom"),
            "p_end":       _c.get("p_end"),
            "descr":       _c.get("descr") or "",
            "source":      "событие",
            "complete":    _complete,
        })

    # ── Прочие события (нижняя таблица): ВСЕ события, КРОМЕ вброса реагента
    #    (event_type='reagent'), замера давления (event_type='pressure') и продувок
    #    (они разбираются на циклы выше). Тип/описание — как в БД, без фильтров по
    #    содержимому и БЕЗ дедупа: что записано в журнале, то и показываем. ──
    other_events = []
    _oe_rows = db.execute(text("""
        SELECT event_time, event_type, other_kind, description FROM events
        WHERE well = :wno AND event_time >= :start AND event_time <= :end
          AND event_type NOT IN ('reagent', 'purge', 'pressure')
        ORDER BY event_time
    """), {"wno": str(well.number), "start": local_start, "end": local_end}).fetchall()
    _TYPE_RU = {"other": "прочее", "equip": "оборудование"}
    for _oe in _oe_rows:
        other_events.append({
            "start": _oe[0].isoformat(timespec="minutes") if _oe[0] else None,
            "type":  _TYPE_RU.get(_oe[1], _oe[1] or "прочее"),
            "descr": (_oe[3] or "").strip(),
        })

    # ПРАВИЛО (пользователь): в счётчик продувок скважины идут ТОЛЬКО ПОЛНЫЕ циклы
    # (3 фазы start→press→stop). Неполные — в отдельную таблицу, в счёт НЕ попадают.
    if purge_cycles_detail:
        purge_count = sum(1 for _c in purge_cycles_detail if _c.get("complete"))
    reagent_count = int(event_counts[1] or 0) if event_counts else 0
    reagent_qty = float(event_counts[2] or 0.0) if event_counts else 0.0

    # Разбивка реагентов по типам
    reagent_rows = db.execute(text("""
        SELECT reagent, COUNT(*), COALESCE(SUM(qty), 0)
        FROM events
        WHERE well = :wno AND event_type = 'reagent'
          AND event_time >= :start AND event_time <= :end
          AND reagent IS NOT NULL
        GROUP BY reagent ORDER BY reagent
    """), {
        "wno": str(well.number), "start": local_start, "end": local_end,
    }).fetchall()

    reagent_stats = [
        {"name": r[0], "count": int(r[1] or 0), "total_qty": float(r[2] or 0.0)}
        for r in reagent_rows
    ]

    # Средний интервал между вбросами реагента в окне (для описания «наилучшего окна»)
    reagent_interval_avg_h = None
    inj_rows = db.execute(text("""
        SELECT event_time FROM events
        WHERE well = :wno AND event_type = 'reagent'
          AND event_time >= :start AND event_time <= :end
        ORDER BY event_time
    """), {
        "wno": str(well.number), "start": local_start, "end": local_end,
    }).fetchall()
    inj_times = [r[0] for r in inj_rows if r[0]]
    if len(inj_times) >= 2:
        gaps_h = [(inj_times[i + 1] - inj_times[i]).total_seconds() / 3600.0
                  for i in range(len(inj_times) - 1)]
        if gaps_h:
            reagent_interval_avg_h = sum(gaps_h) / len(gaps_h)

    # Потери (простой × медианный дебит)
    downtime_loss = None
    if flow_median and downtime_hours > 0:
        downtime_loss = float(flow_median) * (downtime_hours / 24.0)

    # Маркеры событий для графиков (все значимые типы) — полные данные
    # Добавлены p_tube, p_line из самого события (давления на момент фиксации)
    event_markers: list[dict] = []
    # equip-события (установка датчиков) — это СТАРТ наблюдения и могут произойти
    # чуть раньше старта данных (за тот же день). Чтобы «Установлено новые датчики»
    # попадало в таблицу событий, окно для equip расширяем до начала суток старта.
    _equip_start = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
    marker_rows = db.execute(text("""
        SELECT event_time, event_type, reagent, qty, description, p_tube, p_line
        FROM events
        WHERE well = :wno
          AND event_type IN ('purge', 'reagent', 'equip', 'other')
          AND event_time <= :end
          AND (
                event_time >= :start
                OR (event_type = 'equip' AND event_time >= :equip_start)
          )
          -- Продувка = 1 цикл из 3 событий (start/press/stop). В маркеры/таблицу/
          -- график берём ОДНО событие на цикл (start; для легаси без phase — NULL),
          -- чтобы счёт продувок совпадал с карточкой purge_count (по всему проекту).
          AND (event_type <> 'purge' OR purge_phase = 'start' OR purge_phase IS NULL)
        ORDER BY event_time
    """), {
        "wno": str(well.number), "start": local_start, "end": local_end,
        "equip_start": _equip_start,
    }).fetchall()
    for r in marker_rows:
        if r[0]:
            # events хранятся в Kungrad-локальном времени → переводим в UTC
            event_markers.append({
                "time_utc": r[0] - KUNGRAD_OFFSET,
                "event_type": r[1],
                "reagent": r[2],
                "qty": float(r[3]) if r[3] else None,
                "description": r[4],
                "p_tube": float(r[5]) if r[5] else None,
                "p_line": float(r[6]) if r[6] else None,
            })

    # 4. Графики
    pressure_chart_path = None
    dp_chart_path = None
    flow_chart_path = None

    combined_chart_path = None

    # События в Kungrad-local (для отображения на frontend-графике и в таблице)
    # Давления берём из самого события (p_tube, p_line записаны при фиксации)
    events_for_chart: list[dict] = []
    for m in event_markers:
        ts_local = m["time_utc"] + KUNGRAD_OFFSET
        # Давления из события (уже есть в event_markers)
        p_tube_val = round(m["p_tube"], 1) if m.get("p_tube") is not None else None
        p_line_val = round(m["p_line"], 1) if m.get("p_line") is not None else None

        events_for_chart.append({
            "t": ts_local.isoformat(timespec="minutes"),
            "type": m["event_type"],
            "label": m.get("reagent") or m.get("description") or "",
            "reagent": m.get("reagent") or "",
            "qty": m.get("qty"),
            "amount": m.get("qty"),
            "description": m.get("description") or "",
            "p_tube": p_tube_val,
            "p_line": p_line_val,
        })

    # ПОЛНЫЙ список событий (ВСЕ фазы продувки start/press/stop, все типы) — только
    # для таблицы «Приложение 1» главы «Отчёт за период».
    # events_for_chart/event_markers НЕ трогаем: они намеренно отфильтрованы
    # (1 продувка = 1 событие по 'start'), иначе на графике появятся тройные маркеры,
    # а счёт продувок (purge_count) утроится. Поэтому отдельный запрос — тот же фильтр
    # окна, но без свёртки фаз.
    events_all: list[dict] = []
    all_rows = db.execute(text("""
        SELECT event_time, event_type, reagent, qty, description, p_tube, p_line, purge_phase
        FROM events
        WHERE well = :wno
          AND event_type IN ('purge', 'reagent', 'equip', 'other')
          AND event_time <= :end
          AND (
                event_time >= :start
                OR (event_type = 'equip' AND event_time >= :equip_start)
          )
        ORDER BY event_time
    """), {
        "wno": str(well.number), "start": local_start, "end": local_end,
        "equip_start": _equip_start,
    }).fetchall()
    for r in all_rows:
        if not r[0]:
            continue
        events_all.append({
            "t": r[0].isoformat(timespec="minutes"),
            "type": r[1],
            "label": r[2] or r[4] or "",
            "reagent": r[2] or "",
            "qty": float(r[3]) if r[3] else None,
            "amount": float(r[3]) if r[3] else None,
            "description": r[4] or "",
            "p_tube": round(float(r[5]), 1) if r[5] is not None else None,
            "p_line": round(float(r[6]), 1) if r[6] is not None else None,
            "phase": r[7],
        })

    # Компактные часовые данные для интерактивных графиков (frontend)
    chart_data = None
    if not hourly.empty:
        # Переводим индекс в Kungrad-local для отображения
        h_local = hourly.copy()
        h_local.index = h_local.index + KUNGRAD_OFFSET
        chart_data = []
        for ts, row in h_local.iterrows():
            pt = row.get("p_tube")
            pl = row.get("p_line")
            q = None
            if df_flow is not None and not df_flow.empty:
                utc_ts = ts - KUNGRAD_OFFSET
                if utc_ts in df_flow.index:
                    q_val = df_flow.loc[utc_ts, "flow_rate"]
                    if pd.notna(q_val):
                        q = float(q_val)
            chart_data.append({
                "t": ts.isoformat(timespec="minutes"),
                "p_tube": float(pt) if pd.notna(pt) else None,
                "p_line": float(pl) if pd.notna(pl) else None,
                "dp": (
                    float(pt) - float(pl)
                    if pd.notna(pt) and pd.notna(pl) and pt > pl else None
                ),
                "q": q,
            })

    if render_charts and not hourly.empty:
        try:
            pressure_chart_path = _render_stage_pressure_chart(
                hourly, well.number, chart_tag,
                event_markers=event_markers,
            )
            dp_chart_path = _render_stage_dp_chart(
                hourly, well.number, chart_tag, dp_trend,
                event_markers=event_markers,
            )
            if df_flow is not None and not df_flow.empty:
                flow_chart_path = _render_stage_flow_chart(
                    df_flow, well.number, chart_tag,
                    event_markers=event_markers,
                )
            # Комбинированный график на полную страницу
            combined_chart_path = _render_stage_combined_chart(
                hourly, df_flow, well.number, chart_tag,
                event_markers=event_markers,
                dp_trend=dp_trend, q_trend=q_trend,
                highlight_windows=highlight_windows,
            )
        except Exception:
            log.exception("Chart rendering failed for %s/%s", well.number, chart_tag)

    return {
        "date_from": dt_from,
        "date_to": dt_to,
        "duration_days": duration_days,
        "duration_hours": round(duration_h, 2),
        "duration_label": duration_label,
        # Давления (raw float или None) — медианы и средние по точкам после масок
        "p_tube_median": p_tube_median,
        "p_line_median": p_line_median,
        "dp_median": dp_median,
        "p_tube_avg": p_tube_avg,
        "p_line_avg": p_line_avg,
        "dp_avg": dp_avg,
        "dp_trend": dp_trend,
        "p_tube_trend": p_tube_trend,
        "p_line_trend": p_line_trend,
        "q_trend": q_trend,
        # Дебит (raw float или None) — все по точкам после масок
        "flow_median": flow_median,
        "flow_avg": flow_avg,
        "flow_cumulative": flow_cumulative,
        # cum / observation_days — среднесуточный фактический по календарю
        "actual_avg_flow": actual_avg_flow,
        "q_min": q_min,
        "q_max": q_max,
        "q_max_time": q_max_time,
        # Рабочее время — единый источник, через downtime_periods_list
        "hours_with_data": hours_with_data,
        "working_hours": working_hours,
        "downtime_hours": downtime_hours,
        "utilization_pct": utilization_pct,
        "working_days": working_days,
        "dp_threshold": dp_threshold,
        "downtime_periods_list": downtime_periods_list,
        # Потери
        "downtime_loss": downtime_loss,
        # События
        "purge_count": purge_count,
        # Продувки (детекция) — время стравливания и набора давления
        "purge_venting_count": purge_venting_count_summary,
        "purge_venting_hours": purge_venting_hours,
        "purge_buildup_hours": purge_buildup_hours,
        "purge_loss_total": purge_loss_total,
        "purge_cycles": purge_cycles_detail,
        "other_events": other_events,
        "reagent_count": reagent_count,
        "reagent_qty": reagent_qty,
        "reagent_stats": reagent_stats,
        "reagent_interval_avg_h": reagent_interval_avg_h,
        # Графики
        "pressure_chart_path": pressure_chart_path,
        "dp_chart_path": dp_chart_path,
        "flow_chart_path": flow_chart_path,
        "combined_chart_path": combined_chart_path,
        # Данные для интерактивных графиков (frontend)
        "chart_data": chart_data,
        "events_for_chart": events_for_chart,
        # Полный журнал событий (все фазы продувки) — таблица «Приложение 1».
        # Маркеры графиков/счётчики продувок используют events_for_chart.
        "events_all": events_all,
    }


# Дешёвая заглушка вместо collect_stage_stats — для глав, которые НЕ показывают
# статистику этапов (well_info/customer_data/works/period). collect_stage_stats
# гоняет пайплайн давления (~10-30с/вызов) БЕЗУСЛОВНО даже для таких глав — это
# чистая потеря времени (значения не рендерятся: секции observation/adaptation/
# comparison выключены include_sections). Заглушка считает ТОЛЬКО даты (well_info
# §1 показывает observation.date_from) и структурно повторяет collect_stage_stats
# (все ключи), чтобы build_comparison/generate_stage_narrative/форматтеры не падали.
# Тяжёлые поля = None, счётчики = 0, списки пустые.
def _empty_stage_stats(
    date_from: date | datetime, date_to: date | datetime,
    dp_threshold: float = 0.1,
) -> dict[str, Any]:
    dt_from = _to_dt(date_from, end_of_day=False)
    dt_to = _to_dt(date_to, end_of_day=True)
    duration_h = _duration_hours(dt_from, dt_to)
    duration_days = max(1, int((duration_h + 23.9999) // 24))
    return {
        "date_from": dt_from, "date_to": dt_to,
        "duration_days": duration_days,
        "duration_hours": round(duration_h, 2),
        "duration_label": _duration_days_str(dt_from, dt_to),
        "p_tube_median": None, "p_line_median": None, "dp_median": None,
        "p_tube_avg": None, "p_line_avg": None, "dp_avg": None,
        "dp_trend": None, "p_tube_trend": None, "p_line_trend": None, "q_trend": None,
        "flow_median": None, "flow_avg": None, "flow_cumulative": None,
        "actual_avg_flow": None, "q_min": None, "q_max": None, "q_max_time": None,
        "hours_with_data": 0, "working_hours": 0, "downtime_hours": 0,
        "utilization_pct": None, "working_days": 0, "dp_threshold": dp_threshold,
        "downtime_periods_list": [],
        "downtime_loss": None,
        "purge_count": 0,
        "purge_venting_count": 0, "purge_venting_hours": 0.0, "purge_buildup_hours": 0.0,
        "purge_loss_total": None, "purge_cycles": [],
        "other_events": [],
        "reagent_count": 0, "reagent_qty": 0.0, "reagent_stats": [],
        "reagent_interval_avg_h": None,
        "pressure_chart_path": None, "dp_chart_path": None,
        "flow_chart_path": None, "combined_chart_path": None,
        "chart_data": [], "events_for_chart": [], "events_all": [],
        "_source": "skipped",
    }


# ═══════════════════════════════════════════════════════════════════
# Рендеринг графиков для многодневных периодов
# ═══════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════
# Детектор оптимального режима (подпериод внутри этапа адаптации)
# ═══════════════════════════════════════════════════════════════════

# Максимум CV (residual, после удаления тренда) для "стабильного" окна.
# Окна с CV выше отбрасываются как слишком шумные.
OPTIMAL_MAX_CV = 0.05


def _window_metrics(
    hourly: pd.DataFrame, df_flow: pd.DataFrame | None,
    event_markers: list[dict] | None,
    w_from: datetime, w_to: datetime,
) -> dict | None:
    """Рассчитать 5 метрик для одного окна.

    Индексы hourly/df_flow — UTC. w_from/w_to — Kungrad-local naive.
    """
    utc_from = w_from - KUNGRAD_OFFSET
    utc_to = w_to - KUNGRAD_OFFSET

    # Срез hourly
    h = hourly.loc[utc_from:utc_to] if not hourly.empty else hourly
    if h.empty or len(h) < 3:
        return None

    # Покрытие окна данными: < 50% → отбраковать
    window_hours_total = (w_to - w_from).total_seconds() / 3600.0
    data_coverage = len(h) / max(window_hours_total, 1)
    if data_coverage < 0.5:
        return None

    # Срез Q
    if df_flow is not None and not df_flow.empty and "flow_rate" in df_flow.columns:
        f = df_flow.loc[utc_from:utc_to]
        q_vals = f["flow_rate"].dropna()
        q_working = q_vals[q_vals > 0]
    else:
        q_working = pd.Series([], dtype=float)

    if len(q_working) < 3:
        return None

    q_mean = float(q_working.mean())
    q_median = float(q_working.median())

    # CV считаем от остатков после удаления линейного тренда:
    # монотонный рост Q — это НЕ нестабильность, а позитивная динамика.
    # Обычный std ошибочно штрафует такой рост. Residual std измеряет
    # только "шум" вокруг тренда.
    t0 = q_working.index.min()
    t_h = np.array([(t - t0).total_seconds() / 3600.0 for t in q_working.index])
    v = q_working.values
    try:
        coef = np.polyfit(t_h, v, 1)
        residuals = v - np.polyval(coef, t_h)
        residual_std = float(np.std(residuals))
    except (np.linalg.LinAlgError, ValueError):
        residual_std = float(q_working.std(ddof=0))
    cv_q = residual_std / q_mean if q_mean > 0 else float("inf")

    # КИВ в окне: часов где ΔP > 0.1 / всего часов в окне
    working_mask = (
        h["p_tube"].notna()
        & h["p_line"].notna()
        & ((h["p_tube"] - h["p_line"]) > 0.1)
    )
    utilization = float(working_mask.sum()) / max(len(h), 1) * 100.0

    # Частота продувок (на сутки) в окне
    purge_count = sum(
        1 for ev in (event_markers or [])
        if ev.get("event_type") == "purge"
        and utc_from <= ev["time_utc"] <= utc_to
    )
    window_days = window_hours_total / 24.0
    purge_freq = purge_count / max(window_days, 0.1)  # в сутки

    # Тренд Q (линейная регрессия)
    q_trend_abs = 0.0
    if len(q_working) >= 3:
        t0 = q_working.index.min()
        t_h = np.array([(t - t0).total_seconds() / 3600.0 for t in q_working.index])
        v = q_working.values
        try:
            coef = np.polyfit(t_h, v, 1)
            q_trend_abs = abs(float(coef[0]) * 24.0)  # тыс.м³/сут за сутки
        except (np.linalg.LinAlgError, ValueError):
            pass

    return {
        "start": w_from,
        "end": w_to,
        "q_mean": q_mean,
        "q_median": q_median,
        "cv_q": cv_q,
        "utilization_pct": utilization,
        "purge_freq_per_day": purge_freq,
        "q_trend_abs": q_trend_abs,
        "data_points": len(h),
    }


def _percentile_rank(value: float, all_values: list[float], higher_is_better: bool = True) -> float:
    """Ранг значения среди всех (0..1). Если higher_is_better=False, инвертируем."""
    if not all_values or len(all_values) < 2:
        return 0.5
    arr = np.array(all_values)
    rank = float((arr < value).sum() + 0.5 * (arr == value).sum()) / len(arr)
    return rank if higher_is_better else (1.0 - rank)


def _score_candidates(cands: list[dict]) -> list[dict]:
    """Ранжировать окна по Q_median × utilization.

    Оптимум = окно с максимальным СТАБИЛЬНЫМ дебитом при высокой утилизации.
    Окна с CV > OPTIMAL_MAX_CV (резкие колебания) штрафуются.
    КИВ напрямую влияет на score: низкая утилизация = низкий score.
    """
    if not cands:
        return []

    # Убираем окна с явно невалидными данными
    valid = [
        c for c in cands
        if c.get("q_median") is not None and c["q_median"] > 0
        and c.get("utilization_pct") is not None and c["utilization_pct"] > 0
    ]
    if not valid:
        return []

    # Composite score: Q × утилизация × штраф за нестабильность
    for c in valid:
        util_factor = c["utilization_pct"] / 100.0  # 0..1
        # Штраф за высокий CV: если CV > OPTIMAL_MAX_CV, штраф растёт
        cv = c.get("cv_q", 0) or 0
        stability_factor = max(0.3, 1.0 - cv / (OPTIMAL_MAX_CV * 2))
        # Итоговый score = Q_median × utilization × stability
        c["composite_score"] = c["q_median"] * util_factor * stability_factor

    # Нормализуем в диапазон 0..1 для UI
    scores = [c["composite_score"] for c in valid]
    s_min, s_max = min(scores), max(scores)
    s_span = (s_max - s_min) or 1.0
    for c in valid:
        c["score"] = (c["composite_score"] - s_min) / s_span
        c["rank_q"] = c["q_median"] / max(cc["q_median"] for cc in valid)
        c["rank_stability"] = 1.0 - min(1.0, c.get("cv_q", 0) / OPTIMAL_MAX_CV)
        c["rank_utilization"] = c["utilization_pct"] / 100.0
        c["rank_purge"] = 1.0 if (c.get("purge_freq_per_day") or 0) == 0 else 0.0

    # Сортировка по composite_score (Q × utilization × stability)
    valid.sort(key=lambda x: x["composite_score"], reverse=True)
    return valid


def detect_optimal_windows(
    db: Session, well: Well, choke_mm: float | None,
    dt_from: datetime, dt_to: datetime,
    window_hours: int = 72, top_n: int = 3, step_hours: int = 6,
) -> list[dict]:
    """Найти top-N оптимальных подпериодов внутри [dt_from, dt_to].

    Алгоритм:
    1. Скользящее окно шириной window_hours, шаг step_hours.
    2. Для каждого окна — 5 метрик: Q_median, CV, КИВ, продувок/сут, |тренд Q|.
    3. Перцентиль-нормализация по всем кандидатам.
    4. Composite Score с весами OPTIMAL_WEIGHTS.
    5. Возврат top-N по убыванию Score.

    Если весь период короче window_hours — окно = весь период (один кандидат).
    """
    if not choke_mm or choke_mm <= 0:
        return []

    utc_start = dt_from - KUNGRAD_OFFSET
    utc_end = dt_to - KUNGRAD_OFFSET

    hourly = _load_masked_hourly(well.id, utc_start, utc_end)
    if hourly.empty:
        return []

    df_flow = _compute_hourly_flow(hourly, choke_mm) if not hourly.empty else None

    # Маркеры событий (нужны для частоты продувок). Один полный цикл
    # продувки = 3 события (start/press/stop) → берём только маркер 'start'
    # как точку отсчёта цикла; для легаси-данных без phase — каждое.
    local_start = dt_from
    local_end = dt_to
    rows = db.execute(text("""
        SELECT event_time, event_type FROM events
        WHERE well = :wno AND event_type = 'purge'
          AND (purge_phase = 'start' OR purge_phase IS NULL)
          AND event_time >= :start AND event_time <= :end
    """), {
        "wno": str(well.number), "start": local_start, "end": local_end,
    }).fetchall()
    event_markers = [
        {"time_utc": r[0] - KUNGRAD_OFFSET, "event_type": r[1]}
        for r in rows if r[0]
    ]

    # Если период короче окна — берём весь период
    total_hours = (dt_to - dt_from).total_seconds() / 3600.0
    if total_hours < window_hours:
        m = _window_metrics(hourly, df_flow, event_markers, dt_from, dt_to)
        if m:
            m["score"] = 1.0
            m["rank_q"] = m["rank_stability"] = m["rank_utilization"] = 1.0
            m["rank_purge"] = m["rank_trend"] = 1.0
            return [m]
        return []

    # Скользящее окно
    candidates: list[dict] = []
    t = dt_from
    while t + timedelta(hours=window_hours) <= dt_to + timedelta(minutes=1):
        w_from = t
        w_to = t + timedelta(hours=window_hours)
        m = _window_metrics(hourly, df_flow, event_markers, w_from, w_to)
        if m is not None:
            candidates.append(m)
        t += timedelta(hours=step_hours)

    if not candidates:
        return []

    # Отсечка: Q_median кандидата не ниже 50% от медианы всего периода
    global_q_median = float(
        df_flow["flow_rate"][df_flow["flow_rate"] > 0].median()
        if df_flow is not None and not df_flow.empty
        else 0
    )
    if global_q_median > 0:
        threshold = global_q_median * 0.5
        candidates = [c for c in candidates if c["q_median"] >= threshold]

    if not candidates:
        return []

    scored = _score_candidates(candidates)
    return scored[:top_n]


# ═══════════════════════════════════════════════════════════════════
# Помесячная статистика за всю историю скважины
# ═══════════════════════════════════════════════════════════════════

def compute_monthly_stats(
    db: Session, well_id: int,
    months_back: int = 24,
) -> list[dict]:
    """Посчитать помесячную статистику скважины.

    Для каждого месяца:
    - Q mean / median / min / max / std
    - ΔP mean / median
    - Тренд Q за месяц (slope + direction + R²)
    - Кол-во событий (продувки, вбросы реагента)
    - Авто-описание

    Загружает всю историю давлений (с масками), считает Q по часам,
    группирует по году-месяцу, строит статистику.
    """
    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return []

    # Штуцер (берём последний — для старых периодов может быть неточно,
    # но pipeline flow_rate использует ту же формулу везде)
    row = db.execute(text("""
        SELECT choke_diam_mm FROM well_construction
        WHERE well_no = :wno
        ORDER BY data_as_of DESC NULLS LAST LIMIT 1
    """), {"wno": str(well.number)}).fetchone()
    choke_mm = float(row[0]) if row and row[0] else None
    if not choke_mm or choke_mm <= 0:
        return []

    # Временной диапазон: последние N месяцев
    today = datetime.now()
    period_start_local = (
        today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        - timedelta(days=months_back * 31)
    )
    # Округлим до начала месяца
    period_start_local = period_start_local.replace(day=1)
    utc_start = period_start_local - KUNGRAD_OFFSET
    utc_end = today - KUNGRAD_OFFSET

    hourly = _load_masked_hourly(well_id, utc_start, utc_end)
    if hourly.empty:
        return []

    df_flow = _compute_hourly_flow(hourly, choke_mm)
    # Переведём индекс в Kungrad-local для группировки по календарным месяцам
    df_flow_local = df_flow.copy()
    df_flow_local.index = df_flow_local.index + KUNGRAD_OFFSET
    df_flow_local["year_month"] = df_flow_local.index.strftime("%Y-%m")
    df_flow_local["dp"] = (hourly["p_tube"] - hourly["p_line"]).clip(lower=0).values

    # События помесячно — одним запросом. Один цикл продувки = 3 события
    # (start/press/stop) → считаем только маркер 'start' как 1 цикл
    # (для легаси-данных без phase — каждое событие как 1 цикл).
    events_rows = db.execute(text("""
        SELECT
            to_char(event_time, 'YYYY-MM') AS ym,
            event_type,
            COUNT(*) FILTER (
                WHERE event_type <> 'purge'
                   OR purge_phase = 'start'
                   OR purge_phase IS NULL
            ) AS cnt
        FROM events
        WHERE well = :wno
          AND event_time >= :start
          AND event_time <= :end
          AND event_type IN ('purge', 'reagent')
        GROUP BY ym, event_type
    """), {
        "wno": str(well.number),
        "start": period_start_local,
        "end": today,
    }).fetchall()

    events_by_month: dict[str, dict] = {}
    for r in events_rows:
        events_by_month.setdefault(r[0], {})[r[1]] = int(r[2] or 0)

    # Агрегируем по месяцам
    result: list[dict] = []
    for ym, group in df_flow_local.groupby("year_month"):
        q_series = group["flow_rate"].dropna()
        q_working = q_series[q_series > 0]

        if len(q_working) == 0:
            continue

        dp_series = group["dp"].dropna()
        dp_series = dp_series[dp_series > 0]

        # Тренд Q за месяц — robust (Theil-Sen + Mann-Kendall) по рабочим часам
        trend = None
        if len(q_working) >= 12:  # минимум 12 часов для осмысленного тренда
            t0 = q_working.index.min()
            hours_x = [
                (t - t0).total_seconds() / 3600.0 for t in q_working.index
            ]
            trend = _robust_trend(q_working.tolist(), hours_x)

        # События
        ev = events_by_month.get(ym, {})
        purges = ev.get("purge", 0)
        reagents = ev.get("reagent", 0)

        # Дни с данными
        unique_days = len(group.index.normalize().unique())

        # Авто-описание
        parts = []
        q_med_val = float(q_working.median())
        parts.append(f"Q мед. {q_med_val:.1f} тыс.м³/сут")
        if trend:
            slope = trend.get("slope_per_day") or 0
            if trend.get("direction") == "up" and abs(slope) > 0.1:
                parts.append(f"↑ рост {slope:+.2f}/сут")
            elif trend.get("direction") == "down" and abs(slope) > 0.1:
                parts.append(f"↓ снижение {slope:+.2f}/сут")
            else:
                parts.append("→ стабильно")
        if reagents > 0:
            parts.append(f"{reagents} вбросов реагента")
        if purges > 0:
            parts.append(f"{purges} продувок")

        result.append({
            "year_month": ym,
            "days": unique_days,
            "hours_count": int(len(group)),
            "working_hours": int(len(q_working)),
            "q_mean": float(q_working.mean()),
            "q_median": q_med_val,
            "q_min": float(q_working.min()),
            "q_max": float(q_working.max()),
            "q_std": float(q_working.std(ddof=0)) if len(q_working) > 1 else 0.0,
            "dp_mean": float(dp_series.mean()) if len(dp_series) > 0 else None,
            "dp_median": float(dp_series.median()) if len(dp_series) > 0 else None,
            "q_trend": trend,
            "purge_count": purges,
            "reagent_count": reagents,
            "description": ". ".join(parts) + ".",
        })

    return result


def _compute_hourly_flow(
    hourly: pd.DataFrame, choke_mm: float, dp_threshold: float = 0.1,
) -> pd.DataFrame:
    """Посчитать мгновенный дебит Q для каждой часовой точки.

    Использует ту же формулу, что scenario_service (критический/докритический режим).

    ВАЖНО: Q = 0 при простое (dp < dp_threshold), согласовано с full_pipeline step 11a
    и красными зонами на графике.
    """
    from backend.services.flow_rate.config import DEFAULT_FLOW as cfg

    choke_sq = (choke_mm / cfg.C2) ** 2
    q_values = []
    for _, row in hourly.iterrows():
        pt, pl = row["p_tube"], row["p_line"]
        # NaN для отсутствующих данных
        if pd.isna(pt) or pd.isna(pl) or pt <= 0:
            q_values.append(np.nan)
            continue
        pt, pl = float(pt), float(pl)
        dp = pt - pl
        # Простой: ΔP < порога — Q = 0 (согласовано с красными зонами)
        if dp < dp_threshold:
            q_values.append(0.0)
            continue
        ratio = dp / pt
        if ratio < cfg.critical_ratio:
            q = cfg.C1 * choke_sq * pt * (1.0 - ratio / 1.5) * (ratio / cfg.C3) ** 0.5
        else:
            q = 0.667 * cfg.C1 * choke_sq * pt * (0.5 / cfg.C3) ** 0.5
        q_values.append(max(q * cfg.multiplier, 0.0))

    df = hourly.copy()
    df["flow_rate"] = q_values
    return df


def _overlay_event_markers(ax, event_markers: list[dict] | None):
    """Нанести маркеры событий:
    - Вбросы реагента → треугольники-стрелки сверху оси (НЕ перекрывают кривую)
    - Продувки → фиолетовые пунктирные линии
    - Прочее → серые тонкие линии
    """
    if not event_markers:
        return
    purge_drawn = False
    other_drawn = False

    reagent_x: list = []

    for ev in event_markers:
        ev_local = ev["time_utc"] + KUNGRAD_OFFSET
        et = ev["event_type"]

        if et == "purge":
            ax.axvline(
                ev_local, color="#9c27b0", alpha=0.7, linewidth=1.0,
                linestyle="--",
                label="Продувка" if not purge_drawn else None,
            )
            purge_drawn = True
        elif et == "reagent":
            reagent_x.append(ev_local)
        else:
            # Прочие события (оборудование, гидрат, прочее) — тонкая линия
            ax.axvline(
                ev_local, color="#757575", alpha=0.4, linewidth=0.6,
                linestyle="-",
                label="Прочее" if not other_drawn else None,
            )
            other_drawn = True

    # Треугольники реагента над верхней границей оси (clip_on=False).
    # x в data-координатах, y в axes-координатах (1.0 = верх оси).
    # НЕ пересекаются с кривой и не путаются с значениями Q.
    if reagent_x:
        ax.scatter(
            reagent_x, [1.02] * len(reagent_x),
            marker="v", s=45, color="#2e7d32",
            edgecolor="white", linewidth=0.6,
            transform=ax.get_xaxis_transform(),
            clip_on=False, zorder=10,
            label="Вброс реагента",
        )


def _render_stage_pressure_chart(
    hourly: pd.DataFrame, well_number, chart_tag: str,
    event_markers: list[dict] | None = None,
) -> str | None:
    """График P трубное / P линейное за период этапа."""
    if hourly.empty or len(hourly) < 2:
        return None

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        return None

    _ensure_dirs()

    df_local = hourly.copy()
    df_local.index = df_local.index + KUNGRAD_OFFSET

    fig, ax = plt.subplots(figsize=(7.0, 2.5), dpi=150)

    ax.plot(df_local.index, df_local["p_tube"], color="#1f77b4",
            linewidth=0.8, label="P труб")
    ax.plot(df_local.index, df_local["p_line"], color="#d62728",
            linewidth=0.8, label="P линия")

    _overlay_event_markers(ax, event_markers)

    ax.set_ylabel("кгс/см²", fontsize=8)
    ax.set_xlabel("")
    ax.legend(fontsize=7, loc="upper right")
    ax.tick_params(labelsize=7)

    # Формат даты: если период > 2 дней → даты, иначе часы
    duration = (df_local.index.max() - df_local.index.min()).total_seconds() / 3600.0
    if duration > 48:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))

    ax.grid(True, alpha=0.3, linewidth=0.5)
    fig.autofmt_xdate(rotation=30, ha="right")
    fig.tight_layout(pad=0.5)

    chart_path = TEMP_DIR.resolve() / f"adapt_p_{well_number}_{chart_tag}.png"
    fig.savefig(str(chart_path), bbox_inches="tight")
    plt.close(fig)
    return str(chart_path)


def _render_stage_dp_chart(
    hourly: pd.DataFrame, well_number, chart_tag: str,
    dp_trend: dict | None = None,
    event_markers: list[dict] | None = None,
) -> str | None:
    """График ΔP за период с линией тренда."""
    if hourly.empty or len(hourly) < 2:
        return None

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        return None

    _ensure_dirs()

    df_local = hourly.copy()
    df_local.index = df_local.index + KUNGRAD_OFFSET
    dp = (df_local["p_tube"] - df_local["p_line"]).clip(lower=0)

    fig, ax = plt.subplots(figsize=(7.0, 2.5), dpi=150)

    ax.plot(df_local.index, dp, color="#ef6c00", linewidth=0.8, label="ΔP")
    ax.fill_between(df_local.index, dp, alpha=0.15, color="#ef6c00")

    # Линия тренда (Theil-Sen) + полоса 95% CI (Mann-Kendall значимость в подписи)
    if dp_trend and dp_trend.get("slope_per_day") is not None:
        slope_per_h = dp_trend["slope_per_day"] / 24.0
        t0 = df_local.index.min()
        t_hours = np.array([(t - t0).total_seconds() / 3600.0 for t in df_local.index])
        dp_mean = float(dp.mean())
        # центрируем линию по среднему ΔP
        trend_line = slope_per_h * (t_hours - t_hours.mean()) + dp_mean

        # 95% CI по slope: рисуем полосу low/high slope, относительно того же центра
        low_per_h = (dp_trend.get("slope_low_per_day") or
                     dp_trend["slope_per_day"]) / 24.0
        high_per_h = (dp_trend.get("slope_high_per_day") or
                      dp_trend["slope_per_day"]) / 24.0
        trend_low = low_per_h * (t_hours - t_hours.mean()) + dp_mean
        trend_high = high_per_h * (t_hours - t_hours.mean()) + dp_mean
        ax.fill_between(df_local.index, trend_low, trend_high,
                        color="#333", alpha=0.10, linewidth=0,
                        label="95% CI тренда")

        sig_mark = " ✓" if dp_trend.get("mk_significant") else ""
        p_str = f", p={dp_trend.get('mk_p', 1):.3f}{sig_mark}"
        ax.plot(df_local.index, trend_line, color="#333", linewidth=1.0,
                linestyle="--",
                label=(f"Тренд ({dp_trend.get('direction', 'flat')}, "
                       f"{dp_trend.get('slope_per_day', 0):+.3f}/сут{p_str})"))

    _overlay_event_markers(ax, event_markers)

    ax.set_ylabel("ΔP, кгс/см²", fontsize=8)
    ax.set_xlabel("")
    ax.legend(fontsize=7, loc="upper right")
    ax.tick_params(labelsize=7)

    duration = (df_local.index.max() - df_local.index.min()).total_seconds() / 3600.0
    if duration > 48:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))

    ax.grid(True, alpha=0.3, linewidth=0.5)
    fig.autofmt_xdate(rotation=30, ha="right")
    fig.tight_layout(pad=0.5)

    chart_path = TEMP_DIR.resolve() / f"adapt_dp_{well_number}_{chart_tag}.png"
    fig.savefig(str(chart_path), bbox_inches="tight")
    plt.close(fig)
    return str(chart_path)


def _render_stage_flow_chart(
    df_flow: pd.DataFrame, well_number, chart_tag: str,
    event_markers: list[dict] | None = None,
) -> str | None:
    """График мгновенного дебита Q(t) за период."""
    if df_flow.empty or "flow_rate" not in df_flow.columns or len(df_flow) < 2:
        return None

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        return None

    _ensure_dirs()

    df_local = df_flow.copy()
    df_local.index = df_local.index + KUNGRAD_OFFSET

    fig, ax = plt.subplots(figsize=(7.0, 2.5), dpi=150)

    ax.plot(df_local.index, df_local["flow_rate"], color="#2e7d32",
            linewidth=0.8, label="Q, тыс.м³/сут")
    ax.fill_between(df_local.index, df_local["flow_rate"], alpha=0.15, color="#2e7d32")

    _overlay_event_markers(ax, event_markers)

    ax.set_ylabel("тыс. м³/сут", fontsize=8)
    ax.set_xlabel("")
    ax.legend(fontsize=7, loc="upper right")
    ax.tick_params(labelsize=7)

    duration = (df_local.index.max() - df_local.index.min()).total_seconds() / 3600.0
    if duration > 48:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))

    ax.grid(True, alpha=0.3, linewidth=0.5)
    fig.autofmt_xdate(rotation=30, ha="right")
    fig.tight_layout(pad=0.5)

    chart_path = TEMP_DIR.resolve() / f"adapt_q_{well_number}_{chart_tag}.png"
    fig.savefig(str(chart_path), bbox_inches="tight")
    plt.close(fig)
    return str(chart_path)


def _render_stage_combined_chart(
    hourly: pd.DataFrame, df_flow: pd.DataFrame | None,
    well_number, chart_tag: str,
    event_markers: list[dict] | None = None,
    dp_trend: dict | None = None,
    q_trend: dict | None = None,
    highlight_windows: list[dict] | None = None,
) -> str | None:
    """Комбинированный график на полную страницу A4: P, ΔP, Q в столбец.

    Используется как «разворот» на отдельной странице PDF для каждого этапа.
    """
    if hourly.empty or len(hourly) < 2:
        return None

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        return None

    _ensure_dirs()

    df_local = hourly.copy()
    df_local.index = df_local.index + KUNGRAD_OFFSET
    dp = (df_local["p_tube"] - df_local["p_line"]).clip(lower=0)

    # 3 subplot-а, общая x-ось, размер под A4 portrait
    fig, axes = plt.subplots(
        3, 1, figsize=(7.5, 9.5), dpi=150, sharex=True,
        gridspec_kw={"hspace": 0.18},
    )
    ax_p, ax_dp, ax_q = axes

    # ── 1. Давления ──
    ax_p.plot(df_local.index, df_local["p_tube"], color="#1f77b4",
              linewidth=0.9, label="P труб")
    ax_p.plot(df_local.index, df_local["p_line"], color="#d62728",
              linewidth=0.9, label="P линия")
    ax_p.set_ylabel("P, кгс/см²", fontsize=9)
    ax_p.legend(fontsize=8, loc="upper right")
    ax_p.tick_params(labelsize=8)
    ax_p.grid(True, alpha=0.3, linewidth=0.5)
    ax_p.set_title(
        f"Давления трубное и линейное",
        fontsize=10, loc="left", pad=4,
    )

    # ── 2. ΔP + тренд (Theil-Sen + 95% CI + MK p-value) ──
    ax_dp.plot(df_local.index, dp, color="#ef6c00", linewidth=0.9, label="ΔP")
    ax_dp.fill_between(df_local.index, dp, alpha=0.15, color="#ef6c00")
    if dp_trend and dp_trend.get("slope_per_day") is not None:
        slope_per_h = dp_trend["slope_per_day"] / 24.0
        t0 = df_local.index.min()
        t_hours = np.array([(t - t0).total_seconds() / 3600.0 for t in df_local.index])
        dp_mean = float(dp.mean())
        trend_line = slope_per_h * (t_hours - t_hours.mean()) + dp_mean

        low_per_h = (dp_trend.get("slope_low_per_day") or
                     dp_trend["slope_per_day"]) / 24.0
        high_per_h = (dp_trend.get("slope_high_per_day") or
                      dp_trend["slope_per_day"]) / 24.0
        trend_low = low_per_h * (t_hours - t_hours.mean()) + dp_mean
        trend_high = high_per_h * (t_hours - t_hours.mean()) + dp_mean
        ax_dp.fill_between(df_local.index, trend_low, trend_high,
                           color="#333", alpha=0.10, linewidth=0,
                           label="95% CI тренда")

        sig_mark = " ✓" if dp_trend.get("mk_significant") else ""
        p_str = f", p={dp_trend.get('mk_p', 1):.3f}{sig_mark}"
        ax_dp.plot(
            df_local.index, trend_line, color="#333", linewidth=1.0, linestyle="--",
            label=(f"Тренд ({dp_trend.get('slope_per_day', 0):+.3f}/сут{p_str})"),
        )
    ax_dp.set_ylabel("ΔP, кгс/см²", fontsize=9)
    ax_dp.legend(fontsize=8, loc="upper right")
    ax_dp.tick_params(labelsize=8)
    ax_dp.grid(True, alpha=0.3, linewidth=0.5)
    ax_dp.set_title("Перепад давления ΔP", fontsize=10, loc="left", pad=4)

    # ── 3. Q + тренд ──
    if df_flow is not None and not df_flow.empty and "flow_rate" in df_flow.columns:
        df_q = df_flow.copy()
        df_q.index = df_q.index + KUNGRAD_OFFSET
        ax_q.plot(df_q.index, df_q["flow_rate"], color="#2e7d32",
                  linewidth=0.9, label="Q")
        ax_q.fill_between(df_q.index, df_q["flow_rate"], alpha=0.15, color="#2e7d32")
        if q_trend and q_trend.get("slope_per_day") is not None:
            slope_per_h = q_trend["slope_per_day"] / 24.0
            t0 = df_q.index.min()
            t_hours = np.array(
                [(t - t0).total_seconds() / 3600.0 for t in df_q.index]
            )
            q_working = df_q["flow_rate"][df_q["flow_rate"] > 0]
            q_mean = float(q_working.mean()) if len(q_working) > 0 else 0.0
            trend_line = slope_per_h * (t_hours - t_hours.mean()) + q_mean

            low_per_h = (q_trend.get("slope_low_per_day") or
                         q_trend["slope_per_day"]) / 24.0
            high_per_h = (q_trend.get("slope_high_per_day") or
                          q_trend["slope_per_day"]) / 24.0
            trend_low = low_per_h * (t_hours - t_hours.mean()) + q_mean
            trend_high = high_per_h * (t_hours - t_hours.mean()) + q_mean
            ax_q.fill_between(df_q.index, trend_low, trend_high,
                              color="#333", alpha=0.10, linewidth=0,
                              label="95% CI тренда")

            sig_mark = " ✓" if q_trend.get("mk_significant") else ""
            p_str = f", p={q_trend.get('mk_p', 1):.3f}{sig_mark}"
            ax_q.plot(
                df_q.index, trend_line, color="#333", linewidth=1.0, linestyle="--",
                label=(f"Тренд ({q_trend.get('slope_per_day', 0):+.2f}/сут{p_str})"),
            )
        ax_q.legend(fontsize=8, loc="upper right")
    else:
        ax_q.text(
            0.5, 0.5, "Нет данных дебита",
            ha="center", va="center", transform=ax_q.transAxes,
            fontsize=9, color="#888",
        )
    ax_q.set_ylabel("Q, тыс.м³/сут", fontsize=9)
    ax_q.tick_params(labelsize=8)
    ax_q.grid(True, alpha=0.3, linewidth=0.5)
    ax_q.set_title("Мгновенный дебит Q(t)", fontsize=10, loc="left", pad=4)

    # Маркеры событий на всех трёх графиках
    for ax in (ax_p, ax_dp, ax_q):
        _overlay_event_markers(ax, event_markers)

    # Подсветка top-N окон кандидатов (для этапа адаптации)
    if highlight_windows:
        colors = ["#66bb6a", "#ffa726", "#42a5f5"]  # 1=зелёный, 2=оранж, 3=синий
        for idx, w in enumerate(highlight_windows[:3]):
            start = w.get("start")
            end = w.get("end")
            if not start or not end:
                continue
            # start/end — naive Kungrad. Отрисуем в Kungrad-оси (как и данные).
            color = colors[idx] if idx < len(colors) else "#9e9e9e"
            label = f"Окно #{idx + 1}" if idx < 3 else None
            for ax in (ax_p, ax_dp, ax_q):
                ax.axvspan(start, end, color=color, alpha=0.12,
                           label=label if ax is ax_q else None)

    # Формат даты на нижней оси
    duration_h = (
        df_local.index.max() - df_local.index.min()
    ).total_seconds() / 3600.0
    if duration_h > 48:
        ax_q.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    else:
        ax_q.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))
    for label in ax_q.get_xticklabels():
        label.set_rotation(30)
        label.set_ha("right")

    fig.tight_layout(pad=0.8)

    chart_path = TEMP_DIR.resolve() / f"adapt_combined_{well_number}_{chart_tag}.png"
    fig.savefig(str(chart_path), bbox_inches="tight")
    plt.close(fig)
    return str(chart_path)


# ═══════════════════════════════════════════════════════════════════
# Сравнение этапов (дельты)
# ═══════════════════════════════════════════════════════════════════

def _delta(adapt_val: float | None, obs_val: float | None) -> float | None:
    """Абсолютная дельта: adaptation − observation. None если любое None."""
    if adapt_val is None or obs_val is None:
        return None
    return adapt_val - obs_val


def _delta_pct(adapt_val: float | None, obs_val: float | None) -> float | None:
    """Процентное изменение: (adapt − obs) / obs × 100. None если obs пусто/0."""
    if adapt_val is None or obs_val is None or obs_val == 0:
        return None
    return (adapt_val - obs_val) / abs(obs_val) * 100.0


def _stats_from_observation_snapshot(
    snap: dict,
    obs_from: date | datetime,
    obs_to: date | datetime,
) -> dict[str, Any] | None:
    """Извлечь статистику из snapshot блока observation_analysis.

    Конвертирует формат wz3obs_v1/v2 в формат, совместимый с collect_stage_stats:
    - p_wellhead_* → p_tube_*
    - p_flowline_* → p_line_*
    - q_total_*/q_working_* → flow_*
    - shutdown_min_total (мин) → downtime_hours (ч)

    Возвращает None если snapshot пуст или не содержит ключевых полей.
    """
    if not snap:
        return None

    # Проверяем наличие хотя бы одного ключевого поля
    if not any(snap.get(k) is not None for k in [
        "q_total_median", "q_working_median", "p_wellhead_median", "dp_median"
    ]):
        return None

    # Ручной ввод (архивные скважины без данных манометров): незаполненная
    # метрика — это «неизвестно», а не «ноль». Для снапшотов, посчитанных по
    # датчикам, поведение остаётся прежним (0 как раньше).
    is_manual = bool(snap.get("is_manual"))

    # Конвертируем shutdown_min_total → downtime_hours
    sd_min = snap.get("shutdown_min_total")
    if sd_min is None and is_manual:
        downtime_hours = None
    else:
        sd_min = sd_min or 0
        downtime_hours = float(sd_min) / 60.0 if sd_min else 0.0

    # working_hours из snapshot или расчёт из duration_days и utilization_pct
    working_hours = snap.get("working_hours")
    if working_hours is None:
        duration_days = snap.get("days") or 0
        duration_hours = duration_days * 24.0
        util = snap.get("utilization_pct")
        if util is not None and duration_hours > 0:
            working_hours = duration_hours * util / 100.0
        elif downtime_hours is None:
            # Нет ни простоя, ни КИВ — считать нечего, не выдумываем 100%
            working_hours = None
        else:
            working_hours = max(0, duration_hours - downtime_hours)

    # Нормализация дат
    dt_from = _to_dt(obs_from, end_of_day=False)
    dt_to = _to_dt(obs_to, end_of_day=True)
    duration_h = _duration_hours(dt_from, dt_to)
    duration_days = snap.get("days") or max(1, int((duration_h + 23.9999) // 24))

    return {
        "date_from": dt_from,
        "date_to": dt_to,
        "duration_days": duration_days,
        "duration_hours": round(duration_h, 2),
        "duration_label": _duration_days_str(dt_from, dt_to),
        # Давления: snapshot использует p_wellhead_* / p_flowline_*
        # fallback: вычисляем из chart если нет в snapshot
        "p_tube_median": snap.get("p_wellhead_median"),
        "p_tube_avg": snap.get("p_wellhead_avg") or _calc_avg_from_chart(snap.get("chart"), "p_wellhead"),
        "p_line_median": snap.get("p_flowline_median"),
        "p_line_avg": snap.get("p_flowline_avg") or _calc_avg_from_chart(snap.get("chart"), "p_flowline"),
        "dp_median": snap.get("dp_median"),
        "dp_avg": snap.get("dp_avg"),
        # Дебит: предпочитаем q_working_* (рабочий), fallback на q_total_*
        "flow_median": snap.get("q_working_median") or snap.get("q_total_median"),
        "flow_avg": snap.get("q_working_avg") or snap.get("q_total_avg"),
        "flow_cumulative": snap.get("flow_cumulative") or snap.get("q_cumulative"),
        "actual_avg_flow": snap.get("actual_avg_flow"),
        # Рабочее время
        "working_hours": working_hours,
        "downtime_hours": downtime_hours,
        "hours_with_data": snap.get("hours_with_data") or int(duration_h),
        "utilization_pct": snap.get("utilization_pct"),
        # События (для ручного ввода None = «не заполнено», не «ноль продувок»)
        "purge_count": snap.get("purge_count") if is_manual else (snap.get("purge_count") or 0),
        "reagent_count": snap.get("reagent_count") if is_manual else (snap.get("reagent_count") or 0),
        "reagent_qty": snap.get("reagent_qty") or 0.0,
        "reagent_stats": snap.get("reagent_stats") or [],
        # Тренды (из snapshot, если есть)
        "dp_trend": snap.get("dp_trend"),
        "p_tube_trend": snap.get("p_tube_trend"),
        "p_line_trend": snap.get("p_line_trend"),
        "q_trend": snap.get("q_trend"),
        # Потери
        "downtime_loss": snap.get("downtime_loss"),
        # Графики: None — будут рендериться отдельно, если нужно
        "pressure_chart_path": None,
        "dp_chart_path": None,
        "flow_chart_path": None,
        "combined_chart_path": None,
        "chart_data": _convert_chart_to_chart_data(snap.get("chart")) or snap.get("chart_data") or [],
        "events_for_chart": snap.get("events_for_chart") or snap.get("events") or [],
        # Текстовое описание периода
        "description": snap.get("description") or snap.get("describe"),
        # Описательная статистика (таблица N/Mean/Std/Min/Median/Max)
        "describe": snap.get("describe") or [],
        # Помесячная агрегация
        "monthly": snap.get("monthly") or [],
        "monthly_desc": snap.get("monthly_desc") or [],
        # Интервалы простоев для графиков
        "downtime_periods": snap.get("downtime_periods") or [],
        # Метка источника (для отладки)
        "_source": "snapshot",
    }


def _find_matching_observation_block(
    blocks: list[dict],
    obs_from: date | datetime,
    obs_to: date | datetime,
) -> dict | None:
    """Найти СВЕЖИЙ блок observation_analysis с совпадающим периодом.

    Сравнение по датам (YYYY-MM-DD). Возвращает snapshot из ПОСЛЕДНЕГО
    (самого свежего) блока с совпадающим периодом, или None.

    Блоки отсортированы по (sort_order, created_at) — старые сначала,
    поэтому берём ПОСЛЕДНИЙ совпадающий.
    """
    from datetime import date as _date

    def _normalize_date(d) -> str | None:
        if d is None:
            return None
        if isinstance(d, _date):
            return d.isoformat()[:10]
        return str(d)[:10]

    target_from = _normalize_date(obs_from)
    target_to = _normalize_date(obs_to)

    # Собираем ВСЕ совпадения, берём последний (свежий)
    latest_snap = None
    for b in blocks:
        if b.get("kind") != "observation_analysis":
            continue
        snap = b.get("data_snapshot") or {}
        p = b.get("params") or {}
        block_from = _normalize_date(snap.get("date_from") or p.get("date_from"))
        block_to = _normalize_date(snap.get("date_to") or p.get("date_to"))
        if block_from == target_from and block_to == target_to:
            latest_snap = snap  # перезаписываем — последний будет свежим
    return latest_snap


def build_comparison(obs: dict, adapt: dict) -> dict[str, Any]:
    """Посчитать дельты между этапами."""
    return {
        # Давления
        "delta_p_tube": _delta(adapt["p_tube_median"], obs["p_tube_median"]),
        "delta_p_line": _delta(adapt["p_line_median"], obs["p_line_median"]),
        "delta_dp": _delta(adapt["dp_median"], obs["dp_median"]),
        "delta_p_tube_pct": _delta_pct(adapt["p_tube_median"], obs["p_tube_median"]),
        "delta_p_line_pct": _delta_pct(adapt["p_line_median"], obs["p_line_median"]),
        "delta_dp_pct": _delta_pct(adapt["dp_median"], obs["dp_median"]),
        # Дебит
        "delta_flow_median": _delta(adapt["flow_median"], obs["flow_median"]),
        "delta_flow_avg": _delta(adapt["flow_avg"], obs["flow_avg"]),
        "delta_flow_median_pct": _delta_pct(adapt["flow_median"], obs["flow_median"]),
        "delta_flow_avg_pct": _delta_pct(adapt["flow_avg"], obs["flow_avg"]),
        # Утилизация
        "delta_utilization_pct": _delta(
            adapt["utilization_pct"], obs["utilization_pct"],
        ),
        # События (None-safe: метрика может быть не заполнена — ручной ввод)
        "delta_purge_count": _delta(adapt.get("purge_count"), obs.get("purge_count")),
        "delta_reagent_count": _delta(
            adapt.get("reagent_count"), obs.get("reagent_count"),
        ),
    }


# ═══════════════════════════════════════════════════════════════════
# Автовыводы
# ═══════════════════════════════════════════════════════════════════

def _trend_phrase(trend: dict | None, unit: str, per: str = "сут") -> str:
    """Короткая фраза для тренда: ↑Рост 0.12 кгс/см²/сут (R²=0.83)."""
    if not trend or trend.get("slope_per_day") is None:
        return "недостаточно данных"
    slope = trend.get("slope_per_day") or 0.0
    direction = trend.get("direction", "flat")
    r2 = trend.get("r_squared", 0)
    if direction == "up":
        arrow, word = "↑", "рост"
    elif direction == "down":
        arrow, word = "↓", "снижение"
    else:
        arrow, word = "→", "стабильно"
    return f"{arrow} {word}, {abs(slope):.3f} {unit}/{per} (R²={r2:.2f})"


def generate_stage_narrative(
    stage: dict, stage_name: str, *, with_reagent_interp: bool = True,
) -> str:
    """Текстовое описание этапа: период, работа, характеристики, тренды.

    with_reagent_interp=False: не подмешивать качественную интерпретацию
    через реагент (для этапа наблюдения, где работ ещё нет).
    """
    lines: list[str] = []

    # Период и длительность
    lines.append(
        f"Этап {stage_name} продолжался {stage['duration_days']} сут. "
        f"(с {stage['date_from'].strftime('%d.%m.%Y') if hasattr(stage['date_from'], 'strftime') else stage['date_from']} "
        f"по {stage['date_to'].strftime('%d.%m.%Y') if hasattr(stage['date_to'], 'strftime') else stage['date_to']})."
    )

    # Рабочее время. ВАЖНО: working_hours/downtime_hours/КИВ считаются от duration_h
    # (full_pipeline: working = duration − downtime), поэтому знаменатель фразы —
    # (working + downtime), а НЕ hours_with_data (число часов С ДАННЫМИ, оно меньше
    # и давало абсурд «работала 527 ч из 467 ч»). КИВ = working/(working+downtime).
    wh = stage.get("working_hours") or 0
    hwd = stage.get("hours_with_data") or 0
    kiv = stage.get("utilization_pct")
    dwh = stage.get("downtime_hours") or 0
    total_h = wh + dwh  # согласовано с working/downtime/КИВ (= длительность периода)
    if total_h > 0:
        parts = [f"Скважина работала {wh:.1f} ч из {total_h:.1f} ч периода"]
        if kiv is not None:
            parts.append(f"Коэффициент использования времени (КИВ) составил {kiv:.1f}%")
        if dwh > 0:
            parts.append(f"Зафиксировано {dwh:.1f} ч простоев")
        lines.append(". ".join(parts) + ".")
    else:
        lines.append("За этап отсутствуют данные давления для анализа времени работы.")

    # Давления
    pt, pl, dp = stage.get("p_tube_median"), stage.get("p_line_median"), stage.get("dp_median")
    if pt is not None:
        parts = []
        parts.append(f"Медианное трубное давление составило {pt:.2f} кгс/см²")
        if pl is not None:
            parts.append(f"линейное {pl:.2f} кгс/см²")
        if dp is not None:
            parts.append(f"перепад ΔP = {dp:.2f} кгс/см²")
        lines.append(", ".join(parts) + ".")

    # Дебит
    qm = stage.get("flow_median")
    qa = stage.get("flow_avg")
    cum = stage.get("flow_cumulative")
    qmax = stage.get("q_max")
    qmin = stage.get("q_min")
    qmax_t = stage.get("q_max_time")
    if qm is not None:
        parts = [f"Медианный дебит {qm:.2f} тыс.м³/сут"]
        if qa is not None:
            parts.append(f"средний {qa:.2f} тыс.м³/сут")
        if cum is not None:
            parts.append(f"накопленная добыча {cum:.1f} тыс.м³")
        lines.append(", ".join(parts) + ".")
        # Амплитуда Q
        if qmax is not None and qmin is not None:
            range_line = f"Диапазон Q: от {qmin:.2f} до {qmax:.2f} тыс.м³/сут"
            if qmax_t is not None and hasattr(qmax_t, 'strftime'):
                range_line += f" (пик {qmax_t.strftime('%d.%m.%Y %H:%M')})"
            lines.append(range_line + ".")
    elif qm is None and hwd > 0:
        lines.append("Дебит не рассчитан (недостаточно рабочих часов или отсутствует штуцер).")

    # События
    pc = stage.get("purge_count") or 0
    rc = stage.get("reagent_count") or 0
    rq = stage.get("reagent_qty") or 0
    ev_parts = []
    if pc > 0:
        ev_parts.append(f"{pc} продувок")
    if rc > 0:
        if rq > 0:
            ev_parts.append(f"{rc} вбросов реагента (суммарно {rq:.1f})")
        else:
            ev_parts.append(f"{rc} вбросов реагента")
    if ev_parts:
        lines.append("За этап зафиксировано: " + ", ".join(ev_parts) + ".")

    # Тренды
    trend_lines = []
    if stage.get("p_tube_trend"):
        trend_lines.append(
            f"• Тренд P трубного: {_trend_phrase(stage['p_tube_trend'], 'кгс/см²')}"
        )
    if stage.get("p_line_trend"):
        trend_lines.append(
            f"• Тренд P линейного: {_trend_phrase(stage['p_line_trend'], 'кгс/см²')}"
        )
    if stage.get("dp_trend"):
        trend_lines.append(
            f"• Тренд ΔP: {_trend_phrase(stage['dp_trend'], 'кгс/см²')}"
        )
    if stage.get("q_trend"):
        trend_lines.append(
            f"• Тренд Q: {_trend_phrase(stage['q_trend'], 'тыс.м³')}"
        )
    if trend_lines:
        lines.append("Динамика за этап:")
        lines.extend(trend_lines)

    # Интерпретация трендов (только если разрешено вызывающим)
    if with_reagent_interp:
        interp = _interpret_trends(stage)
        if interp:
            lines.append("Анализ трендов: " + interp)

    return "\n".join(lines)


def _trend_is_significant(tr: dict | None) -> bool:
    """Считаем тренд значимым по Mann-Kendall (новый robust метод).

    Для обратной совместимости с трендами, где ещё не сохранён mk_p,
    используем r_squared > 0.3 (старый критерий).
    """
    if not tr:
        return False
    if "mk_significant" in tr:
        return bool(tr["mk_significant"])
    return (tr.get("r_squared") or 0) > 0.3


def _interpret_trends(stage: dict) -> str:
    """Качественная интерпретация трендов (с правильной физической привязкой).

    Правила:
      * рост Q  → эффективность реагента, удаление воды из ствола.
      * рост ΔP → реагент вспенивает флюид — положительный эффект.
      * рост P_tube без роста Q → возможное вспенивание (набор давления).
      * плато Q + плато ΔP → реагент не контактирует с водой / требуется другой.
      * снижение Q → падение эффективности, накопление жидкости или истощение.
    """
    parts = []
    dp_tr = stage.get("dp_trend")
    q_tr = stage.get("q_trend")
    pt_tr = stage.get("p_tube_trend")

    q_up = q_tr and q_tr.get("direction") == "up" and _trend_is_significant(q_tr)
    q_dn = q_tr and q_tr.get("direction") == "down" and _trend_is_significant(q_tr)
    q_flat = q_tr and not (q_up or q_dn)

    dp_up = dp_tr and dp_tr.get("direction") == "up" and _trend_is_significant(dp_tr)
    dp_dn = dp_tr and dp_tr.get("direction") == "down" and _trend_is_significant(dp_tr)
    dp_flat = dp_tr and not (dp_up or dp_dn)

    if q_up:
        parts.append(
            "рост дебита указывает на эффективность реагента и удаление "
            "воды из ствола"
        )
    elif q_dn:
        parts.append(
            "снижение дебита — возможное накопление жидкости, падение "
            "контакта реагента с водой или истощение"
        )

    if dp_up:
        parts.append(
            "рост ΔP — реагент вспенивает флюид, облегчая вынос воды "
            "(положительный эффект)"
        )
    elif dp_dn:
        parts.append(
            "снижение ΔP может быть связано с накоплением жидкости "
            "в стволе или снижением притока"
        )

    if pt_tr and pt_tr.get("direction") == "down" and _trend_is_significant(pt_tr):
        parts.append(
            "снижение P трубного — очистка ствола от жидкости под "
            "действием реагента"
        )
    elif pt_tr and pt_tr.get("direction") == "up" and _trend_is_significant(pt_tr) and not q_up:
        parts.append(
            "рост P трубного без увеличения дебита — возможное вспенивание "
            "без прорыва"
        )

    # Плато: нет значимых трендов ни по Q, ни по ΔP
    if q_flat and dp_flat:
        parts.append(
            "отсутствует значимая динамика по Q и ΔP — возможно, реагент "
            "не контактирует с водой; рассмотреть другой состав"
        )

    return "; ".join(parts) + "." if parts else ""


def generate_conclusions(
    obs: dict, adapt: dict, comparison: dict,
    optimal: dict | None = None,
) -> list[str]:
    """Сформировать текстовые выводы по правилам.

    Длительности этапов (наблюдение/адаптация/оптимум) берутся из реальных
    статистик; сравнительные показатели (Q, ΔP, простои, продувки) считаются
    по переданному `comparison` — может быть как adapt↔obs, так и optimum↔obs.
    """
    out: list[str] = []

    # Длительности: наблюдение, адаптация, (опционально) оптимум.
    # Раньше здесь была строка "адаптации: {adapt['duration_days']} сут.", но
    # при передаче optimal_regime на месте adapt длительность подменялась на
    # оптимум. Теперь явный триплет.
    def _dur_str(stage: dict) -> str:
        # Человеко-читаемое "7 сут. 17 ч" предпочтительнее округлённого int
        return stage.get("duration_label") or f"{stage.get('duration_days', '—')} сут."
    dur_parts = [
        f"наблюдения: {_dur_str(obs)}",
        f"адаптации: {_dur_str(adapt)}",
    ]
    if optimal is not None:
        dur_parts.append(f"оптимума: {_dur_str(optimal)}")
    out.append("Продолжительность этапа " + ", ".join(dur_parts))

    # Дебит — интерпретируем как показатель эффективности реагента
    dq = comparison["delta_flow_median"]
    dq_pct = comparison["delta_flow_median_pct"]
    if dq is not None and dq_pct is not None:
        if dq_pct > 10:
            out.append(
                f"Медианный дебит вырос на {dq:+.2f} тыс.м³/сут ({dq_pct:+.1f}%) "
                f"по сравнению с этапом наблюдения — положительный эффект "
                f"реагента (вынос воды из ствола)."
            )
        elif dq_pct < -10:
            out.append(
                f"Медианный дебит снизился на {abs(dq):.2f} тыс.м³/сут "
                f"({dq_pct:+.1f}%) по сравнению с этапом наблюдения — "
                f"возможное накопление жидкости или недостаточный контакт "
                f"реагента с водой."
            )
        else:
            out.append(
                f"Дебит стабилен: изменение в пределах погрешности "
                f"({dq_pct:+.1f}%) — если ожидался прирост, реагент "
                f"вероятно не контактирует с водой."
            )

    # Перепад давления — физически связан со вспениванием флюида реагентом
    ddp = comparison["delta_dp"]
    ddp_pct = comparison["delta_dp_pct"]
    if ddp is not None:
        if ddp > 0.5:
            pct_str = f" ({ddp_pct:+.1f}\\%)" if ddp_pct is not None else ""  # \\% для LaTeX
            out.append(
                f"Перепад давления ΔP увеличился на {ddp:+.2f} кгс/см²{pct_str} — "
                f"реагент вспенивает флюид, облегчая вынос воды "
                f"(положительный признак эффективности)."
            )
        elif ddp < -0.5:
            out.append(
                f"Перепад давления ΔP снизился на {abs(ddp):.2f} кгс/см² — "
                f"возможное накопление жидкости в стволе или снижение притока."
            )
        else:
            out.append(
                f"ΔP практически не изменился ({ddp:+.2f} кгс/см²) — "
                f"реагент не оказывает выраженного вспенивающего эффекта."
            )

    # КИВ (коэффициент использования времени) — показатель стабильности
    du = comparison["delta_utilization_pct"]
    if du is not None:
        if du > 5:
            out.append(
                f"КИВ вырос на {du:+.1f} п.п. — скважина стала работать "
                f"стабильнее, меньше простаивает."
            )
        elif du < -5:
            out.append(
                f"КИВ снизился на {abs(du):.1f} п.п. — увеличилась доля "
                f"нерабочего времени."
            )

    # Простои — отдельный важный показатель
    obs_down = obs.get("downtime_hours") or 0
    adapt_down = adapt.get("downtime_hours") or 0
    if obs_down > 0 and adapt_down is not None:
        if obs_down >= 4 or adapt_down >= 4:
            if adapt_down < obs_down * 0.5 and obs_down > 0:
                out.append(
                    f"Время простоев сократилось с {obs_down:.1f} ч (наблюдение) "
                    f"до {adapt_down:.1f} ч (адаптация) — значимое улучшение."
                )
            elif adapt_down > obs_down * 1.5:
                out.append(
                    f"Время простоев выросло с {obs_down:.1f} ч до "
                    f"{adapt_down:.1f} ч — негативный признак."
                )

    # Продувки — чем меньше, тем лучше для скважины и реагента
    dpurge = comparison.get("delta_purge_count")
    if dpurge is None:
        pass  # метрика не заполнена — вывод о продувках не делаем
    elif dpurge < 0:
        out.append(
            f"Количество продувок уменьшилось на {abs(dpurge)} — "
            f"положительный признак эффективности реагента."
        )
    elif dpurge > 0:
        out.append(
            f"Количество продувок увеличилось на {dpurge} — "
            f"возможно, текущий режим реагента недостаточен."
        )

    # Реагенты — факт применения
    if adapt["reagent_count"] > 0 and obs["reagent_count"] == 0:
        out.append(
            f"На этапе адаптации применялись реагенты ({adapt['reagent_count']} "
            f"вбросов, расход {adapt['reagent_qty']:.1f})."
        )

    return out


# ═══════════════════════════════════════════════════════════════════
# Технические данные скважины (§1 отчёта): конструкция, перфорация,
# карта расположения относительно соседей
# ═══════════════════════════════════════════════════════════════════

def _collect_well_tech_data(
    db: Session, well: Well, *, render_map: bool = True,
    neighbor_limit: int = 12,
) -> dict:
    """Собирает данные для §1 «Технические данные» PDF-отчёта.

    Возвращает dict:
      - construction:  параметры конструкции (или None если нет записи)
      - perforation:   список интервалов перфорации (top, bottom, idx)
      - neighbors:     список dict {number, name, lat, lon, distance_km}
      - map_chart_path: абсолютный путь к PNG карты (или None если нет coords)
    """
    out: dict[str, Any] = {
        "construction": None,
        "perforation": [],
        "neighbors": [],
        "map_chart_path": None,
    }

    # ── 1. well_construction (последняя запись по data_as_of) ──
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
        log.warning("well_construction lookup failed for well %s", well.id)
        row = None

    construction_id: int | None = None
    if row:
        construction_id = row[0]
        out["construction"] = {
            "prod_casing_diam_mm":  _safe_num(row[1]),
            "prod_casing_depth_m":  _safe_num(row[2]),
            "current_bottomhole_m": _safe_num(row[3]),
            "horizon":              row[4] or None,
            "tubing_diam_mm":       _safe_num(row[5]),
            "tubing_shoe_depth_m":  _safe_num(row[6]),
            "packer_depth_m":       _safe_num(row[7]),
            "adapter_depth_m":      _safe_num(row[8]),
            "pattern_stuck_depth_m": _safe_num(row[9]),
            "choke_diam_mm":        _safe_num(row[10]),
            "data_as_of":           row[11].isoformat() if row[11] else None,
        }

    # ── 2. Интервалы перфорации ──
    if construction_id:
        try:
            rows = db.execute(text("""
                SELECT interval_index, top_depth_m, bottom_depth_m
                FROM well_perforation_interval
                WHERE well_construction_id = :cid
                ORDER BY interval_index, top_depth_m
            """), {"cid": construction_id}).fetchall()
            out["perforation"] = [
                {
                    "interval_index": r[0],
                    "top_depth_m": _safe_num(r[1]),
                    "bottom_depth_m": _safe_num(r[2]),
                }
                for r in rows
            ]
        except Exception:
            log.warning("perforation lookup failed for well %s", well.id)

    # ── 3. Соседи: все скважины с координатами, кроме текущей ──
    if well.lat is not None and well.lon is not None:
        try:
            from math import asin, cos, radians, sin, sqrt

            def _haversine_km(la1, lo1, la2, lo2):
                R = 6371.0
                la1, lo1, la2, lo2 = map(radians, (la1, lo1, la2, lo2))
                dlat = la2 - la1
                dlon = lo2 - lo1
                a = sin(dlat / 2) ** 2 + cos(la1) * cos(la2) * sin(dlon / 2) ** 2
                return 2 * R * asin(sqrt(a))

            others = (
                db.query(Well)
                .filter(Well.id != well.id,
                        Well.lat.isnot(None), Well.lon.isnot(None))
                .all()
            )
            with_dist = [
                {
                    "id": w.id,
                    "number": str(w.number),
                    "name": w.name,
                    "lat": float(w.lat),
                    "lon": float(w.lon),
                    "distance_km": _haversine_km(
                        float(well.lat), float(well.lon),
                        float(w.lat), float(w.lon),
                    ),
                }
                for w in others
            ]
            with_dist.sort(key=lambda x: x["distance_km"])
            out["neighbors"] = with_dist[:neighbor_limit]
        except Exception:
            log.warning("neighbors lookup failed for well %s", well.id)

    # ── 4. Рендер карты ──
    if render_map and well.lat is not None and well.lon is not None:
        try:
            from backend.services.well_map_renderer import render_well_map_png
            _ensure_dirs()
            map_path = TEMP_DIR / f"well_map_{well.id}.png"
            rendered = render_well_map_png(
                active={
                    "number": str(well.number),
                    "name": well.name,
                    "lat": float(well.lat),
                    "lon": float(well.lon),
                },
                neighbors=out["neighbors"],
                output_path=map_path,
            )
            if rendered:
                # xelatex запускается с cwd=TEMP_DIR.resolve() — путь должен
                # быть абсолютным, иначе \includegraphics не найдёт файл.
                out["map_chart_path"] = str(Path(rendered).resolve())
        except Exception:
            log.exception("well map render failed for well %s", well.id)

    return out


def _safe_num(v) -> float | None:
    """SQL-numeric → float | None (NaN/Inf тоже → None)."""
    if v is None:
        return None
    try:
        f = float(v)
        if np.isnan(f) or np.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _build_chart_captions(analysis: dict, lang: str = "ru") -> dict[str, str]:
    """Короткие динамические подписи к 4 графикам §2 PDF-отчёта.

    Возвращает dict {pressures, dp, flow_dt, monthly} → строка-предложение
    с ключевыми числами (медианы, диапазоны, простой). Текст plain, без
    LaTeX-команд: дополнительное экранирование происходит в роутере.
    """
    out: dict[str, str] = {}
    _en = (lang == "en")

    # Pressures
    pieces: list[str] = []
    if analysis.get("p_wellhead_median") is not None:
        pieces.append((f"Wellhead P med. {analysis['p_wellhead_median']:.1f}" if _en
                       else f"P устья мед. {analysis['p_wellhead_median']:.1f}"))
    if analysis.get("p_flowline_median") is not None:
        pieces.append((f"Flowline P med. {analysis['p_flowline_median']:.1f}" if _en
                       else f"P шлейфа мед. {analysis['p_flowline_median']:.1f}"))
    if pieces:
        out["pressures"] = (
            ("Daily dynamics of wellhead, annulus, flowline and static pressures. "
             if _en else
             "Динамика устьевого, затрубного, линейного и статического давлений по суткам. ")
            + ", ".join(pieces) + (" kgf/cm²." if _en else " кгс/см².")
        )

    # ΔP
    if analysis.get("dp_median") is not None:
        dp_med = analysis["dp_median"]; dp_avg = analysis.get("dp_avg")
        avg_part = (f", ср. {dp_avg:.2f}" if dp_avg is not None else "")
        if _en:
            avg_part_en = (f", avg {dp_avg:.2f}" if dp_avg is not None else "")
            out["dp"] = (
                f"Daily differential pressure (wellhead minus line). "
                f"Med. {dp_med:.2f}{avg_part_en} kgf/cm². "
                f"A rising differential is a sign of improved well performance "
                f"(higher flow rate, a more stable regime)."
            )
        else:
            out["dp"] = (
                f"Перепад давления по суткам (устье минус линия). "
                f"Мед. {dp_med:.2f}{avg_part} кгс/см². "
                f"Рост перепада — признак улучшения работы скважины "
                f"(рост дебита, более стабильный режим)."
            )

    # Flow + downtime (с помесячными пунктирными линиями тренда Q)
    pieces = []
    if analysis.get("q_total_avg") is not None:
        pieces.append((f"average total Q {analysis['q_total_avg']:.1f}" if _en
                       else f"среднее Q общий {analysis['q_total_avg']:.1f}"))
    if analysis.get("q_working_avg") is not None:
        pieces.append((f"average operating Q {analysis['q_working_avg']:.1f}" if _en
                       else f"среднее Q рабочий {analysis['q_working_avg']:.1f}"))
    sd_total = analysis.get("shutdown_min_total") or 0
    sd_days = analysis.get("shutdown_days_count") or 0
    if pieces:
        cap = (
            ("Lines — total and operating Q (left axis), bars — downtime in min/day "
             "(right axis). Dashed — the linear regression line (trend) FOR EACH "
             "CALENDAR MONTH separately; the number next to the line is the slope, "
             "10³ m³/day per day. " if _en else
             "Линиями — Q общий и рабочий (левая ось), барами — простой "
             "в мин/сут (правая ось). Пунктир — линия линейной регрессии "
             "(тренд) ПО КАЖДОМУ КАЛЕНДАРНОМУ МЕСЯЦУ отдельно; число рядом с линией — "
             "наклон, тыс.м³/сут за день. ")
            + ", ".join(pieces) + (" 10³ m³/day." if _en else " тыс.м³/сут.")
        )
        if sd_total > 0:
            cap += ((f" Total downtime {sd_total:.0f} min "
                     f"(~{sd_total/60:.1f} h over {sd_days} days).") if _en else
                    (f" Простой суммарно {sd_total:.0f} мин "
                     f"(~{sd_total/60:.1f} ч за {sd_days} сут.)."))
        else:
            cap += (" No downtime was recorded during the period." if _en
                    else " Простоев за период не зафиксировано.")
        # Помесячные тренды Q общ. — короткая сводка (если months есть)
        months = analysis.get("months") or []
        per_month = []
        for m in months:
            slope = m.get("trend_q_total")
            label = m.get("month_label") or m.get("month")
            if slope is not None and label:
                per_month.append(f"{label} {slope:+.2f}")
        if per_month:
            cap += ((" Monthly slope of total Q: " if _en
                     else " Помесячный наклон Q общ.: ") + "; ".join(per_month) + ".")
        out["flow_dt"] = cap

    # Monthly bars
    months = analysis.get("months") or []
    if months:
        out["monthly"] = (
            (f"Monthly values of total and operating Q (mean and median) — "
             f"{len(months)} months in the sample. The median is more robust to "
             f"outliers and downtime, so it gives a «calmer» estimate of the regime "
             f"than the mean." ) if _en else
            (f"Помесячные значения Q общ. и Q раб. (среднее и медиана) — "
             f"{len(months)} мес. в выборке. Медиана устойчивее к выбросам "
             f"и простоям, поэтому даёт более «спокойную» оценку режима, "
             f"чем среднее.")
        )

    return out


def _build_observation_intro(
    db: Session, well_id: int, obs_from: datetime, obs_to: datetime,
    lang: str = "ru",
) -> dict[str, Any]:
    """Сводка для §3.1: дата приёмки, список датчиков, шлюз дозирования.

    Источники:
      - equipment_installation JOIN equipment JOIN lora_sensors
        (датчики, активные на момент этапа наблюдения).
      - Шлюз дозирования — статичный текст «Шлюз устьевой ШУ 50-36-550».

    Возвращает dict (для прокидывания в LaTeX-шаблон):
      {
        "sensors": [{serial, label, position, position_label,
                     installed_at, installed_at_fmt}, ...],
        "earliest_install_dt": datetime | None,
        "earliest_install_fmt": "DD.MM.YYYY" | None,
        "acceptance_date_fmt": "DD.MM.YYYY",  # дата приёмки
        "gateway_text": "...",  # описание шлюза
        "intro_text": "...",   # готовая фраза целиком
      }
    """
    obs_from_dt = obs_from
    obs_to_dt = obs_to
    sensors: list[dict[str, Any]] = []
    try:
        rows = db.execute(text("""
            SELECT ls.serial_number, ls.label, ls.csv_column,
                   ei.installed_at, ei.removed_at
            FROM equipment_installation ei
            JOIN equipment e ON e.id = ei.equipment_id
            JOIN lora_sensors ls ON ls.serial_number = e.serial_number
            WHERE ei.well_id = :wid
              AND ei.installed_at <= :obs_to
              AND (ei.removed_at IS NULL OR ei.removed_at >= :obs_from)
            ORDER BY ei.installed_at ASC
        """), {
            "wid": well_id, "obs_from": obs_from_dt, "obs_to": obs_to_dt,
        }).fetchall()
    except Exception:
        log.exception("observation-intro sensor query failed for well %s",
                      well_id)
        rows = []

    for serial, label, csv_col, installed_at, _removed_at in rows:
        position = "tube" if csv_col == "Ptr" else "line"
        if lang == "en":
            position_label = "wellhead" if position == "tube" else "flowline"
        else:
            position_label = "устье" if position == "tube" else "шлейф"
        sensors.append({
            "serial": serial,
            "label": label,
            "position": position,
            "position_label": position_label,
            "installed_at": installed_at,
            "installed_at_fmt": (
                installed_at.strftime("%d.%m.%Y")
                if hasattr(installed_at, "strftime") else None
            ),
        })

    earliest_dt = None
    if sensors:
        with_dt = [s for s in sensors if s.get("installed_at")]
        if with_dt:
            earliest_dt = min(s["installed_at"] for s in with_dt)
    earliest_fmt = (earliest_dt.strftime("%d.%m.%Y")
                    if earliest_dt else None)

    # Дата приёмки: ранняя установка датчика, иначе старт этапа наблюдения.
    if earliest_dt:
        acceptance_date = earliest_dt
    else:
        acceptance_date = obs_from_dt
    acceptance_fmt = acceptance_date.strftime("%d.%m.%Y")

    gateway_text = (
        "Для дозирования реагента на устье установлен "
        "Шлюз устьевой ШУ\\,50--36--550."
    )

    # Текст-вступление: ГРАМОТНО СОСТАВЛЕННЫЙ по данным датчиков (не дословные тезисы).
    # ЧИСТЫЙ текст (без LaTeX-разметки) — используется и в PDF (§3.1), и в HTML
    # (через /observation-intro). Смысл: НАБЛЮДЕНИЕ за фактическим режимом, НЕ адаптация.
    if sensors:
        # Позиции установки (устье/шлейф) для осмысленной фразы.
        seen_pos: list[str] = []
        for s in sensors:
            pl = s.get("position_label")
            if pl and pl not in seen_pos:
                seen_pos.append(pl)
        pos_phrase = (" и ".join(f"на {p}е" if p.endswith("ь") else f"на {p}"
                                 for p in seen_pos)
                      if seen_pos else "на устье и на шлейфе")
        if lang == "en":
            _pos_en = (" and ".join(("at the wellhead" if p.startswith("усть") else
                                     "on the flowline") for p in seen_pos)
                       if seen_pos else "at the wellhead and on the flowline")
            intro_text = (
                f"Since {acceptance_fmt} the well has been under observation of its actual "
                f"operating regime: wellhead and flowline pressure are recorded continuously, "
                f"from which the gas flow rate is calculated and downtime is accounted for, "
                f"in order to analyse the current condition of the well before the adaptation "
                f"works begin. The measurements are taken by autonomous pressure sensors of "
                f"the SMOD system installed {_pos_en} (the list of sensors is given in "
                f"table 3.1, their technical characteristics in table 3.1.1)."
            )
        else:
            intro_text = (
                f"С {acceptance_fmt} на скважине ведётся наблюдение за фактическим режимом "
                f"её работы: непрерывно фиксируются устьевое и линейное давление, по которым "
                f"рассчитывается дебит газа и учитываются простои, — с целью анализа текущего "
                f"состояния скважины до начала работ по адаптации. Измерения выполняются "
                f"автономными датчиками давления системы SMOD, установленными {pos_phrase} "
                f"(перечень датчиков приведён в табл. 3.1, их технические характеристики — "
                f"в табл. 3.1.1)."
            )
    else:
        if lang == "en":
            intro_text = (
                f"Since {acceptance_fmt} the well has been under observation of its actual "
                f"operating regime: wellhead and flowline pressure are recorded continuously, "
                f"from which the gas flow rate is calculated and downtime is accounted for, "
                f"in order to analyse the current condition of the well before the adaptation "
                f"works begin. The measurements are taken by pressure sensors of the SMOD system."
            )
        else:
            intro_text = (
                f"С {acceptance_fmt} на скважине ведётся наблюдение за фактическим режимом "
                f"её работы: непрерывно фиксируются устьевое и линейное давление, по которым "
                f"рассчитывается дебит газа и учитываются простои, — с целью анализа текущего "
                f"состояния скважины до начала работ по адаптации. Измерения выполняются "
                f"датчиками давления системы SMOD."
            )

    return {
        "sensors": sensors,
        "earliest_install_dt": earliest_dt,
        "earliest_install_fmt": earliest_fmt,
        "acceptance_date_fmt": acceptance_fmt,
        "gateway_text": gateway_text,
        "intro_text": intro_text,
    }


def _build_adaptation_intro(
    db: Session, well_id: int, well_number: str,
    adapt_from: datetime, adapt_to: datetime,
) -> dict[str, Any]:
    """Сводка для §4.1: введение в этап адаптации с информацией о датчиках.

    Возвращает dict:
      {
        "sensors": [{serial, model, position_label}, ...],
        "date_from_fmt": "DD.MM.YYYY",
        "date_to_fmt": "DD.MM.YYYY",
        "intro_text": "...",   # готовая фраза целиком
        "intro_text_tex": "...",  # LaTeX-escaped версия
      }
    """
    sensors: list[dict[str, Any]] = []
    try:
        rows = db.execute(text("""
            SELECT e.serial_number, e.name, ls.csv_column
            FROM equipment_installation ei
            JOIN equipment e ON e.id = ei.equipment_id
            LEFT JOIN lora_sensors ls ON ls.serial_number = e.serial_number
            WHERE ei.well_id = :wid
              AND ei.installed_at <= :adapt_to
              AND (ei.removed_at IS NULL OR ei.removed_at >= :adapt_from)
              AND e.name ILIKE '%SMOD%'
            ORDER BY ei.installed_at ASC
        """), {
            "wid": well_id, "adapt_from": adapt_from, "adapt_to": adapt_to,
        }).fetchall()
    except Exception:
        log.exception("adaptation-intro sensor query failed for well %s", well_id)
        rows = []

    sensor_serials = []
    sensor_model = None
    for serial, name, csv_col in rows:
        position_label = "устье" if csv_col == "Ptr" else "шлейф" if csv_col else "—"
        sensors.append({
            "serial": serial,
            "model": name,
            "position_label": position_label,
        })
        sensor_serials.append(serial)
        if not sensor_model and name:
            sensor_model = name

    date_from_fmt = adapt_from.strftime("%d.%m.%Y")
    date_to_fmt = adapt_to.strftime("%d.%m.%Y")

    # Формируем текст введения
    if sensors:
        serials_str = ", ".join(sensor_serials)
        model_str = sensor_model or "SMOD"
        intro_text = (
            # Формулировка задана заказчиком (2026-07-29).
            f"В период с {date_from_fmt} по {date_to_fmt} в рамках оптимизации "
            f"работы скважины проводилось дозирование ТПАВ с выбранной "
            f"периодичностью. "
            f"Параметры работы скважины фиксировались в режиме реального времени "
            f"датчиками {model_str} (серийные номера: {serials_str}). "
            f"Частота опроса — 1 измерение в минуту."
        )
    else:
        intro_text = (
            # Формулировка задана заказчиком (2026-07-29).
            f"В период с {date_from_fmt} по {date_to_fmt} в рамках оптимизации "
            f"работы скважины проводилось дозирование ТПАВ с выбранной "
            f"периодичностью."
        )

    # LaTeX-версия
    from backend.services.daily_report_service import _tex_escape
    intro_text_tex = _tex_escape(intro_text)

    return {
        "sensors": sensors,
        "date_from_fmt": date_from_fmt,
        "date_to_fmt": date_to_fmt,
        "intro_text": intro_text,
        "intro_text_tex": intro_text_tex,
    }


def _build_monthly_uzkor_unitool_blocks(
    month_descriptions: list[dict],
    months: list[dict],
    unitool_by_month: dict,
    unitool_meta: dict,
) -> list[dict]:
    """Готовит для PDF помесячные блоки UzKor + UniTool.

    Зеркало JS-логики в customer_daily.html (≈4366-4429). Для каждой записи
    `month_descriptions` (получена из snapshot.monthly_desc) собирает:

      {
        "label":     "Январь 2026",
        "uzkor": {
          "text":  "За месяц в выборке … (полный текст UzKorGaz)"
        },
        "unitool": {              # отсутствует, если данных UniTool нет
          "available":   True/False,
          "days":        15,                  # сут измерений UniTool
          "lines": [                          # готовые строки-факты
            "За месяц записано 15 сут измерений.",
            "Q (расчётный): среднее 14.3, медиана 14.5 тыс.м³/сут.",
            ...
          ],
          "compat_text": "Сопоставимо…" | "⚠ Несопоставимо…" | "",
        }
      }

    Если UniTool overlay вообще не включён (`unitool_meta` пустой и by_month
    пустой) — поле `unitool` в результате не появляется (блок не рисуется).
    """
    def _fnum(v, d: int = 2) -> str:
        if v is None:
            return "—"
        try:
            f = float(v)
            if f != f:
                return "—"
            return f"{f:.{d}f}"
        except (TypeError, ValueError):
            return "—"

    def _pct_signed(v) -> str:
        if v is None:
            return ""
        try:
            f = float(v)
            if f != f:
                return ""
            return ("+" if f >= 0 else "") + f"{f:.1f}\\%"  # \\% для LaTeX
        except (TypeError, ValueError):
            return ""

    cust_by_label = {m.get("month_label"): m for m in (months or [])}
    has_unitool_overlay = bool(unitool_by_month) or bool(unitool_meta)
    out: list[dict] = []

    def _escape_pct(s: str) -> str:
        """Экранирует % как \\% для LaTeX, если ещё не экранировано."""
        import re
        # Заменяем % на \%, но не трогаем уже экранированные \%
        return re.sub(r'(?<!\\)%', r'\\%', s)

    for d in month_descriptions or []:
        label = d.get("label") or ""
        # Экранируем % в тексте из snapshot (старые снимки могут содержать голый %)
        raw_text = d.get("text") or ""
        item: dict = {"label": label, "uzkor": {"text": _escape_pct(raw_text)}}

        if not has_unitool_overlay:
            out.append(item)
            continue

        o = unitool_by_month.get(label) or {}
        cust_r = cust_by_label.get(label) or {}

        if o and o.get("days"):
            lines: list[str] = []
            lines.append(f"За месяц записано {int(o.get('days'))} сут измерений.")
            if o.get("mean_q") is not None or o.get("median_q") is not None:
                lines.append(
                    f"Q (расчётный): среднее {_fnum(o.get('mean_q'))}, "
                    f"медиана {_fnum(o.get('median_q'))} тыс.м³/сут."
                )
            if o.get("mean_dp") is not None or o.get("median_dp") is not None:
                lines.append(
                    f"Перепад давления: среднее {_fnum(o.get('mean_dp'))}, "
                    f"медиана {_fnum(o.get('median_dp'))} кгс/см²."
                )
            if o.get("mean_p_tube") is not None:
                lines.append(
                    f"Среднее устьевое давление: {_fnum(o.get('mean_p_tube'))} кгс/см²."
                )

            cust_days = int(cust_r.get("days") or 0)
            our_days = int(o.get("days") or 0)
            denom = max(cust_days, our_days)
            cmp_ratio = (abs(cust_days - our_days) / denom * 100.0) if denom else 0.0
            compat = cmp_ratio <= 10.0

            if compat and cust_r.get("mean_q_total") not in (None, 0) \
                    and o.get("mean_q") is not None:
                try:
                    dQ = (float(o["mean_q"]) - float(cust_r["mean_q_total"])) \
                        / float(cust_r["mean_q_total"]) * 100.0
                except (TypeError, ValueError, ZeroDivisionError):
                    dQ = None
                dDp = None
                if cust_r.get("mean_dp") not in (None, 0) \
                        and o.get("mean_dp") is not None:
                    try:
                        dDp = (float(o["mean_dp"]) - float(cust_r["mean_dp"])) \
                            / float(cust_r["mean_dp"]) * 100.0
                    except (TypeError, ValueError, ZeroDivisionError):
                        dDp = None
                parts: list[str] = []
                if dQ is not None:
                    parts.append(
                        f"Q {'↑' if dQ >= 0 else '↓'} {_pct_signed(dQ)}"
                    )
                if dDp is not None:
                    parts.append(
                        f"ΔP {'↑' if dDp >= 0 else '↓'} {_pct_signed(dDp)}"
                    )
                if parts:
                    lines.append("Расхождение с UzKorGaz: " + ", ".join(parts) + ".")

            compat_text = (
                f"Сопоставимо с UzKorGaz ({cust_days} сут): "
                f"разница {cmp_ratio:.1f}\\% ≤ 10\\%."  # \\% для LaTeX
                if compat else
                f"⚠ Несопоставимо с UzKorGaz ({cust_days} сут): "
                f"разница {cmp_ratio:.1f}\\% > 10\\%."  # \\% для LaTeX
            )

            item["unitool"] = {
                "available": True,
                "days": our_days,
                "lines": lines,
                "compat_text": compat_text,
            }
        else:
            equip_dt = unitool_meta.get("equip_dt") if unitool_meta else None
            note = (
                f"UniTool: нет данных за этот месяц"
                + (f" (датчик установлен {str(equip_dt)[:10]})." if equip_dt else ".")
            )
            item["unitool"] = {
                "available": False,
                "days": 0,
                "lines": [note],
                "compat_text": "",
            }

        out.append(item)

    return out


def _enrich_period_with_customer_data(
    db: Session, well: Well,
    period_from: date, period_to: date,
    analysis: dict, render_charts: bool, p_idx: int,
    block_snapshot: dict | None = None,
    chart_dir: Path | None = None,
    report_lang: str = "ru",
) -> None:
    """Дополняет analysis-словарь данными со страницы /customer-daily.

    Принцип (см. TZ_chapter2_customer_data.md §3.1):
    **snapshot — единственный источник правды для PDF.** Если
    `block_snapshot` передан и содержит ключевые поля (describe/monthly/
    monthly_desc/chart/unitool/strict_compare) — берём их оттуда.
    Если snapshot пустой (старые блоки) — fallback на пересчёт из well_daily.

    Поля analysis:
      - describe (описательная статистика, 8 колонок)
      - months   (помесячная агрегация и тренды)
      - month_descriptions (текст по месяцам)
      - month_descriptions_blocks (UzKor + UniTool блоки на каждый месяц)
      - overlap_blocks (3 текстовых блока UzKorGaz/UniTool/Совместный)
      - strict_compare (таблица строгого сравнения, из snapshot)
      - unitool_daily (для overlay на 4 графиках, из snapshot)
      - unitool_by_month (по месяцам, из snapshot — для блоков UniTool)
      - chart_paths (4 PNG-пути)

    chart_dir: эфемерный temp-каталог per-request (если None — TEMP_DIR).
    Используется чтобы PNG не накапливались в static/generated/temp.

    Изменяет analysis in-place. Все ошибки молча проглатываются — глава
    останется частичной, но не упадёт.
    """
    try:
        from backend.services.customer_daily_service import (
            load_for_well, describe_well_period,
            monthly_stats, monthly_description, well_chart_payload,
            period_summary_text, build_overlap_blocks,
        )
    except Exception:
        log.exception("customer_daily_service import failed")
        return

    snap = block_snapshot or {}

    # ── 3 текстовых блока + строгое сравнение + unitool overlay из snapshot ──
    # Это ЕДИНСТВЕННЫЙ источник для этих элементов: пересчёта нет.
    try:
        from backend.services.daily_report_service import _tex_escape
        raw_overlap = build_overlap_blocks(snap, report_lang) or []
        # Эскейпим title и lines.{label,value} — они приходят из снапшота
        # и могут содержать LaTeX-спецсимволы (типичный случай: "well_daily").
        for _ob in raw_overlap:
            if _ob.get("title"):
                _ob["title"] = _tex_escape(str(_ob["title"]))
            for _ln in (_ob.get("lines") or []):
                if _ln.get("label"):
                    _ln["label"] = _tex_escape(str(_ln["label"]))
                if _ln.get("value"):
                    _ln["value"] = _tex_escape(str(_ln["value"]))
        analysis["overlap_blocks"] = raw_overlap
    except Exception:
        log.exception("build_overlap_blocks failed")
        analysis["overlap_blocks"] = []
    analysis["strict_compare"] = snap.get("strict_compare") or None
    analysis["unitool_daily"]  = ((snap.get("unitool") or {}).get("daily")) or None
    # by_month: dict ключ → {days, mean_q, median_q, mean_dp, median_dp, mean_p_tube}.
    # Ключи продублированы в snapshot (YYYY-MM и "Месяц YYYY") — берём как есть.
    analysis["unitool_by_month"] = ((snap.get("unitool") or {}).get("by_month")) or {}
    # Метаданные UniTool для пояснений в блоках по месяцам без данных.
    _ut = snap.get("unitool") or {}
    analysis["unitool_meta"] = {
        "equip_dt": _ut.get("equip_dt"),
        "first_date": _ut.get("first_date"),
        "last_date": _ut.get("last_date"),
        "choke_mm": _ut.get("choke_mm"),
    } if _ut else {}

    # Готовим 5 строк таблицы строгого сравнения (для LaTeX).
    # snapshot.strict_compare: {cust_q_total,cust_q_working,cust_dp,cust_p_tube,
    #   cust_p_line, our_q, our_dp, our_p_tube, our_p_line} с {n,mean,median,...}
    sc = analysis["strict_compare"]
    if sc:
        def _f(v, d=2):
            try:
                f = float(v);
                if f != f or f in (float('inf'), float('-inf')): return "—"
                return f"{f:.{d}f}"
            except (TypeError, ValueError):
                return "—"
        def _sf(v, d=2):
            try:
                f = float(v)
                if f != f: return "—"
                return f"{f:+.{d}f}"
            except (TypeError, ValueError):
                return "—"
        def _delta(o, c):
            if o is None or c is None: return None
            try: return float(o) - float(c)
            except (TypeError, ValueError): return None
        rows = []
        for label, ckey, okey in (
            ("Q общий, тыс.м³/сут", "cust_q_total", "our_q"),
            ("Q рабочий, тыс.м³/сут", "cust_q_working", "our_q"),
            ("ΔP, кгс/см²", "cust_dp", "our_dp"),
            ("P устье, кгс/см²", "cust_p_tube", "our_p_tube"),
            ("P шлейф, кгс/см²", "cust_p_line", "our_p_line"),
        ):
            c = sc.get(ckey) or {}
            o = sc.get(okey) or {}
            rows.append({
                "label":         label,
                "cust_mean":     _f(c.get("mean")),
                "cust_median":   _f(c.get("median")),
                "our_mean":      _f(o.get("mean")),
                "our_median":    _f(o.get("median")),
                "delta_mean":    _sf(_delta(o.get("mean"),   c.get("mean"))),
                "delta_median":  _sf(_delta(o.get("median"), c.get("median"))),
            })
        analysis["strict_compare_rows"] = rows
    else:
        analysis["strict_compare_rows"] = []

    try:
        df = load_for_well(db, str(well.number),
                           d_from=period_from, d_to=period_to)
    except Exception:
        log.exception("load_for_well failed for %s %s..%s",
                      well.number, period_from, period_to)
        return

    if df is None or df.empty:
        analysis["describe"] = []
        analysis["months"] = []
        analysis["month_descriptions"] = []
        analysis["chart_paths"] = {}
        return

    # describe — из snapshot если есть, иначе пересчитываем
    if snap.get("describe"):
        analysis["describe"] = snap["describe"]
        # Подписи строк заморожены по-русски; для EN подменяем по ключу param
        # (числа из снапшота не трогаем).
        if report_lang == "en":
            try:
                from backend.services.customer_daily_service import _param_labels
                _pl = _param_labels("en")
                analysis["describe"] = [
                    dict(r, label=_pl.get(r.get("param"), r.get("label")))
                    for r in (snap["describe"] or [])
                ]
            except Exception:
                log.exception("describe labels(en) failed")
    else:
        try:
            analysis["describe"] = describe_well_period(df, lang=report_lang) or []
        except Exception:
            log.exception("describe_well_period failed")
            analysis["describe"] = []

    # monthly + monthly_desc — из snapshot если есть, иначе пересчитываем
    if snap.get("monthly"):
        analysis["months"] = snap["monthly"]
        if report_lang == "en":
            try:
                from backend.services.customer_daily_service import _month_label
                analysis["months"] = [
                    dict(m, month_label=_month_label(m.get("month_label") or "", "en"))
                    for m in (snap["monthly"] or [])
                ]
            except Exception:
                log.exception("month labels(en) failed")
        # Текст в снапшоте заморожен по-русски. Для EN пересобираем ТЕКСТ из тех
        # же замороженных чисел (snapshot-only не нарушается: пересчёта из сырых
        # данных нет) — иначе английский отчёт содержит русские абзацы.
        if report_lang == "en":
            try:
                analysis["month_descriptions"] = monthly_description(
                    snap["monthly"], lang="en") or []
            except Exception:
                log.exception("monthly_description(en) failed")
                analysis["month_descriptions"] = snap.get("monthly_desc") or []
        else:
            analysis["month_descriptions"] = snap.get("monthly_desc") or []
    else:
        try:
            months = monthly_stats(df) or []
            analysis["months"] = months
            analysis["month_descriptions"] = monthly_description(months, lang=report_lang) or []
        except Exception:
            log.exception("monthly_stats / description failed")
            analysis.setdefault("months", [])
            analysis.setdefault("month_descriptions", [])

    # Динамическая сводка периода (1–2 предложения с ключевыми числами).
    try:
        analysis["period_summary"] = period_summary_text(
            analysis, analysis.get("months") or [], lang=report_lang,
        )
    except Exception:
        log.exception("period_summary_text failed")
        analysis["period_summary"] = ""

    # ── Помесячные блоки UzKor + UniTool (для §«Развёрнутое описание»). ──
    # Зеркало JS-логики в customer_daily.html (≈ строки 4366-4429): для каждой
    # записи в month_descriptions добавляем UniTool-блок с метриками датчика
    # и оценкой «сопоставимо / несопоставимо» (разница длительности ≤ 10%).
    analysis["month_descriptions_blocks"] = _build_monthly_uzkor_unitool_blocks(
        analysis.get("month_descriptions") or [],
        analysis.get("months") or [],
        analysis.get("unitool_by_month") or {},
        analysis.get("unitool_meta") or {},
    )

    # Динамические подписи графиков (короткие, с числами для PDF-caption).
    try:
        analysis["chart_captions"] = _build_chart_captions(analysis, report_lang)
    except Exception:
        log.exception("chart captions build failed")
        analysis["chart_captions"] = {}

    # ── 4 PNG-диаграммы ──
    chart_paths: dict[str, str] = {}
    if render_charts:
        try:
            from backend.services import customer_chart_renderer as ccr
            payload = well_chart_payload(df)
            # Эфемерный каталог per-request — PNG не лежат в static/generated/temp.
            # Если chart_dir не задан (старые вызовы) — fallback на TEMP_DIR.
            if chart_dir is not None:
                chart_dir.mkdir(parents=True, exist_ok=True)
                base = chart_dir / f"cust_p{p_idx}_w{well.id}"
            else:
                _ensure_dirs()
                base = TEMP_DIR / f"cust_p{p_idx}_w{well.id}"

            # Передаём overlay UniTool (если есть в snapshot) в каждый рендер.
            # Поддерживают параметр render_pressures/dp/flow_dt (см. §6.1 ТЗ).
            _overlay = analysis.get("unitool_daily")
            renders = (
                ("pressures",    ccr.render_pressures_chart),
                ("dp",           ccr.render_dp_chart),
                ("flow_dt",      ccr.render_flow_downtime_chart),
            )
            for key, fn in renders:
                try:
                    out = fn(payload, str(base) + f"_{key}.png",
                             unitool_overlay=_overlay)
                    if out:
                        chart_paths[key] = str(Path(out).resolve())
                except Exception:
                    log.exception("customer chart %s failed", key)

            try:
                m_out = ccr.render_monthly_bars(
                    analysis.get("months") or [],
                    str(base) + "_monthly.png",
                )
                if m_out:
                    chart_paths["monthly"] = str(Path(m_out).resolve())
            except Exception:
                log.exception("customer chart monthly failed")
        except Exception:
            log.exception("customer chart renderer setup failed")

    analysis["chart_paths"] = chart_paths

    # Адаптивная раскладка графиков для LaTeX. Шаблон итерирует ряды
    # (по 1-2 графика в ряду). Зависит от parts.* и chart_paths.
    analysis["chart_grid_rows"] = _build_chart_grid_rows(
        analysis.get("parts") or {}, chart_paths,
        analysis.get("chart_captions") or {}, report_lang,
    )


def _build_chart_grid_rows(
    parts: dict, chart_paths: dict, chart_captions: dict, lang: str = "ru",
) -> list[list[dict]]:
    """Готовит адаптивную сетку графиков для LaTeX-шаблона.

    Возвращает список рядов, где каждый ряд — список графиков
    (`{key, path, label, caption}`). Включает только графики, у которых
    есть и `parts[key]=True`, и реальный PNG-путь.

    Раскладка:
      4 графика  →  2×2  (2 ряда по 2)
      3 графика  →  1×2 + 1×1 на отдельной строке (full-width)
      2 графика  →  1×2  (одна строка)
      1 график   →  1×1  (full-width)
      0          →  пусто

    Этим решается проблема «дырки в 2×2 при отключении графика»:
    раскладка адаптируется под количество включённых.
    """
    labels = ({
        "pressures": "Pressures, kgf/cm²",
        "dp":        "Differential pressure, kgf/cm²",
        "flow_dt":   "Flow rates and downtime",
        "monthly":   "By month: Q",
    } if lang == "en" else {
        "pressures": "Давления, кгс/см²",
        "dp":        "Перепад давления, кгс/см²",
        "flow_dt":   "Дебиты и простой",
        "monthly":   "Помесячно: Q",
    })
    part_keys = {
        "pressures": "pressures_chart",
        "dp":        "dp_chart",
        "flow_dt":   "flow_dt_chart",
        "monthly":   "monthly_chart",
    }

    enabled: list[dict] = []
    for key in ("pressures", "dp", "flow_dt", "monthly"):
        if not parts.get(part_keys[key], True):
            continue
        path = chart_paths.get(key)
        if not path:
            continue
        enabled.append({
            "key":     key,
            "path":    path,
            "label":   labels[key],
            "caption": chart_captions.get(key) or "",
        })

    n = len(enabled)
    if n == 0:
        return []
    if n == 1:
        return [[enabled[0]]]
    if n == 2:
        return [enabled[:2]]
    if n == 3:
        # Первые два в паре, третий full-width — визуально лучше «1×3 в ряд».
        return [enabled[:2], [enabled[2]]]
    # n >= 4: первые 4 разбиваем 2×2, остальные (теоретически невозможно сейчас,
    # но на вырост — full-width одиночные).
    rows = [enabled[:2], enabled[2:4]]
    for extra in enabled[4:]:
        rows.append([extra])
    return rows


# ═══════════════════════════════════════════════════════════════════
# Основной сборщик данных (для debug-эндпоинта Этапа 1)
# ═══════════════════════════════════════════════════════════════════

def collect_report_data(
    db: Session, well_id: int,
    obs_from: date | datetime | None = None,
    obs_to: date | datetime | None = None,
    adapt_from: date | datetime | None = None,
    adapt_to: date | datetime | None = None,
    render_charts: bool = True,
    include_reagent_effectiveness: bool = False,
    obs_description_override: str | None = None,
    adapt_description_override: str | None = None,
    # Оптимальный режим
    optimal_from: datetime | None = None,    # manual override (начало окна)
    optimal_to: datetime | None = None,      # manual override (конец окна)
    optimal_window_days: int = 3,            # ширина окна для автодетекта
    optimal_mode: str = "auto",              # "auto" | "manual" | "off"
    # Глава «Анализ исходных данных» (по данным заказчика)
    include_customer_chapter: bool = False,
    customer_periods: list[dict] | None = None,
    # [{"period_from": "YYYY-MM-DD", "period_to": "YYYY-MM-DD", "description": "..."}]
    # Порог простоя: ΔP < threshold ИЛИ purge_flag → точка считается простоем.
    dp_threshold: float = 0.1,
    # ── Режимы быстрого превью (минимизировать работу) ──
    # fast_chapter_only — пропустить расчёты глав, не относящихся к выбранной.
    # Допустимые значения: 'well_info' | 'customer_data' | 'observation' |
    # 'adaptation' | 'comparison' | 'charts_compare' | None.
    fast_chapter_only: str | None = None,
    # fast_block_only — превью одного блока (only_block_id на уровне роутера).
    # Подавляет рендер графиков самой главы и расчёты сравнений: на странице
    # видна только сама плитка блока + базовая шапка главы. Самый быстрый режим.
    fast_block_only: bool = False,
    # chart_dir — эфемерный каталог per-request для PNG главы 2 (плитки заказчика,
    # сравнения участков, розы критериев). Если None — fallback на TEMP_DIR
    # (старое поведение, может приводить к накоплению файлов). Роутер
    # `_build_pdf_response` создаёт TemporaryDirectory и передаёт его сюда.
    chart_dir: Path | None = None,
    # period_report_id — изоляция отчётов главы «Отчёт за период»: в PDF попадают
    # только period-блоки этого сохранённого отчёта (params.period_report_id).
    # None → все period-блоки скважины (обратная совместимость).
    period_report_id: int | None = None,
    # cycle_id — цикл обслуживания (заход на скважину). Цикл открывается
    # Наблюдением и владеет своими блоками всех глав. Задан → в отчёт идут
    # только блоки этого цикла. None → все блоки скважины (как было раньше).
    cycle_id: int | None = None,
    # report_profile — "full" (по умолчанию, поведение не меняется) | "brief"
    # (сокращённый отчёт): гасит текстовые описания/методики в period-блоках
    # (sensor_customer_comparison / segment_analysis / pressure_spectrum),
    # оставляя таблицы. См. TZ_brief_report.md §1.1a.
    report_profile: str = "full",
    # brief_segments — тумблер «сегментный анализ в сокращённом отчёте» (только
    # при report_profile="brief"): True (умолчание) — раздел показывается как
    # график + компактная сводная статистика (вместо полной таблицы), False —
    # раздел «Сегментный анализ» не выводится вовсе (гейт в _attached_blocks.tex).
    brief_segments: bool = True,
    # report_lang — "ru" (по умолчанию) | "en": язык текстовых подписей, которые
    # генерирует Python (заголовки таблиц, вердикты и т.п.), прокидывается тем же
    # маршрутом, что report_profile. Неизвестное значение → "ru" (без исключения).
    report_lang: str = "ru",
) -> dict[str, Any]:
    """Собрать все данные для отчёта об адаптации.

    Если указаны все 4 даты периодов, используются они (с базовой валидацией:
    adapt_from > obs_to, adapt_to >= adapt_from, obs_to >= obs_from).
    Если даты не указаны — автодетект из well_status через validate_stages().

    render_charts: рендерить ли PNG-графики (медленно). На странице настройки
    лучше False для быстрого превью статистики.

    fast_chapter_only / fast_block_only — режимы быстрого превью одной главы
    или одного блока: пропускают тяжёлые расчёты глав, которые не отображаются
    в результирующем PDF. Уменьшают время с десятков секунд до единиц секунд.
    """
    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return {"ok": False, "error": f"Скважина с id={well_id} не найдена"}

    warnings: list[str] = []
    obs_note: str | None = None
    adapt_note: str | None = None

    # Два режима: явные даты (user override) или автодетект
    all_dates_provided = all(
        d is not None for d in (obs_from, obs_to, adapt_from, adapt_to)
    )

    if all_dates_provided:
        # Нормализуем всё к datetime
        obs_from = _to_dt(obs_from, end_of_day=False)
        obs_to = _to_dt(obs_to, end_of_day=True)
        adapt_from = _to_dt(adapt_from, end_of_day=False)
        adapt_to = _to_dt(adapt_to, end_of_day=True)

        # Базовая валидация
        if obs_to <= obs_from:
            return {"ok": False, "error": "Окончание наблюдения раньше начала."}
        if adapt_to <= adapt_from:
            return {"ok": False, "error": "Окончание адаптации раньше начала."}
        if adapt_from < obs_to:
            new_obs_to = adapt_from
            # Не блокируем: гарантируем минимум 1 час наблюдения
            if new_obs_to <= obs_from:
                new_obs_to = obs_from + timedelta(hours=1)
                warnings.append(
                    "Этапы начинаются почти одновременно — "
                    "наблюдение сведено к минимальному окну."
                )
            else:
                warnings.append(
                    f"Периоды перекрывались. Наблюдение укорочено до "
                    f"{new_obs_to.strftime('%d.%m.%Y %H:%M')} (приоритет адаптации)."
                )
            obs_to = new_obs_to
        # Подтянуть note из БД (ближайшая запись по каждому статусу)
        obs_row = db.execute(text("""
            SELECT note FROM well_status
            WHERE well_id = :wid AND status = :st
            ORDER BY dt_start DESC LIMIT 1
        """), {"wid": well_id, "st": STATUS_OBSERVATION}).fetchone()
        adapt_row = db.execute(text("""
            SELECT note FROM well_status
            WHERE well_id = :wid AND status = :st
            ORDER BY dt_start DESC LIMIT 1
        """), {"wid": well_id, "st": STATUS_ADAPTATION}).fetchone()
        obs_note = obs_row[0] if obs_row else None
        adapt_note = adapt_row[0] if adapt_row else None
    else:
        # Автодетект через validate_stages
        v = validate_stages(db, well_id)
        if not v.ok:
            return {
                "ok": False,
                "error": v.error,
                "well": {
                    "id": well.id, "number": str(well.number), "name": well.name,
                },
            }
        obs_from, obs_to = v.obs_from, v.obs_to
        adapt_from, adapt_to = v.adapt_from, v.adapt_to
        obs_note = v.obs_note
        adapt_note = v.adapt_note
        warnings = list(v.warnings)

    # Диаметр штуцера из well_construction
    row = db.execute(text("""
        SELECT choke_diam_mm, horizon FROM well_construction
        WHERE well_no = :wno
        ORDER BY data_as_of DESC NULLS LAST LIMIT 1
    """), {"wno": str(well.number)}).fetchone()
    choke_mm = float(row[0]) if row and row[0] else None
    horizon = str(row[1]) if row and row[1] else None

    if not choke_mm:
        return {
            "ok": False,
            "error": (
                "Не указан диаметр штуцера в конструкции скважины. "
                "Заполните well_construction или задайте штуцер вручную."
            ),
            "well": {"id": well.id, "number": str(well.number), "name": well.name},
        }

    # ── Гейты быстрого превью ──
    # Если выбран только один chapter — пропустим расчёты остальных глав.
    # Если fast_block_only — графики самих stages не рендерим (видна только
    # плитка блока, графики этапа в этом превью не показываются).
    # 'charts_compare' — глава §5 целиком состоит из stage-графиков наблюдения/
    # адаптации/оптимума: без этих гейтов её изолированная сборка (кэш глав)
    # выходила пустой (заголовок без графиков).
    _need_obs    = (fast_chapter_only in (None, "observation", "charts_compare"))
    _need_adapt  = (fast_chapter_only in (None, "adaptation", "charts_compare"))
    _need_period = (fast_chapter_only in (None, "period"))
    _need_works  = (fast_chapter_only in (None, "works"))
    _need_customer = (fast_chapter_only in (None, "customer_data"))
    _need_optimal = (fast_chapter_only in (None, "adaptation", "charts_compare"))
    _need_reagent = include_reagent_effectiveness and (fast_chapter_only in (None, "adaptation"))
    _need_tiles   = (fast_chapter_only in (None, "observation", "adaptation"))
    _need_map     = render_charts and (fast_chapter_only in (None, "well_info"))
    # Главы, которые НЕ показывают статистику этапов наблюдения/адаптации/сравнения
    # (проверено по шаблону: well_info ссылается лишь на observation.date_from —
    # дешёвую входную дату; customer_data/works/period — вообще не ссылаются).
    # Для них obs_stats/adapt_stats берём заглушкой (_empty_stage_stats) вместо
    # тяжёлого collect_stage_stats. НЕ трогаем observation/adaptation/charts_compare/
    # comparison (им статистика нужна; у comparison _need_obs/_need_adapt=False, но
    # данные требуются — поэтому гейт по белому списку глав, а не по _need_*).
    _skip_stage_stats = fast_chapter_only in ("well_info", "customer_data", "works", "period")
    # render_charts для самих stage_stats — выключаем при превью блока
    # (внутри §3.4/§4.7 рендерим графики на каждый блок отдельно).
    _stage_render = render_charts and not fast_block_only

    # ═══════════════════════════════════════════════════════════════
    # Быстрый путь для превью одиночного блока: НЕ вызываем
    # collect_stage_stats (он тяжёлый — компьют миллионных рядов).
    # Шаблон в режиме only_attached_blocks=True не обращается к
    # observation.*/adaptation.* — только к observation_blocks /
    # adaptation_blocks. Поэтому возвращаем пустые stubs и тонкий
    # набор данных, нужный только для рендера выбранного блока.
    # ═══════════════════════════════════════════════════════════════
    if fast_block_only:
        # Минимальный stub для шаблона — только метаданные периода.
        # Поля, к которым шаблон может попытаться обратиться при
        # отрисовке header'а § или сноски, заполняем None / пустыми.
        def _stage_stub(d_from, d_to):
            try:
                dur = (d_to - d_from).total_seconds() / 86400.0 if (d_from and d_to) else None
            except Exception:
                dur = None
            return {
                "date_from": str(d_from)[:16] if d_from else None,
                "date_to":   str(d_to)[:16]   if d_to   else None,
                "duration_days": round(dur, 1) if dur else None,
                "duration_label": None,
                "choke_label": f"{choke_mm:g} мм" if choke_mm else None,
                "description": None, "intro": None, "narrative": None,
                # числовые метрики — None, чтобы _add_formatted_fields поставил '—'
                "p_tube_median": None, "p_line_median": None, "dp_median": None,
                "flow_median": None, "flow_avg": None, "flow_cumulative": None,
                "purge_count": 0, "reagent_count": 0, "reagent_qty": 0,
                "reagent_stats": [],
                "hours_with_data": 0, "working_hours": 0, "downtime_hours": 0,
                "utilization_pct": None,
                "pressure_chart_path": None, "dp_chart_path": None,
                "flow_chart_path": None, "combined_chart_path": None,
                "chart_data": [], "events_for_chart": [],
            }
        obs_stub   = _stage_stub(obs_from, obs_to)
        adapt_stub = _stage_stub(adapt_from, adapt_to)

        # Только блоки — никаких customer_chapter, baselines, well_tech.
        observation_blocks: list[dict] = []
        adaptation_blocks:  list[dict] = []
        period_blocks:      list[dict] = []
        works_blocks:       list[dict] = []  # глава «Стабильность в период работ»
        try:
            from backend.services import customer_daily_service as csvc
            csvc.ensure_blocks_table(db)
            blocks = csvc.get_blocks_for_report(db, well.id)
        except Exception:
            log.exception("Blocks fetch failed for well %s (fast_block_only)", well.id)
            blocks = []
        for b in blocks:
            kind = b.get("kind")
            p = b.get("params") or {}
            if kind == "observation_analysis":
                observation_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": b.get("data_snapshot") or {},
                    # parts (тумблеры PDF, в т.ч. charts_grid для 2×2) — из params.parts,
                    # иначе data_snapshot.parts. Без этого 2×2 в PDF не включалось.
                    "parts":         p.get("parts") or (b.get("data_snapshot") or {}).get("parts") or {},
                })
            elif kind == "segment_analysis":
                # segment_analysis: observation или adaptation в зависимости от chapter
                if p.get("chapter") == "observation" or p.get("source") == "observation":
                    observation_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_analysis",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
                elif p.get("chapter") == "adaptation":
                    adaptation_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_analysis",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
                elif p.get("chapter") == "period":
                    period_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_analysis",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
                elif p.get("chapter") == "works":
                    works_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_analysis",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
            elif kind == "segment_comparison":
                # segment_comparison: observation или adaptation в зависимости от chapter
                if p.get("chapter") == "observation" or p.get("source") == "observation":
                    observation_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_comparison",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
                elif p.get("chapter") == "adaptation":
                    adaptation_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_comparison",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
                elif p.get("chapter") == "period":
                    period_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_comparison",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
                elif p.get("chapter") == "works":
                    works_blocks.append({
                        "block_id":      b.get("id"),
                        "well_id":       well.id,
                        "kind":          "segment_comparison",
                        "title":         b.get("title"),
                        "comment":       b.get("comment"),
                        "params":        p,
                        "data_snapshot": b.get("data_snapshot") or {},
                        "parts":         p.get("parts") or {},
                        "prefix_note":   p.get("prefix_note") or "",
                        "suffix_note":   p.get("suffix_note") or "",
                    })
            elif kind in ("adaptation_period_analysis", "adaptation_comparison",
                          "optimal_window", "reagent_irv_summary",
                          "adaptation_effectiveness"):
                # Роутинг по ГЛАВЕ (params.chapter), НЕ по whitelist kind'ов:
                # любой adaptation-family блок с chapter='period' → «Отчёт за период».
                # (Раньше whitelist ронял adaptation_comparison/optimal_window в адаптацию.)
                _eff_target = (period_blocks
                               if p.get("chapter") == "period"
                               else adaptation_blocks)
                _eff_target.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          kind,
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": b.get("data_snapshot") or {},
                })
            elif kind in ("period_full_analysis", "period_comparison"):
                period_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          kind,
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": b.get("data_snapshot") or {},
                })
            elif kind == "works_analysis":
                works_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          kind,
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": b.get("data_snapshot") or {},
                })
            elif kind in ("sensor_customer_comparison", "pressure_spectrum", "param_correlation"):
                # Роутинг по chapter/source
                block_data = {
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          kind,
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": b.get("data_snapshot") or {},
                }
                if p.get("chapter") == "observation" or p.get("source") == "observation":
                    observation_blocks.append(block_data)
                elif p.get("chapter") == "period":
                    period_blocks.append(block_data)
                elif p.get("chapter") == "works":
                    works_blocks.append(block_data)
                else:
                    adaptation_blocks.append(block_data)

        # Форматирование блоков для fast path (превью одного блока)
        observation_blocks_fmt = []
        for ob in observation_blocks:
            kind = ob.get("kind")
            if kind == "segment_analysis":
                observation_blocks_fmt.append(
                    _format_segment_analysis_for_observation(ob, render_charts=render_charts, report_lang=report_lang)
                )
            elif kind == "segment_comparison":
                observation_blocks_fmt.append(
                    _format_segment_comparison_for_observation(ob, render_charts=render_charts, report_lang=report_lang)
                )
            elif kind == "sensor_customer_comparison":
                observation_blocks_fmt.append(
                    _format_sensor_customer_comparison(ob, render_charts=render_charts, chart_dir=None, report_lang=report_lang)
                )
            elif kind == "pressure_spectrum":
                observation_blocks_fmt.append(_format_pressure_spectrum(
                    ob, report_profile=report_profile, report_lang=report_lang))
            elif kind == "param_correlation":
                observation_blocks_fmt.append(_format_param_correlation(ob))
            else:
                observation_blocks_fmt.append(
                    _format_observation_block(ob, render_charts=render_charts,
                                              report_lang=report_lang)
                )

        adaptation_blocks_fmt = []
        for ab in adaptation_blocks:
            kind = ab.get("kind")
            if kind == "segment_analysis":
                adaptation_blocks_fmt.append(
                    _format_segment_block(ab, render_charts=render_charts, chart_dir=None,
                                          report_lang=report_lang)
                )
            elif kind == "segment_comparison":
                adaptation_blocks_fmt.append(
                    _format_segment_comparison_for_observation(ab, render_charts=render_charts, report_lang=report_lang)
                )
            elif kind == "sensor_customer_comparison":
                adaptation_blocks_fmt.append(
                    _format_sensor_customer_comparison(ab, render_charts=render_charts, chart_dir=None, report_lang=report_lang)
                )
            elif kind == "pressure_spectrum":
                adaptation_blocks_fmt.append(_format_pressure_spectrum(
                ab, report_profile=report_profile, report_lang=report_lang))
            elif kind == "param_correlation":
                adaptation_blocks_fmt.append(_format_param_correlation(ab))
            else:
                adaptation_blocks_fmt.append(
                    _format_adaptation_block(ab, render_charts=render_charts, db=db,
                                             report_lang=report_lang)
                )

        period_blocks_fmt = [
            _format_period_block_with_meta(
                pb, render_charts=render_charts, db=db, chart_dir=None,
                report_profile=report_profile, brief_segments=brief_segments,
                report_lang=report_lang,
            )
            for pb in period_blocks
            if (period_report_id is None
                or (pb.get("params") or {}).get("period_report_id") == period_report_id)
        ]

        works_blocks_fmt = [
            _format_works_block(wb)
            for wb in works_blocks
        ]

        return {
            "ok": True,
            "warnings": warnings,
            "well": {
                "id": well.id, "number": str(well.number), "name": well.name,
                "horizon": horizon, "choke_mm": choke_mm,
                "choke_history": [],
                "construction": None, "perforation": None,
                "neighbors": None, "map_chart_path": None,
            },
            "observation": obs_stub,
            "adaptation":  adapt_stub,
            "optimal_regime": None, "optimal_candidates": [],
            "optimal_window_days": optimal_window_days,
            "comparison": {}, "comparison_optimal": None,
            "adapt_vs_baseline": None, "obs_vs_baseline": None,
            "conclusions": [], "reagent_effectiveness": None,
            "customer_chapter": None,
            "observation_blocks": observation_blocks_fmt,
            "adaptation_blocks": adaptation_blocks_fmt,
            "period_blocks": period_blocks_fmt,
            "works_blocks": works_blocks_fmt,
            "b2_tile": None, "b1_tile": None,
        }

    # ═══════════════════════════════════════════════════════════════
    # Раннее чтение блоков для извлечения snapshot observation_analysis.
    # ИНВАРИАНТ: данные Наблюдения в Сравнении должны совпадать с главой
    # Наблюдение. Поэтому ПРИОРИТЕТ — snapshot из сохранённого блока.
    # Fallback на collect_stage_stats только если блока нет.
    # ═══════════════════════════════════════════════════════════════
    _early_blocks: list[dict] = []
    try:
        from backend.services import customer_daily_service as csvc
        csvc.ensure_blocks_table(db)
        _early_blocks = csvc.get_blocks_for_report(db, well.id, cycle_id=cycle_id)
    except Exception:
        log.warning("Early blocks fetch failed for well %s, will use live calculation", well.id)

    # Даты этапа наблюдения для всей главы (stats, события, датчики §3.2, §3.1).
    # ПРАВИЛО: УВАЖАЕМ переданный период (выбор пользователя в мастере — таймлайн,
    # «до первого вброса», well_status, ручной). Авто-детект включаем ТОЛЬКО если
    # переданный период ВЫРОЖДЕННЫЙ/заглушка (напр. 01.01.2025, < ~1.5 сут) — тогда
    # берём event-based «от установки до первого вброса» (suggest_stages_from_events),
    # тот же источник, что радио «до первого вброса» в мастере (НЕ well_status, иначе
    # для скв. с расходящимся well_status период «уезжает» и события не совпадают).
    _io_from, _io_to = obs_from, obs_to
    try:
        _df_chk, _dt_chk = _to_dt(obs_from, False), _to_dt(obs_to, True)
        _span_ok = (_dt_chk - _df_chk).total_seconds() > 36 * 3600
    except Exception:
        _span_ok = False
    if not _span_ok:
        try:
            _sug = suggest_stages_from_events(db, well.id)
            if _sug.get("obs_from") and _sug.get("obs_to"):
                _io_from, _io_to = _sug["obs_from"], _sug["obs_to"]
        except Exception:
            pass

    # Сбор статистики этапа наблюдения по ФАКТИЧЕСКИМ датам.
    # Для obs_stats: сначала ищем snapshot observation_analysis, если нет —
    # fallback на collect_stage_stats.
    if _skip_stage_stats:
        # Глава не показывает статистику наблюдения — только даты (well_info §1).
        obs_stats = _empty_stage_stats(_io_from, _io_to, dp_threshold)
        log.debug("obs_stats for well %s: skipped (глава без статистики этапов)", well.number)
    else:
        _obs_snapshot = _find_matching_observation_block(_early_blocks, _io_from, _io_to)
        _obs_from_snap = (
            _stats_from_observation_snapshot(_obs_snapshot, _io_from, _io_to)
            if _obs_snapshot else None
        )
        if _obs_from_snap:
            obs_stats = _obs_from_snap
            log.debug("obs_stats for well %s: using snapshot", well.number)
        else:
            obs_stats = collect_stage_stats(
                db, well, choke_mm, _io_from, _io_to,
                render_charts=(_stage_render and _need_obs), chart_tag="obs",
                dp_threshold=dp_threshold,
            )
            log.debug("obs_stats for well %s: live calculation (no matching snapshot)", well.number)
    # Описание: приоритет у явного override, затем snapshot, затем well_status.note
    obs_stats["description"] = (
        obs_description_override
        if obs_description_override is not None
        else obs_stats.get("description") or obs_note
    )
    # Описание этапа — машинный текст визарда, заморожен по-русски.
    # Для EN пересобираем из метрик этапа (авторский текст не трогаем).
    if report_lang == "en" and obs_stats.get("description"):
        obs_stats["description"] = _obs_quality_text_en(
            obs_stats, str(obs_stats["description"]))

    try:
        obs_stats["intro"] = _build_observation_intro(
            db, well.id, _io_from, _io_to, lang=report_lang)
    except Exception:
        log.exception("observation intro build failed for well %s", well.id)
        obs_stats["intro"] = None

    # ─── Сначала детектим кандидатов, чтобы передать в график адаптации ───
    optimal_candidates: list[dict] = []
    optimal_regime: dict | None = None

    if optimal_mode != "off" and _need_optimal:
        dt_adapt_from = _to_dt(adapt_from, False)
        dt_adapt_to = _to_dt(adapt_to, True)
        window_hours = max(24, int(optimal_window_days * 24))
        try:
            optimal_candidates = detect_optimal_windows(
                db, well, choke_mm,
                dt_adapt_from, dt_adapt_to,
                window_hours=window_hours, top_n=3,
            )
        except Exception:
            log.exception("detect_optimal_windows failed for well %s", well.id)

    if _skip_stage_stats:
        # Глава не показывает статистику адаптации — заглушка вместо пайплайна.
        adapt_stats = _empty_stage_stats(adapt_from, adapt_to, dp_threshold)
        log.debug("adapt_stats for well %s: skipped (глава без статистики этапов)", well.number)
    else:
        adapt_stats = collect_stage_stats(
            db, well, choke_mm, adapt_from, adapt_to,
            render_charts=(_stage_render and _need_adapt), chart_tag="adapt",
            highlight_windows=optimal_candidates if optimal_candidates else None,
            dp_threshold=dp_threshold,
        )
    adapt_stats["description"] = (
        adapt_description_override
        if adapt_description_override is not None
        else adapt_note
    )

    # Вступление к §4.1: период адаптации + датчики SMOD.
    try:
        adapt_stats["intro"] = _build_adaptation_intro(
            db, well.id, str(well.number),
            _to_dt(adapt_from, False), _to_dt(adapt_to, True),
        )
    except Exception:
        log.exception("adaptation intro build failed for well %s", well.id)
        adapt_stats["intro"] = None

    if optimal_mode != "off" and _need_optimal:

        # Выбор окна для детальной статистики
        selected_from: datetime | None = None
        selected_to: datetime | None = None
        selected_source: str | None = None

        if optimal_mode == "manual" and optimal_from and optimal_to:
            selected_from = _to_dt(optimal_from, False)
            selected_to = _to_dt(optimal_to, True)
            selected_source = "manual"
        elif optimal_mode == "auto" and optimal_candidates:
            best = optimal_candidates[0]
            selected_from = best["start"]
            selected_to = best["end"]
            selected_source = "auto"

        if selected_from and selected_to:
            try:
                opt_stats = collect_stage_stats(
                    db, well, choke_mm,
                    selected_from, selected_to,
                    render_charts=(_stage_render and _need_optimal),
                    chart_tag="optimal",
                    dp_threshold=dp_threshold,
                )
                opt_stats["description"] = None
                opt_stats["source"] = selected_source
                opt_stats["narrative"] = generate_stage_narrative(
                    opt_stats, "оптимального режима",
                )
                # Если авто — добавим Score и перечень метрик выбранного окна
                if selected_source == "auto" and optimal_candidates:
                    opt_stats["score"] = optimal_candidates[0].get("score")
                    opt_stats["score_breakdown"] = {
                        "rank_q": optimal_candidates[0].get("rank_q"),
                        "rank_stability": optimal_candidates[0].get("rank_stability"),
                        "rank_utilization": optimal_candidates[0].get("rank_utilization"),
                        "rank_purge": optimal_candidates[0].get("rank_purge"),
                        "cv_q": optimal_candidates[0].get("cv_q"),
                        "purge_freq_per_day": optimal_candidates[0].get("purge_freq_per_day"),
                    }
                optimal_regime = opt_stats
            except Exception:
                log.exception(
                    "Optimal window stats failed for well %s (%s..%s)",
                    well.id, selected_from, selected_to,
                )

    # Сравнение: всегда наблюдение ↔ адаптация, + доп. ↔ оптимальный если есть
    comparison = build_comparison(obs_stats, adapt_stats)
    comparison_optimal = (
        build_comparison(obs_stats, optimal_regime) if optimal_regime else None
    )
    # Сравнение-часть выводов считаем против лучшего (оптимум, если есть);
    # длительности — всегда по реальным этапам.
    conclusions = generate_conclusions(
        obs_stats,
        adapt_stats,
        comparison_optimal or comparison,
        optimal=optimal_regime,
    )

    # Генерация текстового описания этапов
    # Этап наблюдения: без качественной интерпретации через реагент —
    # работы ещё не начались, рассуждения «рост Q → эффективность реагента»
    # неуместны.
    obs_stats["narrative"] = generate_stage_narrative(
        obs_stats, "наблюдения", with_reagent_interp=False,
    )
    adapt_stats["narrative"] = generate_stage_narrative(adapt_stats, "адаптации")

    # Эффективность реагентов (за этап адаптации) — пропускаем для превью
    # любой главы кроме адаптации (тяжёлый расчёт по сегментам ИРВ).
    reagent_effectiveness = None
    if _need_reagent:
        try:
            reagent_effectiveness = analyze_reagent_for_stage(
                well_id, adapt_from, adapt_to,
            )
        except Exception:
            log.exception("Reagent effectiveness analysis failed for well %s", well.id)
            reagent_effectiveness = {"error": "Анализ эффективности реагента не выполнен"}

    # ─── Глава «Анализ исходных данных» (по данным заказчика) ───
    # Источники периодов:
    #   1. customer_periods — старый аргумент (передаётся вручную из вызова).
    #   2. customer_report_block — все виды блоков, добавленные пользователем
    #      со страниц /customer-daily и /adaptation-wizard.
    #
    # Распределение блоков по главам PDF:
    #   • period_analysis, comparison       → §2 «Анализ исходных данных»
    #   • observation_analysis              → §3 «Этап наблюдения»
    #   • adaptation_period_analysis,
    #     adaptation_comparison,
    #     optimal_window,
    #     reagent_irv_summary               → §4 «Этап адаптации»
    customer_chapter = None
    observation_blocks: list[dict] = []
    adaptation_blocks: list[dict] = []
    period_blocks: list[dict] = []  # глава «Отчёт за период» (chapter='period')
    works_blocks:  list[dict] = []  # глава «Стабильность в период работ» (chapter='works')
    comparisons_input: list[dict] = []
    rose_blocks_input: list[dict] = []
    stability_blocks_input: list[dict] = []
    segment_blocks_input: list[dict] = []  # PLAN B — kind='segment_analysis'
    chapter_intros_input: list[dict] = []
    periods_input = list(customer_periods or [])

    # ── Фетч всех блоков (для §3/§4 — независимо от чекбокса §2) ──
    # Используем _early_blocks, уже загруженные выше (для snapshot obs_stats).
    blocks: list[dict] = _early_blocks

    # Изоляция главы «Адаптация» — ТОЛЬКО по метке цикла (params.cycle_id),
    # она применяется в get_blocks_for_report. Никаких фильтров по датам.

    for b in blocks:
        p = b.get("params") or {}
        snap = b.get("data_snapshot") or {}
        kind = b.get("kind")

        if kind == "chapter_intro":
            # Раздел 1 главы 2 — общий пользовательский текст.
            # params.text — содержимое.
            from backend.services.daily_report_service import _tex_escape
            intro_text = str(p.get("text") or "").strip()
            # Сохранённое вступление заморожено по-русски. Если это АВТОтекст
            # (совпадает с генератором), для EN подставляем его английский
            # вариант. Текст, написанный оператором вручную, не трогаем.
            if intro_text and report_lang == "en":
                try:
                    from backend.services.customer_daily_service import chapter_intro_text
                    if intro_text == chapter_intro_text(well.number, lang="ru"):
                        intro_text = chapter_intro_text(well.number, lang="en")
                except Exception:
                    log.exception("chapter_intro_text(en) failed")
            if intro_text:
                chapter_intros_input.append({
                    "text":     intro_text,
                    "text_tex": _tex_escape(intro_text),
                    "sort_order": int(b.get("sort_order") or 0),
                })
            continue
        if kind == "period_analysis" or kind == "baseline":
            # baseline идёт через тот же цикл что period_analysis — получает
            # графики, таблицы, описание + дополнительно is_baseline flag и
            # justification (обоснование выбора B1, ТЗ §3 раздел 4).
            periods_input.append({
                "period_from": p.get("date_from"),
                "period_to":   p.get("date_to"),
                "description": b.get("comment") or b.get("title"),
                "block_id":    b.get("id"),
                "block_title": b.get("title"),
                "parts":       p.get("parts") or {},
                "prefix_note": p.get("prefix_note") or "",
                "suffix_note": p.get("suffix_note") or "",
                "data_snapshot": snap,
                "is_baseline":  (kind == "baseline"),
                "justification": p.get("justification") or "",
                "sort_order":  int(b.get("sort_order") or 0),
            })
        elif kind == "comparison":
            comparisons_input.append({
                "block_id":      b.get("id"),
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
                "parts":         p.get("parts") or {},
                "sort_order":    int(b.get("sort_order") or 0),
            })
        elif kind == "criteria_rose":
            rose_blocks_input.append({
                "block_id":      b.get("id"),
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
                "parts":         p.get("parts") or {},
                "sort_order":    int(b.get("sort_order") or 0),
            })
        elif kind == "stability_rose":
            stability_blocks_input.append({
                "block_id":      b.get("id"),
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
                "parts":         p.get("parts") or {},
                "sort_order":    int(b.get("sort_order") or 0),
            })
        elif kind == "segment_analysis":
            # Блоки из wizard'а Наблюдения (chapter=observation) → глава 3 (Наблюдение)
            # Блоки из wizard'а Адаптации (chapter=adaptation) → глава 4 (Адаптация)
            # Остальные segment_analysis → глава 2 (Заказчик)
            if p.get("chapter") == "observation" or p.get("source") == "observation":
                observation_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_analysis",  # для выбора форматтера
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") == "adaptation":
                # Сегментный анализ для главы Адаптация
                adaptation_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_analysis",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") == "period":
                # Сегментный анализ для главы «Отчёт за период»
                period_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_analysis",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") == "works":
                # Сегментный анализ для главы «Стабильность в период работ»
                works_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_analysis",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") in (None, "", "customer"):
                # §2 «Заказчик»: ТОЛЬКО свои сегментные блоки (chapter='customer'
                # либо legacy без тега). Блоки ДРУГИХ глав в §2 НЕ попадают:
                # observation/adaptation отсечены выше, 'period' (мастер «Периоды»)
                # и любые иные главы — отсекаются здесь. Изоляция блоков по главам
                # (КРИТИЧЕСКИЙ ИНВАРИАНТ, CLAUDE.md).
                segment_blocks_input.append({
                    "block_id":      b.get("id"),
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                    "sort_order":    int(b.get("sort_order") or 0),
                })
        elif kind == "segment_comparison":
            # segment_comparison из wizard'а Наблюдения → observation_blocks
            # segment_comparison из wizard'а Адаптации → adaptation_blocks
            if p.get("chapter") == "observation" or p.get("source") == "observation":
                observation_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_comparison",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") == "adaptation":
                adaptation_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_comparison",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") == "period":
                period_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_comparison",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
            elif p.get("chapter") == "works":
                works_blocks.append({
                    "block_id":      b.get("id"),
                    "well_id":       well.id,
                    "kind":          "segment_comparison",
                    "title":         b.get("title"),
                    "comment":       b.get("comment"),
                    "params":        p,
                    "data_snapshot": snap,
                    "parts":         p.get("parts") or {},
                    "prefix_note":   p.get("prefix_note") or "",
                    "suffix_note":   p.get("suffix_note") or "",
                })
        elif kind == "observation_analysis":
            # Обогащаем события в snapshot данными из БД
            if snap and snap.get("adaptation"):
                evts = snap["adaptation"].get("events_for_chart")
                if evts:
                    _enrich_events_from_db(db, evts, str(well.number))
            observation_blocks.append({
                "block_id":      b.get("id"),
                "well_id":       well.id,
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
            })
        elif kind in ("observation_baseline", "observation_period", "observation_segment"):
            # RFC-блоки наблюдения (Шаг 3 мастера) → глава 3.
            # Рендерятся форматтером _format_observation_rfc_block (паритет с
            # chapter_render.js::_buildObservationBlockHtml). Графики — те же
            # Plotly (prev-{id}-obs-metrics/ts/cmp/seg), снимаются в роутере.
            observation_blocks.append({
                "block_id":      b.get("id"),
                "well_id":       well.id,
                "kind":          kind,
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
                "parts":         p.get("parts") or {},
                "prefix_note":   p.get("prefix_note") or "",
                "suffix_note":   p.get("suffix_note") or "",
            })
        elif kind in (
            "adaptation_period_analysis",
            "adaptation_comparison",
            "optimal_window",
            "reagent_irv_summary",
            "adaptation_effectiveness",
        ):
            # Обогащаем события в snapshot данными из БД (p_tube, p_line, reagent, qty, description)
            if snap and snap.get("adaptation"):
                evts = snap["adaptation"].get("events_for_chart")
                if evts:
                    _enrich_events_from_db(db, evts, str(well.number))
            # «Оценка эффективности» и «ИРВ реагентов» с chapter='period' —
            # переиспользуем kind в главе «Отчёт за период» → в period_blocks.
            # (Тот же список, что в fast_block_only-диспетчере выше — не расходиться.)
            # Роутинг по ГЛАВЕ (params.chapter), НЕ по whitelist kind'ов:
            # любой adaptation-family блок с chapter='period' → «Отчёт за период».
            # (Раньше whitelist ронял adaptation_comparison/optimal_window в адаптацию.)
            _eff_target = (period_blocks
                           if p.get("chapter") == "period"
                           else adaptation_blocks)
            _eff_target.append({
                "block_id":      b.get("id"),
                "well_id":       well.id,
                "kind":          kind,
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
            })
        elif kind in ("period_full_analysis", "period_comparison"):
            # Глава «Отчёт за период» (Шаг 8 мастера). Снапшот period_full_analysis
            # идентичен adaptation_period_analysis — обогащаем события так же.
            if snap and snap.get("adaptation"):
                evts = snap["adaptation"].get("events_for_chart")
                if evts:
                    _enrich_events_from_db(db, evts, str(well.number))
            period_blocks.append({
                "block_id":      b.get("id"),
                "well_id":       well.id,
                "kind":          kind,
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
            })
        elif kind == "works_analysis":
            # Глава «Стабильность в период работ» — изолированный блок.
            # Нет событий для обогащения (нет chart_data в снимке).
            works_blocks.append({
                "block_id":      b.get("id"),
                "well_id":       well.id,
                "kind":          kind,
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
            })
        elif kind in ("sensor_customer_comparison", "pressure_spectrum", "param_correlation"):
            # Переиспользуемые блоки (сопоставление LoRa/УзКорГаз, спектр давления,
            # зависимость параметров) → глава по params.chapter/source
            block_data = {
                "block_id":      b.get("id"),
                "well_id":       well.id,
                "kind":          kind,
                "title":         b.get("title"),
                "comment":       b.get("comment"),
                "params":        p,
                "data_snapshot": snap,
            }
            if p.get("chapter") == "observation" or p.get("source") == "observation":
                observation_blocks.append(block_data)
            elif p.get("chapter") == "period":
                period_blocks.append(block_data)
            elif p.get("chapter") == "works":
                works_blocks.append(block_data)
            else:
                adaptation_blocks.append(block_data)

    # ── Автогенерация chapter_intro, если пользователь не создал свой ──
    if not chapter_intros_input:
        try:
            from backend.services.customer_daily_service import chapter_intro_text
            from backend.services.daily_report_service import _tex_escape
            auto_intro = chapter_intro_text(well.number, lang=report_lang)
            chapter_intros_input.append({
                "text":       auto_intro,
                "text_tex":   _tex_escape(auto_intro),
                "sort_order": 0,
            })
        except Exception:
            log.debug("Auto chapter_intro generation failed for well %s", well.id)

    # Глава §2 собирается, если:
    #   а) пользователь явно включил `include_customer_chapter`, ИЛИ
    #   б) в БД есть хотя бы один блок period_analysis/comparison/baseline
    #      (флаг от фронта может быть False, если форма Шага 2 пустая —
    #      но блоки в БД сами по себе должны попадать в PDF).
    _has_customer_blocks = bool(periods_input or comparisons_input or rose_blocks_input or stability_blocks_input or chapter_intros_input or segment_blocks_input)
    try:
        from backend.services import customer_baseline_service as bsvc
        _has_baselines = bool(bsvc.list_baselines(db, well.id))
    except Exception:
        _has_baselines = False

    # Пропускаем сборку §2 целиком при превью других глав (тяжело —
    # для каждого периода идёт compute_period_analysis + 4 PNG).
    if _need_customer and (include_customer_chapter or _has_customer_blocks or _has_baselines):
        try:
            from backend.services import customer_baseline_service as bsvc

            baselines = bsvc.list_baselines(db, well.id)

            # Дедупликация периодов по (period_from, period_to). При совпадении
            # окна склеиваем описания/комментарии через "; ".
            def _norm_d(v):
                if v is None:
                    return None
                if isinstance(v, str):
                    return v[:10]
                if hasattr(v, "isoformat"):
                    return v.isoformat()[:10]
                return str(v)[:10]

            # Дедупликация одинаковых период-блоков. ВАЖНО: ключ должен
            # включать is_baseline — иначе baseline B1 с теми же датами
            # что period_analysis (типичный кейс: «утвердили текущий период
            # как B1») потеряется и не попадёт в последний подраздел главы.
            seen_ranges: dict[tuple, dict] = {}
            for _p in periods_input:
                key = (_norm_d(_p.get("period_from")),
                       _norm_d(_p.get("period_to")),
                       bool(_p.get("is_baseline")))
                if key in seen_ranges:
                    base = seen_ranges[key]
                    extra_descr = _p.get("description")
                    if extra_descr and extra_descr != base.get("description"):
                        base_descr = base.get("description") or ""
                        base["description"] = (
                            (base_descr + "; " + extra_descr).strip("; ")
                        )
                else:
                    seen_ranges[key] = dict(_p)
            periods_input = list(seen_ranges.values())

            periods_data = []
            for p_idx, p in enumerate(periods_input):
                pf = p.get("period_from"); pt = p.get("period_to")
                if isinstance(pf, str):
                    pf = date.fromisoformat(pf)
                if isinstance(pt, str):
                    pt = date.fromisoformat(pt)
                if not pf or not pt:
                    continue
                analysis = bsvc.compute_period_analysis(
                    db, str(well.number), pf, pt,
                    p.get("description") or p.get("block_title"),
                )
                analysis["baselines_comparison"] = bsvc.compare_to_baselines(
                    analysis, baselines,
                )
                # Прокидываем title/comment/block_id чтобы LaTeX мог
                # подписать раздел «по выбору пользователя».
                analysis["block_id"] = p.get("block_id")
                analysis["block_title"] = p.get("block_title")

                # Атомарные тогглы блока (per-block parts). Если ключа нет
                # в params — считаем включённым (бэкап-совместимо со старыми
                # блоками). См. фронт: customer_daily.html PART_LABELS.
                _saved_parts = dict(p.get("parts") or {})
                _DEFAULT_PERIOD_PARTS = (
                    "prefix_note", "intro", "description",
                    "key_metrics",  # плитки «Ключевые показатели за период»
                    "pressures_chart", "dp_chart", "flow_dt_chart",
                    "monthly_chart", "describe_table",
                    "monthly_table", "monthly_descriptions",
                    "overlap_text", "strict_compare",
                    "suffix_note",
                )
                analysis["parts"] = {
                    k: (bool(_saved_parts.get(k)) if k in _saved_parts else True)
                    for k in _DEFAULT_PERIOD_PARTS
                }
                # ── prefix/suffix_note: пользовательский текст до/после блока ──
                from backend.services.daily_report_service import _tex_escape
                _pre = str(p.get("prefix_note") or "").strip()
                _suf = str(p.get("suffix_note") or "").strip()
                analysis["prefix_note"] = _pre
                analysis["suffix_note"] = _suf
                analysis["prefix_note_tex"] = _tex_escape(_pre) if _pre else ""
                analysis["suffix_note_tex"] = _tex_escape(_suf) if _suf else ""
                # ── baseline-специфика (ТЗ §3 раздел 4): обоснование выбора ──
                analysis["is_baseline"] = bool(p.get("is_baseline"))
                analysis["sort_order"] = int(p.get("sort_order") or 0)
                _just = str(p.get("justification") or "").strip()
                analysis["justification"] = _just
                analysis["justification_tex"] = _tex_escape(_just) if _just else ""

                # ── Расширяем данными со страницы /customer-daily ──
                # describe_well_period, monthly_stats, monthly_description
                # + 4 PNG диаграммы (давления, ΔP, дебит+простой, помесячно).
                # snapshot блока (если есть) — единственный источник правды
                # для overlay/strict/overlap (см. ТЗ §3.1).
                _enrich_period_with_customer_data(
                    db, well, pf, pt, analysis, render_charts, p_idx,
                    block_snapshot=p.get("data_snapshot") or None,
                    chart_dir=chart_dir, report_lang=report_lang,
                )

                periods_data.append(analysis)

            # Если по этой скв. вообще ничего нет — глава пустая (None).
            if not (baselines or periods_data or comparisons_input or segment_blocks_input):
                customer_chapter = None
            else:
                # Подготавливаем comparisons под формат для LaTeX: каждый
                # сегмент дополняется готовыми форматированными строками,
                # чтобы шаблон не считал арифметику.
                comparisons_fmt = []
                for c in comparisons_input:
                    comparisons_fmt.append(
                        _format_comparison_block(c, chart_dir=chart_dir),
                    )
                rose_blocks_fmt = []
                for rb in rose_blocks_input:
                    rose_blocks_fmt.append(
                        _format_rose_block(
                            rb, render_charts=render_charts,
                            chart_dir=chart_dir,
                        ),
                    )
                # Роза НЕСТАБИЛЬНОСТИ (графики через Plotly, как в гл. Адаптация).
                stability_blocks_fmt = [
                    _format_stability_block(sb, report_lang)
                    for sb in stability_blocks_input
                ]
                # PLAN B — Сегментный анализ: отдельный подраздел.
                segment_blocks_fmt = [
                    _format_segment_block(
                        sb, render_charts=render_charts,
                        chart_dir=chart_dir, report_lang=report_lang,
                    )
                    for sb in segment_blocks_input
                ]
                periods_only = [a for a in periods_data if not a.get("is_baseline")]
                baselines_only = [a for a in periods_data if a.get("is_baseline")]

                # ── Единый упорядоченный список блоков §2 (PARITY с HTML) ──
                # HTML-превью (renderChapterPreview, customer_daily.html) сортирует
                # блоки СТРОГО по sort_order, без группировки по типу, и нумерует
                # подряд 2.1, 2.2, … LaTeX обходит ИМЕННО этот список одним циклом
                # с диспетчеризацией по _kind — порядок и нумерация идентичны HTML.
                # Каждому форматированному блоку проставляем _kind/_sort, тип
                # baseline идёт по своему sort_order (НЕ принудительно последним —
                # как и в HTML; оператор сам ставит его в конец перетаскиванием).
                _ordered = []
                for a in periods_data:
                    a["_kind"] = "baseline" if a.get("is_baseline") else "period_analysis"
                    a["_sort"] = int(a.get("sort_order") or 0)
                    _ordered.append(a)
                for _fmt, _src in zip(comparisons_fmt, comparisons_input):
                    _fmt["_kind"] = "comparison"
                    _fmt["_sort"] = int(_src.get("sort_order") or 0)
                    _ordered.append(_fmt)
                for _fmt, _src in zip(segment_blocks_fmt, segment_blocks_input):
                    _fmt["_kind"] = "segment_analysis"
                    _fmt["_sort"] = int(_src.get("sort_order") or 0)
                    _ordered.append(_fmt)
                for _fmt, _src in zip(rose_blocks_fmt, rose_blocks_input):
                    _fmt["_kind"] = "criteria_rose"
                    _fmt["_sort"] = int(_src.get("sort_order") or 0)
                    _ordered.append(_fmt)
                for _fmt, _src in zip(stability_blocks_fmt, stability_blocks_input):
                    _fmt["_kind"] = "stability_rose"
                    _fmt["_sort"] = int(_src.get("sort_order") or 0)
                    _ordered.append(_fmt)
                _ordered.sort(key=lambda x: x.get("_sort") or 0)
                for _i, _it in enumerate(_ordered, start=1):
                    _it["_sub_idx"] = _i

                customer_chapter = {
                    "baselines": baselines,
                    "periods": periods_only,
                    "comparisons": comparisons_fmt,
                    "segment_blocks": segment_blocks_fmt,
                    "rose_blocks": rose_blocks_fmt,
                    "stability_blocks": stability_blocks_fmt,
                    "baseline_blocks": baselines_only,
                    "chapter_intros": chapter_intros_input,
                    "ordered": _ordered,
                }
        except Exception:
            log.exception("Customer chapter build failed for well %s", well.id)

    # Сравнение этапа адаптации с baseline-ами (customer + observation).
    # Берём 1 закреплённый baseline каждого источника (если несколько —
    # самый свежий).
    base_customer = None
    base_observation = None
    try:
        from backend.services import customer_baseline_service as _bsvc
        all_bls = _bsvc.list_baselines(db, well.id)
        # сортируем: pinned первыми, потом по created_at desc
        all_bls_sorted = sorted(
            all_bls,
            key=lambda b: (
                0 if b.get("is_pinned") else 1,
                -(b.get("id") or 0),
            ),
        )
        for b in all_bls_sorted:
            if b.get("source") == "customer" and base_customer is None:
                base_customer = b
            elif b.get("source") == "observation" and base_observation is None:
                base_observation = b
    except Exception:
        log.exception("baseline lookup failed for well %s", well.id)

    adapt_vs_baseline = {
        "customer":    _bsvc.compare_stage_to_baseline(adapt_stats, base_customer),
        "observation": _bsvc.compare_stage_to_baseline(adapt_stats, base_observation),
        "baselines": {
            "customer":    base_customer,
            "observation": base_observation,
        },
    } if (base_customer or base_observation) else None

    # Сравнение этапа НАБЛЮДЕНИЯ с customer-baseline (на этапе наблюдения
    # сравниваем только с данными заказчика — это «до начала работ»).
    # Если customer-baseline не выбран — раздел §3.X в PDF не появится.
    obs_vs_baseline = None
    if base_customer:
        try:
            obs_vs_baseline = {
                "customer": _bsvc.compare_stage_to_baseline(
                    obs_stats, base_customer,
                ),
                "baseline": base_customer,
            }
        except Exception:
            log.exception("obs vs baseline compare failed")
            obs_vs_baseline = None

    # История изменений штуцера для §1 + диапазон-метка для каждого этапа
    choke_history: list[dict[str, Any]] = []
    try:
        rows = db.execute(text("""
            SELECT choke_diam_mm, data_as_of, id
            FROM well_construction
            WHERE TRIM(well_no) = :wno AND choke_diam_mm IS NOT NULL
            ORDER BY data_as_of NULLS LAST, id
        """), {"wno": str(well.number).strip()}).fetchall()
        for r in rows:
            choke_history.append({
                "choke_mm": float(r[0]),
                "data_as_of": r[1].isoformat() if r[1] else None,
            })
    except Exception:
        log.warning("choke history lookup failed for well %s", well.id)

    def _choke_for_period(d_from: datetime | date | None,
                         d_to: datetime | date | None) -> str:
        """Текстовая подпись 'Штуцер N мм' для периода: смена в течение
        — диапазон, иначе одно значение."""
        if not choke_history:
            return (f"{choke_mm} mm" if report_lang == "en" else f"{choke_mm} мм") if choke_mm else "—"
        if d_from is None or d_to is None:
            return (f"{choke_mm} mm" if report_lang == "en" else f"{choke_mm} мм") if choke_mm else "—"
        df = d_from.date() if isinstance(d_from, datetime) else d_from
        dt = d_to.date() if isinstance(d_to, datetime) else d_to
        # Какие записи актуальны на любой момент периода — берём ту,
        # data_as_of которой ≤ текущей; меняем при пересечении
        active: list[tuple[date, float]] = []
        for h in choke_history:
            if h.get("data_as_of"):
                hd = date.fromisoformat(h["data_as_of"])
                if hd <= dt:
                    active.append((hd, h["choke_mm"]))
        if not active:
            return (f"{choke_mm} mm" if report_lang == "en" else f"{choke_mm} мм") if choke_mm else "—"
        # Уникальные значения внутри периода
        relevant = [v for d, v in active if d <= dt]
        # Берём те что покрывают период (не меньше начала)
        in_period = [(d, v) for d, v in active if df <= d <= dt]
        if not in_period:
            # Изменений в течение периода нет — берём последнее до df
            return f"{relevant[-1]:g} mm" if report_lang == "en" else f"{relevant[-1]:g} мм"
        unique_vals = sorted({v for _, v in active})
        if len(unique_vals) == 1:
            return f"{unique_vals[0]:g} mm" if report_lang == "en" else f"{unique_vals[0]:g} мм"
        # Был хотя бы 1 переход в периоде
        return f"{relevant[0]:g} → {relevant[-1]:g} мм (смена)"

    def _choke_num_for_period(d_from: datetime | date | None,
                              d_to: datetime | date | None) -> float | None:
        """Числовой диаметр штуцера на КОНЕЦ периода — для правил/порогов
        (подпись, в т.ч. «12 → 14 мм (смена)», даёт _choke_for_period)."""
        if not choke_history or d_from is None or d_to is None:
            return choke_mm
        dt = d_to.date() if isinstance(d_to, datetime) else d_to
        active = [h["choke_mm"] for h in choke_history
                  if h.get("data_as_of") and date.fromisoformat(h["data_as_of"]) <= dt]
        return active[-1] if active else choke_mm

    obs_choke   = _choke_for_period(obs_stats.get("date_from"), obs_stats.get("date_to"))
    adapt_choke = _choke_for_period(adapt_stats.get("date_from"), adapt_stats.get("date_to"))
    obs_stats["choke_label"]   = obs_choke
    adapt_stats["choke_label"] = adapt_choke
    # Числовой штуцер в снапшот — нужен правилу borderline (порог eff_choke_max).
    # Снапшот-frozen: в старых блоках поля нет → абзац о штуцере не выводится.
    adapt_stats["choke_mm"] = _choke_num_for_period(adapt_stats.get("date_from"),
                                                    adapt_stats.get("date_to"))

    # Технические данные §1: конструкция, перфорация, карта (только при render_charts
    # и только когда §1 нужна — карта тяжёлая, для превью других глав пропускаем).
    well_tech = _collect_well_tech_data(db, well, render_map=_need_map)

    # ── Форматирование observation_blocks для LaTeX ──
    # Блоки segment_analysis / segment_comparison требуют генерации PNG.
    observation_blocks_fmt = []
    for ob in observation_blocks:
        kind = ob.get("kind")
        if kind == "segment_analysis":
            observation_blocks_fmt.append(
                _format_segment_analysis_for_observation(ob, render_charts=render_charts, report_lang=report_lang)
            )
        elif kind == "segment_comparison":
            observation_blocks_fmt.append(
                _format_segment_comparison_for_observation(ob, render_charts=render_charts, report_lang=report_lang)
            )
        elif kind == "sensor_customer_comparison":
            # Сопоставление LoRa / УзКорГаз для главы Наблюдение
            observation_blocks_fmt.append(
                _format_sensor_customer_comparison(ob, render_charts=render_charts, chart_dir=chart_dir, report_lang=report_lang)
            )
        elif kind == "pressure_spectrum":
            observation_blocks_fmt.append(_format_pressure_spectrum(
                    ob, report_profile=report_profile, report_lang=report_lang))
        elif kind == "param_correlation":
            observation_blocks_fmt.append(_format_param_correlation(ob))
        elif kind in ("observation_baseline", "observation_period", "observation_segment"):
            observation_blocks_fmt.append(
                _format_observation_rfc_block(ob, render_charts=render_charts,
                                              report_lang=report_lang)
            )
        else:
            # observation_analysis и другие
            observation_blocks_fmt.append(
                _format_observation_block(ob, render_charts=render_charts,
                                              report_lang=report_lang)
            )

    # ── Форматирование adaptation_blocks для LaTeX ──
    # Блоки segment_analysis / segment_comparison требуют генерации PNG.
    # Остальные kind (adaptation_period_analysis, optimal_window, etc.)
    # форматируются через _format_adaptation_block.
    adaptation_blocks_fmt = []
    for ab in adaptation_blocks:
        kind = ab.get("kind")
        if kind == "segment_analysis":
            # Сегментный анализ главы Адаптация — рендер PNG + форматирование
            adaptation_blocks_fmt.append(
                _format_segment_block(
                    ab, render_charts=render_charts, chart_dir=chart_dir,
                    report_lang=report_lang,
                )
            )
        elif kind == "segment_comparison":
            # Сравнение участков главы Адаптация — рендер PNG + форматирование
            adaptation_blocks_fmt.append(
                _format_segment_comparison_for_observation(ab, render_charts=render_charts, report_lang=report_lang)
            )
        elif kind == "sensor_customer_comparison":
            # Сопоставление LoRa / УзКорГаз
            adaptation_blocks_fmt.append(
                _format_sensor_customer_comparison(ab, render_charts=render_charts, chart_dir=chart_dir,
                                                   report_lang=report_lang)
            )
        elif kind == "pressure_spectrum":
            adaptation_blocks_fmt.append(_format_pressure_spectrum(
                ab, report_profile=report_profile, report_lang=report_lang))
        elif kind == "param_correlation":
            adaptation_blocks_fmt.append(_format_param_correlation(ab))
        else:
            # adaptation_period_analysis, adaptation_comparison, optimal_window, etc.
            adaptation_blocks_fmt.append(
                _format_adaptation_block(ab, render_charts=render_charts, db=db,
                                         report_lang=report_lang)
            )

    # ── Форматирование period_blocks (глава «Отчёт за период») ──
    # Гейтим _need_period: при превью других глав период не форматируем (не идёт
    # в их PDF). period_full_analysis/period_comparison + общие аналитич. блоки.
    period_blocks_fmt = [
        _format_period_block_with_meta(
            pb, render_charts=render_charts, db=db, chart_dir=chart_dir,
            report_profile=report_profile, brief_segments=brief_segments,
            report_lang=report_lang,
        )
        for pb in period_blocks
        if (period_report_id is None
            or (pb.get("params") or {}).get("period_report_id") == period_report_id)
    ] if _need_period else []

    # ── Форматирование works_blocks (глава «Стабильность в период работ») ──
    # Нет Plotly-графиков и chart_dir — только таблицы/текст из снимка.
    works_blocks_fmt = [
        _format_works_block(wb)
        for wb in works_blocks
    ] if _need_works else []

    return {
        "ok": True,
        "warnings": warnings,
        "well": {
            "id": well.id,
            "number": str(well.number),
            "name": well.name,
            "horizon": horizon,
            "choke_mm": choke_mm,
            "choke_history": choke_history,
            "lat": float(well.lat) if well.lat else None,
            "lon": float(well.lon) if well.lon else None,
            # §1 «Технические данные»
            "construction": well_tech["construction"],
            "perforation": well_tech["perforation"],
            "neighbors": well_tech["neighbors"],
            "map_chart_path": well_tech["map_chart_path"],
        },
        "observation": obs_stats,
        "adaptation": adapt_stats,
        "optimal_regime": optimal_regime,
        "optimal_candidates": optimal_candidates,
        "optimal_window_days": optimal_window_days,
        "comparison": comparison,
        "comparison_optimal": comparison_optimal,
        "adapt_vs_baseline": adapt_vs_baseline,
        "obs_vs_baseline": obs_vs_baseline,
        "conclusions": conclusions,
        "reagent_effectiveness": reagent_effectiveness,
        "customer_chapter": customer_chapter,
        "observation_blocks": observation_blocks_fmt,
        "adaptation_blocks": adaptation_blocks_fmt,
        "period_blocks": period_blocks_fmt,
        "works_blocks": works_blocks_fmt,
        # ── Плитки утверждённых baseline для §2 / §3 PDF ──
        # B2 нужна на §3 (наблюдение); B1 — на §2 (заказчик).
        # render_charts на B2 = тяжёлый рендер 3 PNG → выключаем при превью
        # других глав или при превью одиночного блока.
        "b2_tile": _format_baseline_tile(
            db, well.id, "observation",
            render_charts=(render_charts and _need_tiles and not fast_block_only),
        ) if _need_tiles else None,
        "b1_tile": _format_baseline_tile(
            db, well.id, "customer",    render_charts=False,
        ) if _need_customer else None,
    }


def analyze_reagent_for_stage(
    well_id: int, date_from: date, date_to: date,
) -> dict[str, Any]:
    """Обёртка над analyze_reagent_effectiveness — возвращает компактный dict.

    Выделяет ключевые метрики: количество вбросов, ИРВ, лучший реагент, scores.
    """
    from backend.services.reagent_effectiveness_service import (
        analyze_reagent_effectiveness, DEFAULT_CONFIG,
    )

    period_start = datetime.combine(date_from, time(0, 0))
    period_end = datetime.combine(date_to, time(23, 59, 59))

    result = analyze_reagent_effectiveness(
        well_id=well_id,
        period_start=period_start,
        period_end=period_end,
        cfg=DEFAULT_CONFIG,
        include_pressure_data=False,
    )

    # Компактный summary для UI
    irv_results = result.get("irv_results", []) or []
    scores = result.get("scores", []) or []
    best = result.get("best_reagent")

    valid_irv = [r for r in irv_results if not r["metrics"].get("invalid_reason")]

    return {
        "injections_total": result.get("injections_total", 0),
        "merged_injections": result.get("merged_injections", 0),
        "irv_count": len(irv_results),
        "valid_irv_count": len(valid_irv),
        "scores": scores,
        "best_reagent": best,
        "warnings": result.get("warnings") or [],
    }


# ═══════════════════════════════════════════════════════════════════
# Генерация PDF (Этап 3)
# ═══════════════════════════════════════════════════════════════════

def _fmt_num(val, decimals: int = 2, suffix: str = "") -> str:
    """Форматирование числа для LaTeX, None → ---."""
    if val is None:
        return "---"
    try:
        fv = float(val)
        if np.isnan(fv) or np.isinf(fv):
            return "---"
        return f"{fv:.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return str(val)


def _fmt_signed(val, decimals: int = 2, suffix: str = "") -> str:
    """Форматирование числа со знаком (+/-) и опциональным суффиксом."""
    if val is None:
        return "---"
    try:
        fv = float(val)
        if np.isnan(fv) or np.isinf(fv):
            return "---"
        return f"{fv:+.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return "---"


# Фазы цикла продувки — подписи как в well_events_chart.js / visual_timeline.js.
# ЗЕРКАЛО: PURGE_PHASE_RU в chapter_render.js (таблица «Приложение 1»).
from backend.i18n.report_strings import (L as _L, month_en as _month_en,
                                        title_en as _title_en, note_en as _note_en,
                                        dur_en as _dur_en)

_OLD_INTRO_RX = re.compile(
    r"с целью адаптации технологии\s+к условиям скважины №\S+?\s+"
    r"проводились работы по выбору\s+оптимального реагента,\s*"
    r"оптимальной концентрации и периода дозирования",
    re.S,
)


_INTRO_EN_RX = [
    (re.compile(r"В период с (\S+) по (\S+) в рамках оптимизации работы скважины "
                r"проводилось дозирование ТПАВ с выбранной периодичностью\."),
     r"From \1 to \2, surfactant dosing was carried out at the selected frequency "
     r"as part of well operation optimisation."),
    (re.compile(r"Параметры работы скважины фиксировались в режиме реального времени "
                r"датчиками (\S+) \(серийные номера: ([^)]*)\)\."),
     r"Well operating parameters were recorded in real time by \1 sensors "
     r"(serial numbers: \2)."),
    (re.compile(r"Частота опроса — 1 измерение в минуту\."),
     "Sampling rate — 1 measurement per minute."),
]


_SPEC_VERDICT_EN = [
    # фразы посигнальных вердиктов (chapter_render.js: buildPressureSpectrumComparison)
    (re.compile(r"P устьевое"), "Wellhead pressure"),
    (re.compile(r"ΔP \(перепад\)"), "ΔP (differential)"),
    (re.compile(r"рост медианного устьевого давления"), "median wellhead pressure increased"),
    (re.compile(r"снижение медианного устьевого давления"), "median wellhead pressure decreased"),
    (re.compile(r"перепад ΔP вырос"), "differential pressure ΔP increased"),
    (re.compile(r"перепад ΔP снизился"), "differential pressure ΔP decreased"),
    (re.compile(r"увеличение дебита"), "flow rate increase"),
    (re.compile(r"снижение дебита"), "flow rate decrease"),
    (re.compile(r"\(положительно\)"), "(positive)"),
    (re.compile(r"\(отрицательно\)"), "(negative)"),
    (re.compile(r"\bмедиана\b"), "median"),
    (re.compile(r"спектр расширился"), "spectrum widened"),
    (re.compile(r"спектр сузился"), "spectrum narrowed"),
    (re.compile(r"спектр расширился"), "spectrum widened"),
    (re.compile(r"спектр сузился"), "spectrum narrowed"),
    (re.compile(r"улучшение"), "improvement"),
    (re.compile(r"ухудшение"), "deterioration"),
    (re.compile(r"менее стабильная работа"), "less stable operation"),
    (re.compile(r"более стабильная работа"), "more stable operation"),
    (re.compile(r"стабильная работа"), "stable operation"),
    (re.compile(r"\(оценивать с учётом режима и продувок/вбросов\)"),
     "(to be assessed together with the regime and blowdowns/injections)"),
    (re.compile(r"класс стабильности"), "stability class"),
    (re.compile(r"без значимых изменений"), "no significant change"),
    (re.compile(r"нестабильный"), "unstable"),
    (re.compile(r"умеренный"), "moderate"),
    (re.compile(r"стабильный"), "stable"),
    (re.compile(r"бимодальный"), "bimodal"),
    (re.compile(r"Относительно"), "Relative to"),
    (re.compile(r"Наблюдение"), "Observation"),
    (re.compile(r"возможно"), "possibly"),
]


def _spec_verdict_to_en(txt: str) -> str:
    """EN-версия вердикта сравнения спектров.

    Вердикт вычисляется в chapter_render.js и замораживается в снапшоте, то
    есть по-русски. Фразы формульные, поэтому переводим по шаблонам.
    """
    if not txt:
        return txt
    out = txt
    for rx, rep in _SPEC_VERDICT_EN:
        out = rx.sub(rep, out)
    return out


def _intro_to_en(txt: str) -> str:
    """EN-версия вводного абзаца главы.

    Текст генерируется в customer_daily_service без языка и замораживается в
    снапшоте, поэтому переводим на рендере по шаблонам: даты, модель датчика и
    серийные номера подставляются из исходной строки.
    """
    if not txt:
        return txt
    out = txt
    for rx, rep in _INTRO_EN_RX:
        out = rx.sub(rep, out)
    return out


def _rewrite_intro_phrase(txt: str) -> str:
    """Заменяет старую вводную формулировку на согласованную заказчиком.

    Нужна потому, что фраза заморожена в data_snapshot ранее сохранённых
    блоков: правка генератора действует только на новые. Подмена идёт на
    рендере и одинаково работает для полного и сокращённого отчёта.
    """
    if not txt or "с целью адаптации технологии" not in txt:
        return txt
    return _OLD_INTRO_RX.sub(
        "в рамках оптимизации работы скважины проводилось дозирование ТПАВ "
        "с выбранной периодичностью", txt)


# Реакция реагента — это скорость отклика на вброс, поэтому категории названы
# по скорости (решение заказчика 2026-07-29). Пороги и расчёт не меняются,
# переименование только на выводе.
_REACTION_LABEL_RU = {
    "выраженная": "быстрая",
    "умеренная": "медленная",
    "слабо выраженная": "невысокая",
    "слабая": "невысокая",
}


_REAGENT_NARR_L = {
    "ru": {
        "made":      "За период ({d} сут.) сделано {n}",
        "merged":    " (после группировки близких — {m})",
        "types":     "Применялось {n} типа реагента.",
        "top1":      "Чаще всего применялся {name} — {n} ИРВ ({pct}%).",
        "top2":      "На втором месте — {name} ({n} ИРВ, {pct}%).",
        "total_qty": "Суммарный расход: {q} (в т.ч. {name} — {qn}).",
        "rate":      "Темп: {r} вбр./сут (≈ {w} вбр./нед).",
        "eff1":      "По эффективности лидирует {name} ({score}%), «{cat}».",
        "eff2":      "На втором месте — {name} ({score}%).",
        "react1":    "По реакции на вброс лидирует {name} ({score}%), «{cat}».",
    },
    "en": {
        "made":      "Over the period ({d} days) {n} injections were made",
        "merged":    " ({m} after grouping close ones)",
        "types":     "{n} reagent types were used.",
        "top1":      "The most frequently used was {name} — {n} RTI ({pct}%).",
        "top2":      "Second — {name} ({n} RTI, {pct}%).",
        "total_qty": "Total consumption: {q} (incl. {name} — {qn}).",
        "rate":      "Rate: {r} inj./day (≈ {w} inj./week).",
        "eff1":      "The effectiveness leader is {name} ({score}%), «{cat}».",
        "eff2":      "Second — {name} ({score}%).",
        "react1":    "The response leader is {name} ({score}%), «{cat}».",
    },
}


def _rn(lang: str) -> dict:
    """Фразы нарратива реагентов на языке отчёта."""
    return _REAGENT_NARR_L.get(lang, _REAGENT_NARR_L["ru"])


def _series_stats(chart_data: list) -> dict:
    """Показатели периода ПО ТОМУ ЖЕ РЯДУ, который нарисован на графиках.

    Зачем: в снапшоте есть готовые flow_median/dp_median и т.п., но они
    посчитаны по другому ряду (часовой ряд из collect_stage_stats), чем
    chart_data, из которого строятся графики и спектр. На скв.98 за май это
    давало 8.92 в таблице против 8.10 на графике — читатель видит противоречие.
    Единый источник для ОТОБРАЖАЕМЫХ чисел — chart_data.

    База: активные точки (q>0) — как и написано в подписи стат-таблицы
    («исключены простои»). Возвращает None-поля, если данных нет.
    """
    import statistics as _st

    pts = [p for p in (chart_data or []) if isinstance(p, dict)]
    def _num(p, k):
        v = p.get(k)
        return float(v) if isinstance(v, (int, float)) and v == v else None

    active = [p for p in pts if (_num(p, "q") or 0) > 0]
    base = active or pts
    out: dict = {}
    for key, field in (("flow", "q"), ("dp", "dp"),
                       ("p_tube", "p_tube"), ("p_line", "p_line")):
        xs = [v for v in (_num(p, field) for p in base) if v is not None]
        if not xs:
            out[f"{key}_median"] = out[f"{key}_avg"] = None
            out[f"{key}_min"] = out[f"{key}_max"] = None
            continue
        out[f"{key}_median"] = _st.median(xs)
        out[f"{key}_avg"] = sum(xs) / len(xs)
        out[f"{key}_min"] = min(xs)
        out[f"{key}_max"] = max(xs)
    return out


def _reaction_label(cat) -> str:
    c = str(cat or "").strip()
    return _REACTION_LABEL_RU.get(c, c)


PURGE_PHASE_RU = {
    "start": "Начало продувки",
    "press": "Набор давления",
    "stop": "Пуск скважины в линию",
}

_SEGMENT_TYPE_RU = {
    "initial": "Начальный",
    "stable": "Стабильный",
    "rise": "Рост",
    "decline": "Снижение",
    "sharp_rise": "Резкий рост",
    "sharp_decline": "Резкое снижение",
}


def _translate_segment_type(type_str: str, lang: str = "ru") -> str:
    """Перевод типа сегмента на русский (парность с HTML); lang='en' → английский."""
    ru = _SEGMENT_TYPE_RU.get(type_str, type_str)
    return _L(ru, lang)


def _fmt_date(d) -> str:
    """Форматирование даты/datetime: если время не 00:00 — покажем и его."""
    if d is None:
        return "---"
    if isinstance(d, datetime):
        if d.hour == 0 and d.minute == 0 and d.second == 0:
            return d.strftime("%d.%m.%Y")
        return d.strftime("%d.%m.%Y %H:%M")
    return d.strftime("%d.%m.%Y")


def _narrative_to_latex(text: str) -> str:
    """Многострочный narrative → LaTeX с \\\\ на концах строк.

    Экранирует спецсимволы, строки списков "• ..." превращает в отдельные абзацы.
    """
    from backend.services.daily_report_service import _tex_escape

    if not text:
        return ""
    lines = text.split("\n")
    out_lines = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        escaped = _tex_escape(ln)
        # Символ '•' остаётся как есть (Unicode поддерживается fontspec)
        out_lines.append(escaped)
    # Соединяем через \\\\ (перенос строки в LaTeX) и \vspace для разделов
    return "\\\\\n".join(out_lines)


def _add_formatted_fields(stage: dict) -> dict:
    """Добавить в stage *_fmt строковые представления для LaTeX."""
    from backend.services.daily_report_service import _tex_escape

    stage["date_from"] = _fmt_date(stage.get("date_from"))
    stage["date_to"] = _fmt_date(stage.get("date_to"))

    stage["p_tube_median_fmt"] = _fmt_num(stage.get("p_tube_median"))
    stage["p_line_median_fmt"] = _fmt_num(stage.get("p_line_median"))
    stage["dp_median_fmt"] = _fmt_num(stage.get("dp_median"))

    dp_trend = stage.get("dp_trend")
    if dp_trend and dp_trend.get("slope_per_day") is not None:
        stage["dp_trend_fmt"] = _fmt_signed(dp_trend.get("slope_per_day"), 3)
    else:
        stage["dp_trend_fmt"] = "---"

    stage["flow_median_fmt"] = _fmt_num(stage.get("flow_median"))
    stage["flow_avg_fmt"] = _fmt_num(stage.get("flow_avg"))
    stage["flow_cumulative_fmt"] = _fmt_num(stage.get("flow_cumulative"), 1)
    stage["q_max_fmt"] = _fmt_num(stage.get("q_max"))
    stage["q_min_fmt"] = _fmt_num(stage.get("q_min"))
    if stage.get("q_max_time"):
        stage["q_max_time_fmt"] = _fmt_date(stage["q_max_time"])
    else:
        stage["q_max_time_fmt"] = "---"
    stage["working_hours_fmt"] = _fmt_num(stage.get("working_hours"), 0)
    stage["downtime_hours_fmt"] = _fmt_num(stage.get("downtime_hours"), 0)
    stage["utilization_pct_fmt"] = _fmt_num(stage.get("utilization_pct"), 1)
    stage["downtime_loss_fmt"] = _fmt_num(stage.get("downtime_loss"), 2)
    stage["reagent_qty_fmt"] = _fmt_num(stage.get("reagent_qty"), 1)
    # Счётчики: None (метрика не заполнена при ручном вводе) → «---», не «0»
    stage["purge_count_fmt"] = _fmt_num(stage.get("purge_count"), 0)
    stage["reagent_count_fmt"] = _fmt_num(stage.get("reagent_count"), 0)

    # Описание этапа (из well_status.note) — экранируем
    if stage.get("description"):
        stage["description"] = _tex_escape(str(stage["description"]).strip())
    else:
        stage["description"] = None

    # Narrative-текст (многострочный) — экранируем с переносами для LaTeX
    if stage.get("narrative"):
        stage["narrative"] = _narrative_to_latex(stage["narrative"])

    # Score (для оптимального режима)
    if "score" in stage:
        stage["score_fmt"] = _fmt_num(stage.get("score"), 2)

    # Реагенты: total_qty_fmt
    for r in stage.get("reagent_stats", []) or []:
        r["name"] = _tex_escape(r.get("name", ""))
        r["total_qty_fmt"] = _fmt_num(r.get("total_qty"), 1)

    # Вступление к §3 — экранируем неконтролируемые поля (serial/label),
    # но НЕ трогаем intro_text/gateway_text (мы авторим их сами с
    # литералами LaTeX вроде \, и --).
    intro = stage.get("intro")
    if intro:
        for s in (intro.get("sensors") or []):
            if s.get("serial") is not None:
                s["serial"] = _tex_escape(str(s["serial"]))
            if s.get("label") is not None:
                s["label"] = _tex_escape(str(s["label"]))

    return stage


def _format_comparison(comparison: dict) -> dict:
    """Добавить *_fmt поля в comparison для LaTeX."""
    out = dict(comparison)
    out["delta_p_tube_fmt"] = _fmt_signed(comparison.get("delta_p_tube"))
    out["delta_p_line_fmt"] = _fmt_signed(comparison.get("delta_p_line"))
    out["delta_dp_fmt"] = _fmt_signed(comparison.get("delta_dp"))
    out["delta_p_tube_pct_fmt"] = _fmt_signed(comparison.get("delta_p_tube_pct"), 1)
    out["delta_p_line_pct_fmt"] = _fmt_signed(comparison.get("delta_p_line_pct"), 1)
    out["delta_dp_pct_fmt"] = _fmt_signed(comparison.get("delta_dp_pct"), 1)
    out["delta_flow_median_fmt"] = _fmt_signed(comparison.get("delta_flow_median"))
    out["delta_flow_avg_fmt"] = _fmt_signed(comparison.get("delta_flow_avg"))
    out["delta_flow_median_pct_fmt"] = _fmt_signed(
        comparison.get("delta_flow_median_pct"), 1,
    )
    out["delta_flow_avg_pct_fmt"] = _fmt_signed(
        comparison.get("delta_flow_avg_pct"), 1,
    )
    out["delta_utilization_pct_fmt"] = _fmt_signed(
        comparison.get("delta_utilization_pct"), 1,
    )

    # None = метрика не заполнена → «---», а не «0» (ноль = «изменений нет»)
    def _fmt_count_delta(v):
        if v is None:
            return "---"
        return f"{int(v):+d}" if v else "0"

    out["delta_purge_count_fmt"] = _fmt_count_delta(
        comparison.get("delta_purge_count"),
    )
    out["delta_reagent_count_fmt"] = _fmt_count_delta(
        comparison.get("delta_reagent_count"),
    )
    return out


def _format_comparison_block(
    c: dict, *, render_chart: bool = True,
    chart_dir: Path | None = None,
) -> dict:
    """Готовит блок kind='comparison'/'adaptation_comparison' под LaTeX.

    Снапшот формата `wz3cmp_v1`:
        { _v, metric, metric_label, method, toggles,
          segments: [{ letter, source, from, to, from_ts, to_ts,
                       duration_hours, n, mean, median, min, max,
                       slope_per_hour, slope_per_day, r2,
                       curve_x_hours, curve_y, intercept }, …] }

    Если `render_chart=True` — рендерит PNG сравнения участков
    (Δt от начала, как в UI превью блока) и кладёт путь в `chart_path`.
    """
    from backend.services.daily_report_service import _tex_escape
    snap = c.get("data_snapshot") or {}
    segs_raw = snap.get("segments") or []
    method = snap.get("method") or ""
    method_label = "Theil-Sen" if method == "theil_sen" else "МНК линейная"

    # ── PNG графика сравнения (если есть кривые в снапшоте) ──
    chart_path: str | None = None
    if render_chart and segs_raw:
        try:
            from backend.services.block_chart_renderer import (
                render_segments_comparison_chart,
            )
            from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
            block_id = c.get("block_id") or "x"
            # Абсолютный путь — xelatex запускается с cwd=TEMP_DIR,
            # относительный путь не разрешится. chart_dir per-request
            # (эфемерный) или TEMP_DIR (legacy).
            if chart_dir is not None:
                chart_dir.mkdir(parents=True, exist_ok=True)
                png_path = (chart_dir / f"cmp_block_{block_id}.png").resolve()
            else:
                _ensure_dirs()
                png_path = (TEMP_DIR / f"cmp_block_{block_id}.png").resolve()
            result = render_segments_comparison_chart(snap, png_path)
            if result:
                chart_path = str(result)
        except Exception:
            log.exception("comparison chart render failed for block %s", c.get("block_id"))

    segs_fmt = []
    for s in segs_raw:
        slope_h = s.get("slope_per_hour")
        if slope_h is None:
            arrow = "→"
        elif slope_h > 0.001:
            arrow = "↑"
        elif slope_h < -0.001:
            arrow = "↓"
        else:
            arrow = "→"
        dur_h = s.get("duration_hours") or 0
        dur_d = int(dur_h // 24)
        dur_rem = dur_h - dur_d * 24
        source = s.get("source") or ""
        src_label = "UzKorGaz" if source == "customer" else "UniTool"
        segs_fmt.append({
            "letter":     _tex_escape(str(s.get("letter") or "")),
            "source":     _tex_escape(src_label),
            "from":       _tex_escape(str(s.get("from") or s.get("from_ts") or "")[:16]),
            "to":         _tex_escape(str(s.get("to")   or s.get("to_ts")   or "")[:16]),
            "duration":   f"{dur_d} сут {dur_rem:.1f} ч" if dur_h else "—",
            "n":          s.get("n") or 0,
            "mean_fmt":   _fmt_num(s.get("mean"), 2),
            "median_fmt": _fmt_num(s.get("median"), 2),
            "min_fmt":    _fmt_num(s.get("min"), 2),
            "max_fmt":    _fmt_num(s.get("max"), 2),
            "slope_h_fmt": _fmt_signed(slope_h, 4),
            "slope_d_fmt": _fmt_signed(s.get("slope_per_day"), 3),
            "r2_fmt":     _fmt_num(s.get("r2"), 3),
            "arrow":      arrow,
        })

    _parts_in = dict(c.get("parts") or {})
    _DEFAULT_CMP_PARTS = ("prefix_note", "segments_table", "chart",
                          "description", "suffix_note")
    parts = {k: (bool(_parts_in.get(k)) if k in _parts_in else True)
             for k in _DEFAULT_CMP_PARTS}
    _pre = str((c.get("params") or {}).get("prefix_note")
               or c.get("prefix_note") or "").strip()
    _suf = str((c.get("params") or {}).get("suffix_note")
               or c.get("suffix_note") or "").strip()
    return {
        "block_id":         c.get("block_id"),
        "title":            _tex_escape(str(c.get("title") or "")),
        "comment":          _tex_escape(str(c.get("comment") or "")),
        "metric_label":     _tex_escape(str(snap.get("metric_label") or snap.get("metric") or "—")),
        "method_label":     _tex_escape(method_label),
        "segments":         segs_fmt,
        "chart_path":       chart_path,
        "has_data":         bool(segs_fmt),
        "parts":            parts,
        "prefix_note":      _pre,
        "suffix_note":      _suf,
        "prefix_note_tex":  _tex_escape(_pre) if _pre else "",
        "suffix_note_tex":  _tex_escape(_suf) if _suf else "",
    }


def _format_sensor_customer_comparison(
    b: dict,
    *,
    render_charts: bool = True,
    chart_dir: Path | None = None,
    report_profile: str = "full",
    report_lang: str = "ru",
) -> dict:
    """Форматирует блок kind='sensor_customer_comparison' для LaTeX.

    Snapshot ожидается в формате:
        {
          period_from, period_to, well_number,
          curves: {sensor_q, customer_q, sensor_dp, customer_dp},
          daily_diff: [{date, sensor_q, customer_q, delta_q, ...}, ...],
          summary: {sensor_q_avg, customer_q_avg, delta_q_avg, delta_q_pct, ...},
          conclusion: str,
          settings: {show_q_chart, show_dp_chart, show_table, show_conclusion},
        }
    """
    from backend.services.daily_report_service import _tex_escape

    snap = b.get("data_snapshot") or {}
    # Дополняем снапшот производными полями анализа (старые блоки) — чтобы PDF
    # показывал тот же анализ, что HTML/модалка (принцип «всё из анализа → отчёт»).
    try:
        from backend.services.comparison_service import enrich_scc_snapshot
        enrich_scc_snapshot(snap, report_lang)
    except Exception:
        pass
    params = b.get("params") or {}
    title = b.get("title") or "Сопоставление LoRa / УзКорГаз"
    comment = b.get("comment") or ""

    summary = snap.get("summary") or {}
    daily_diff = snap.get("daily_diff") or []
    conclusion = snap.get("conclusion") or ""
    settings = snap.get("settings") or {}

    period_from = snap.get("period_from") or params.get("period_from") or ""
    period_to = snap.get("period_to") or params.get("period_to") or ""

    # Форматирование чисел для LaTeX
    def fmt(v, decimals=2):
        if v is None:
            return "—"
        return f"{v:.{decimals}f}"

    def fmt_pct(v):
        if v is None:
            return "—"
        sign = "+" if v >= 0 else ""
        return f"{sign}{v:.1f}\\%"

    # Сводка
    summary_fmt = {
        "sensor_q_avg": fmt(summary.get("sensor_q_avg")),
        "customer_q_avg": fmt(summary.get("customer_q_avg")),
        "delta_q_avg": fmt(summary.get("delta_q_avg"), 3),
        "delta_q_pct": fmt_pct(summary.get("delta_q_pct")),
        "sensor_q_total_avg": fmt(summary.get("sensor_q_total_avg")),
        "customer_q_total_avg": fmt(summary.get("customer_q_total_avg")),
        "delta_q_total_pct": fmt_pct(summary.get("delta_q_total_pct")),
        "sensor_dp_avg": fmt(summary.get("sensor_dp_avg")),
        "customer_dp_avg": fmt(summary.get("customer_dp_avg")),
        "delta_dp_avg": fmt(summary.get("delta_dp_avg"), 3),
        "delta_dp_pct": fmt_pct(summary.get("delta_dp_pct")),
        "days_total": summary.get("days_total", 0),
        "days_matched": summary.get("days_matched", 0),
    }

    # Таблица: первые 15 строк (для компактности)
    table_rows = []
    for row in daily_diff[:15]:
        table_rows.append({
            "date": row.get("date", ""),
            "sensor_q": fmt(row.get("sensor_q")),
            "customer_q": fmt(row.get("customer_q")),
            "delta_q": fmt(row.get("delta_q"), 3),
            "sensor_dp": fmt(row.get("sensor_dp")),
            "customer_dp": fmt(row.get("customer_dp")),
            "delta_dp": fmt(row.get("delta_dp"), 3),
        })

    has_more_rows = len(daily_diff) > 15

    # TODO: рендер графиков PNG если render_charts и chart_dir

    # Генерация latex_content для рендеринга в шаблоне.
    # Заголовок и Plotly-график (scc-{id}-chart-q) добавляет шаблон §3.4.
    # Гейтинг новых секций по params.parts (default ON)
    _parts = params.get("parts") or {}
    _scc_on = lambda k: _parts.get(k) is not False  # noqa: E731
    _en_scc = (report_lang == "en")
    # brief-профиль: гасим методику/посуточную таблицу/анализ согласия/заключение,
    # сводная таблица остаётся (см. TZ_brief_report.md §1.1a).
    _brief = report_profile == "brief"

    latex_lines = []
    latex_lines.append(r"{\footnotesize")
    latex_lines.append(f"\\textbf{{{'Period:' if _en_scc else 'Период:'}}} {period_from}~--~{period_to}")
    if comment.strip():
        latex_lines.append(f"\\par {_tex_escape(comment)}")
    latex_lines.append("}")
    latex_lines.append("")

    # Методика сопоставления (манометры LoRa ↔ суточные сводки УзКорГаз)
    methodology = snap.get("methodology") or ""
    if _en_scc and methodology:
        # Методика заморожена по-русски — пересобираем ту же фразу по-английски.
        try:
            from backend.services.comparison_service import _methodology_text
            methodology = _methodology_text(str(snap.get("well_number") or ""),
                                            str(snap.get("period_from") or ""),
                                            str(snap.get("period_to") or ""), lang="en")
        except Exception:
            log.exception("methodology(en) failed")
    if methodology and _scc_on("methodology") and not _brief:
        latex_lines.append(r"{\footnotesize \textbf{%s} %s\par}"
                           % ("Method:" if _en_scc else "Методика:", _tex_escape(methodology)))
        latex_lines.append("")

    # Сводная таблица
    if summary_fmt.get("sensor_q_avg") and summary_fmt.get("customer_q_avg"):
        latex_lines.append(r"{\scriptsize \textbf{%s~@@T1@@.} %s}"
                           % (("Table", "Comparison summary: LoRa and UzKorGaz medians, deviation.")
                              if _en_scc else
                              ("Табл.", "Сводка сравнения: медианы LoRa и УзКорГаз, отклонение.")))
        latex_lines.append(r"\vspace{0.2em}")
        latex_lines.append("")
        latex_lines.append(r"{\footnotesize")
        latex_lines.append(r"\begin{tabularx}{\textwidth}{|X|R{2.5cm}|R{2.5cm}|R{2cm}|}")
        latex_lines.append(r"\hline")
        latex_lines.append(r"\textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{$\Delta$} \\"
                           % (("Indicator","LoRa (sensor)","UzKorGaz") if _en_scc
                              else ("Показатель","LoRa (датчик)","УзКорГаз")))
        latex_lines.append(r"\hline")
        latex_lines.append(
            (f"$Q$ operating avg., 10$^3$ m$^3$/day & " if _en_scc
             else f"$Q$ рабочий средн., тыс.м$^3$/сут & ")
            + f"{summary_fmt['sensor_q_avg']} & "
            f"{summary_fmt['customer_q_avg']} & {summary_fmt['delta_q_pct']} \\\\"
        )
        latex_lines.append(r"\hline")
        if summary_fmt.get("sensor_q_total_avg") and summary_fmt.get("sensor_q_total_avg") != "—":
            latex_lines.append(
                (f"$Q$ total avg., 10$^3$ m$^3$/day & " if _en_scc
                 else f"$Q$ общий средн., тыс.м$^3$/сут & ")
                + f"{summary_fmt['sensor_q_total_avg']} & "
                f"{summary_fmt['customer_q_total_avg']} & {summary_fmt['delta_q_total_pct']} \\\\"
            )
            latex_lines.append(r"\hline")
        if summary_fmt.get("sensor_dp_avg"):
            latex_lines.append(
                (f"$\\Delta P$ avg., kgf/cm$^2$ & " if _en_scc
                 else f"$\\Delta P$ средн., кгс/см$^2$ & ")
                + f"{summary_fmt['sensor_dp_avg']} & "
                f"{summary_fmt['customer_dp_avg']} & {summary_fmt['delta_dp_pct']} \\\\"
            )
            latex_lines.append(r"\hline")
        latex_lines.append(r"\end{tabularx}}")
        latex_lines.append("")

    # Посуточная таблица сравнения (на всю ширину страницы) — паритет с HTML
    # (brief: убрана — остаётся только сводная таблица, TZ_brief_report.md §1.1a)
    if daily_diff and not _brief:
        latex_lines.append(r"\vspace{0.3em}")
        latex_lines.append(r"{\scriptsize \textbf{%s~@@T2@@.} %s}"
                           % (("Table", "Daily comparison LoRa / UzKorGaz.") if _en_scc
                              else ("Табл.", "Посуточное сравнение LoRa / УзКорГаз.")))
        latex_lines.append(r"\vspace{0.15em}")
        latex_lines.append("")
        latex_lines.append(r"{\scriptsize")
        latex_lines.append(r"\begin{tabularx}{\textwidth}{|c|*{9}{>{\RaggedLeft\arraybackslash}X|}}")
        latex_lines.append(r"\hline")
        if _en_scc:
            latex_lines.append(
                r"\textbf{Date} & \textbf{$Q_{op}$ LoRa} & \textbf{$Q_{op}$ UzKG} & \textbf{$\Delta Q_{op}$} & "
                r"\textbf{$Q_{tot}$ LoRa} & \textbf{$Q_{tot}$ UzKG} & \textbf{$\Delta Q_{tot}$} & "
                r"\textbf{$\Delta P$ LoRa} & \textbf{$\Delta P$ UzKG} & \textbf{$\Delta\Delta P$} \\"
            )
        else:
            latex_lines.append(
                r"\textbf{Дата} & \textbf{$Q_{раб}$ LoRa} & \textbf{$Q_{раб}$ УзКГ} & \textbf{$\Delta Q_{раб}$} & "
                r"\textbf{$Q_{общ}$ LoRa} & \textbf{$Q_{общ}$ УзКГ} & \textbf{$\Delta Q_{общ}$} & "
                r"\textbf{$\Delta P$ LoRa} & \textbf{$\Delta P$ УзКГ} & \textbf{$\Delta\Delta P$} \\"
            )
        latex_lines.append(r"\hline")
        for row in daily_diff:
            latex_lines.append(
                f"{_tex_escape(str(row.get('date','')))} & {fmt(row.get('sensor_q'))} & "
                f"{fmt(row.get('customer_q'))} & {fmt(row.get('delta_q'), 3)} & "
                f"{fmt(row.get('sensor_q_total'))} & {fmt(row.get('customer_q_total'))} & "
                f"{fmt(row.get('delta_q_total'), 3)} & "
                f"{fmt(row.get('sensor_dp'))} & {fmt(row.get('customer_dp'))} & "
                f"{fmt(row.get('delta_dp'), 3)} \\\\"
            )
            latex_lines.append(r"\hline")
        latex_lines.append(r"\end{tabularx}}")
        latex_lines.append("")
        if _en_scc:
            latex_lines.append(
                r"{\footnotesize\itshape Columns: $Q_{op}$ --- operating flow rate (excluding "
                r"downtime), $Q_{tot}$ --- total daily flow rate; LoRa --- our sensors, UzKG --- "
                r"UzKorGaz reports; $\Delta$ --- difference (LoRa $-$ UzKG); $\Delta P$ --- "
                r"differential pressure. Values by day over the comparison period.}"
            )
        else:
            latex_lines.append(
                r"{\footnotesize\itshape Колонки: $Q_{раб}$ --- рабочий дебит (без простоев), "
                r"$Q_{общ}$ --- общий дебит за сутки; LoRa --- наши датчики, УзКГ --- сводки "
                r"УзКорГаз; $\Delta$ --- разница (LoRa $-$ УзКГ); $\Delta P$ --- перепад давления. "
                r"Значения по дням за период сопоставления.}"
            )
        latex_lines.append("")

    # ── Анализ согласия (отклонение, тренды, смещение/разброс, задержка) ──
    analysis = snap.get("analysis") or {}
    a_rows = [analysis.get(k) for k in ("q_working", "q_total", "dp")]
    a_rows = [a for a in a_rows if a and not a.get("insufficient")]
    if a_rows and not _brief:
        def _fa(v, d=0):
            try:
                return f"{float(v):.{d}f}"
            except (TypeError, ValueError):
                return "—"
        latex_lines.append(r"\vspace{0.3em}")
        latex_lines.append(r"{\footnotesize \textbf{%s}\par"
                           % ("Agreement analysis LoRa / UzKorGaz." if _en_scc
                              else "Анализ согласия LoRa / УзКорГаз."))
        for a in a_rows:
            latex_lines.append(r"\smallskip $\bullet$~" + _tex_escape(str(a.get("verdict") or "")) + r"\par")
        latex_lines.append("}")
        latex_lines.append(r"\vspace{0.15em}")
        latex_lines.append(r"{\scriptsize")
        latex_lines.append(r"\begin{tabularx}{\textwidth}{|X|R{2.2cm}|R{2.4cm}|R{1.8cm}|R{2cm}|R{1.8cm}|}")
        latex_lines.append(r"\hline")
        latex_lines.append(r"\textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{%s} \\"
                           % (("Indicator","Bias,\%","Spread MAPE,\%","Shape $r$","Trend","Lag,d") if _en_scc
                              else ("Показатель","Смещение,\%","Разброс MAPE,\%","Форма $r$","Тренд","Задержка,дн")))
        latex_lines.append(r"\hline")
        for a in a_rows:
            _tm_yes, _tm_no = ("match", "diverge") if _en_scc else ("совпад.", "расход.")
            tm = "---" if a.get("trend_match") is None else (_tm_yes if a.get("trend_match") else _tm_no)
            rr = "—" if a.get("pearson_r") is None else _fa(a.get("pearson_r"), 2)
            latex_lines.append(
                f"{_tex_escape(str(a.get('label')))} & {_fa(a.get('bias_pct'))} & {_fa(a.get('mape'))} & "
                f"{rr} & {tm} & {a.get('best_lag_days') or 0} \\\\"
            )
            latex_lines.append(r"\hline")
        latex_lines.append(r"\end{tabularx}}")
        latex_lines.append("")

    # ── Сравнение характера динамики по ТРЁМ показателям (Q раб / Q общ / ΔP) ──
    tc_list = snap.get("trend_characters") or (
        [snap["trend_character"]] if snap.get("trend_character") else [])
    tc_show = [t for t in tc_list if t and (t.get("sensor_seq") or t.get("verdict"))] \
        if _scc_on("trend_character") else []
    if tc_show:
        def _ot(t):
            if t.get("overall_match") is None:
                return "—"
            if t.get("overall_match"):
                return ((f"match (both --- {_tex_escape(str(t.get('overall_sensor') or ''))})")
                        if _en_scc else
                        (f"совпадает (оба --- {_tex_escape(str(t.get('overall_sensor') or ''))})"))
            if _en_scc:
                return (f"diverge (LoRa --- {_tex_escape(str(t.get('overall_sensor') or ''))}, "
                        f"UzKG --- {_tex_escape(str(t.get('overall_customer') or ''))})")
            return (f"расходится (LoRa --- {_tex_escape(str(t.get('overall_sensor') or ''))}, "
                    f"УзКГ --- {_tex_escape(str(t.get('overall_customer') or ''))})")

        def _shape(t):
            sc = t.get("shape_corr")
            lag = t.get("best_lag") or 0
            _lag_w = " (lag ~%d d)" if _en_scc else " (лаг ~%d дн)"
            return "—" if sc is None else (f"r={sc:.2f}" + ((_lag_w % abs(lag)) if lag else ""))

        def _day(t):
            agr, agr_lag = t.get("agreement_pct"), t.get("agreement_lag_pct")
            if agr is None:
                return "—"
            _wl = " (with lag {v:.0f}\\%)" if _en_scc else " (с лагом {v:.0f}\\%)"
            return f"{agr:.0f}\\%" + (_wl.format(v=agr_lag)
                                      if (agr_lag is not None and agr_lag != agr) else "")
        latex_lines.append(r"\vspace{0.3em}")
        latex_lines.append(r"{\footnotesize \textbf{%s}\par"
                           % ("Comparison of dynamics character (LoRa vs UzKorGaz)." if _en_scc
                              else "Сравнение характера динамики (LoRa vs УзКорГаз)."))
        latex_lines.append(r"\smallskip")
        latex_lines.append(r"{\scriptsize")
        latex_lines.append(r"\begin{tabularx}{\textwidth}{|l|X|X|X|c|c|}")
        latex_lines.append(r"\hline")
        latex_lines.append(r"\textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{%s} & \textbf{%s} \\"
                           % (("Indicator","LoRa: phases","UzKG: phases","Overall trend","Shape","Daily")
                              if _en_scc else
                              ("Показатель","LoRa: фазы","УзКГ: фазы","Общий тренд","Форма","Посут.")))
        latex_lines.append(r"\hline")
        for t in tc_show:
            latex_lines.append("%s & %s & %s & %s & %s & %s \\\\" % (
                _tex_escape(str(t.get("label") or "—")),
                _tex_escape(str(t.get("sensor_seq") or "—")),
                _tex_escape(str(t.get("customer_seq") or "—")),
                _ot(t), _shape(t), _day(t)))
            latex_lines.append(r"\hline")
        latex_lines.append(r"\end{tabularx}}")
        for t in tc_show:
            if t.get("verdict"):
                latex_lines.append(r"\smallskip $\bullet$~" + _tex_escape(str(t["verdict"])) + r"\par")
        latex_lines.append((r"{\scriptsize\itshape Assessment by robust measures --- overall "
                            r"trend and shape allowing for the lag; daily agreement is given for "
                            r"reference (sensitive to the daily granularity of UzKorGaz reports)."
                            r"\par}}") if _en_scc else
                           (r"{\scriptsize\itshape Оценка по устойчивым мерам --- общий тренд "
                            r"и форма с учётом задержки; посуточное совпадение справочно "
                            r"(чувствительно к суточной дискретности сводок УзКорГаз).\par}}"))
        latex_lines.append("")

    # Заключение (brief: текст-заключение гасится, см. TZ_brief_report.md §1.1a)
    if settings.get("show_conclusion", True) and conclusion.strip() and not _brief:
        latex_lines.append(r"\vspace{0.3em}")
        latex_lines.append(r"{\footnotesize \textbf{%s} " % ("Conclusion:" if _en_scc else "Заключение:")
                           + _tex_escape(conclusion) + "}")

    latex_content = "\n".join(latex_lines)

    return {
        "block_id": b.get("block_id"),
        "well_id": b.get("well_id"),
        "kind": "sensor_customer_comparison",
        "title": _tex_escape(title),
        "comment": _tex_escape(comment),
        "period_from": period_from,
        "period_to": period_to,
        "summary": summary_fmt,
        "table_rows": table_rows,
        "has_more_rows": has_more_rows,
        "total_rows": len(daily_diff),
        "conclusion": _tex_escape(conclusion),
        "settings": settings,
        "has_data": bool(daily_diff),
        "latex_content": latex_content,
    }


# Тексты _format_pressure_spectrum по языку (report_lang) — период/бины, шапка
# таблицы метрик, названия метрик из brief-набора (см. GLOSSARY_report_en.md
# «Аналитика»: медиана/среднее/СКО(σ), IQR/размах, CV).
_SPECTRUM_L = {
    "ru": {
        "period_bins": r"{\footnotesize \textbf{Период:} %s~--~%s.\quad \textbf{Бины:} P %s / $\Delta P$ %s кгс/см$^2$.}",
        "status": r"\par {\footnotesize\itshape Статус данных: %s.}",
        "caption": r"{\scriptsize \textbf{Табл.~@@T1@@.} Метрики распределения давления (спектр).}",
        "header": r"\textbf{Метрика} & \textbf{P устьевое} & \textbf{$\Delta P$} \\",
        "label_distribution": "Распределение",
        "label_stability": "Стабильность",
        "data_desc_title": r"{\footnotesize \textbf{Описание данных:}\par",
        "bimodal_banner": r"\textbf{Бимодальное распределение --- несколько режимов работы}\par",
        "modes_count_tmpl": r"\smallskip \textit{%s:} %d режима\par",
        "mode_line_tmpl": r"$\bullet$~Режим %d: центр $\approx$ %s %s, доля %s\%%, nIQR=%s --- %s\par",
        "bimodal_footnote": r"\smallskip {\scriptsize Бимодальное распределение: скважина работала в нескольких режимах. Стабильность оценивается внутри каждого режима.}",
        "signal_p_tube": "P устьевое",
        "signal_dp": "ΔP (перепад)",
        "unit_ata": "ата",
        "cmp_banner": r"{\footnotesize \textbf{Сравнение спектров (наложение).}\par",
        "cmp_relative_tmpl": r"\smallskip \textit{Относительно <<%s>>:}\par",
        "method_desc": (
            r"{\footnotesize\itshape Спектр распределения давления характеризует режим "
            r"работы скважины: узкий острый пик гистограммы --- устойчивый режим, растянутое "
            r"плоское распределение --- изменчивый. Цвет графика отражает ширину спектра (зелёный --- "
            r"узкий, оранжевый --- средний, фиолетовый --- широкий). Отслеживаемые "
            r"параметры: ширина спектра (nIQR --- межквартильный размах, делённый на медиану); "
            r"форма распределения (для скважины с переходными режимами хвосты допустимы); "
            r"медиана (для $\Delta P$ сдвиг вправо между этапами --- рост перепада, обычно положительно). "
            r"Медиана показана пунктиром. Интерпретация --- при \textbf{сравнении} периодов: "
            r"сужение спектра = стабилизация режима.}"
        ),
    },
    "en": {
        "period_bins": r"{\footnotesize \textbf{Period:} %s~--~%s.\quad \textbf{Bins:} P %s / $\Delta P$ %s kgf/cm$^2$.}",
        "status": r"\par {\footnotesize\itshape Data status: %s.}",
        "caption": r"{\scriptsize \textbf{Table~@@T1@@.} Pressure distribution metrics (spectrum).}",
        "header": r"\textbf{Metric} & \textbf{P wellhead} & \textbf{$\Delta P$} \\",
        "label_distribution": "Distribution",
        "label_stability": "Stability",
        "data_desc_title": r"{\footnotesize \textbf{Data description:}\par",
        "bimodal_banner": r"\textbf{Bimodal distribution --- several operating modes}\par",
        "modes_count_tmpl": r"\smallskip \textit{%s:} %d modes\par",
        "mode_line_tmpl": r"$\bullet$~Mode %d: centre $\approx$ %s %s, share %s\%%, nIQR=%s --- %s\par",
        "bimodal_footnote": r"\smallskip {\scriptsize Bimodal distribution: the well operated in several modes. Stability is assessed within each mode separately.}",
        "signal_p_tube": "Wellhead pressure",
        "signal_dp": "ΔP (differential)",
        "unit_ata": "atm",
        "cmp_banner": r"{\footnotesize \textbf{Spectrum comparison (overlay).}\par",
        "cmp_relative_tmpl": r"\smallskip \textit{Relative to <<%s>>:}\par",
        "method_desc": (
            r"{\footnotesize\itshape The pressure distribution spectrum characterises the well's "
            r"operating mode: a narrow sharp histogram peak --- a stable mode, a stretched "
            r"flat distribution --- a variable one. The chart colour reflects the spectrum width (green --- "
            r"narrow, orange --- medium, purple --- wide). Tracked "
            r"parameters: spectrum width (nIQR --- interquartile range divided by the median); "
            r"distribution shape (for a well with transitional modes, tails are acceptable); "
            r"median (for $\Delta P$ a rightward shift between stages --- a rise in the differential, usually positive). "
            r"The median is shown as a dashed line. Interpretation --- when \textbf{comparing} periods: "
            r"a narrower spectrum = a more stable regime.}"
        ),
    },
}
# Названия метрик из brief-набора (rows) — только те, что явно указаны в ТЗ
# (Медиана/IQR/nIQR/σ/CV/Размах). Асимметрия/Эксцесс — вне brief-набора, не локализуются.
_SPECTRUM_ROW_LABELS = {
    "ru": {
        # Название уточнено: медиана СПЕКТРА считается по распределению всех
        # точек периода и может отличаться от «ΔP медиана» в сравнительной
        # таблице, где база другая. Одинаковое имя читалось как противоречие.
        "median": "Медиана распределения, кгс/см$^2$", "iqr": "IQR (P25--P75)",
        "niqr": "nIQR = IQR/медиана", "std": r"$\sigma$ (std)",
        "cv_median": "CV, \\%", "w90": "Размах P10--P90",
        "skewness": "Асимметрия", "kurtosis": "Эксцесс",
    },
    "en": {
        "median": "Distribution median, kgf/cm$^2$", "iqr": "IQR (P25--P75)",
        "niqr": "nIQR = IQR/median", "std": r"$\sigma$ (std)",
        "cv_median": "CV, \\%", "w90": "Range P10--P90",
        "skewness": "Skewness", "kurtosis": "Kurtosis",
    },
}


# EN-описание сигнала (зеркало _describe_signal в pressure_spectrum_service.py) —
# используется ТОЛЬКО при report_lang="en"; RU-версия берётся из snapshot без
# изменений (описание заморожено на момент сохранения блока). Числовые поля
# (median/p10/p90/niqr/modes/...) читаются из того же spec, что и RU-текст —
# перевод затрагивает только шаблон предложений, не данные.
_SPECTRUM_SIGNAL_LABEL_EN = {
    "Устьевое давление": "Wellhead pressure",
    "Перепад ΔP": "ΔP (differential)",
    "P устьевое": "Wellhead pressure",
    "P трубное": "Tubing pressure",
    "ΔP (перепад)": "ΔP (differential)",
}
_SPECTRUM_STAB_EN = {
    "stable": "stable", "moderate": "moderate", "unstable": "unstable",
    "bimodal": "bimodal", "degenerate": "degenerate", "no_data": "no data",
}
_SPECTRUM_STAB_HINT_EN = {
    "stable": "pressure stays within a narrow band --- a stable regime",
    "moderate": "noticeable pressure fluctuations --- a variable regime",
    "unstable": "large pressure spread --- operation in different regimes or transitional processes",
    "bimodal": "two distinct operating modes --- see the per-mode breakdown",
    "degenerate": "no spread --- the sensor may be malfunctioning",
    "no_data": "",
}
_SPECTRUM_NORM_EN = {
    "normal": "typical", "near_normal": "acceptable",
    "non_normal": "with transitional regimes",
}


def _describe_signal_en(spec: dict) -> str:
    """EN-версия _describe_signal (pressure_spectrum_service.py) для PDF при
    report_lang="en". См. комментарий у словарей выше."""
    m = spec.get("metrics") or {}
    if not m:
        return ""
    unit = "kgf/cm²" if (spec.get("unit") or "") in ("кгс/см²", "кгс/см2") else (spec.get("unit") or "")
    label = _SPECTRUM_SIGNAL_LABEL_EN.get(spec.get("label") or "", spec.get("label") or "")
    cls = spec.get("stability_class")
    modes = spec.get("modes") or []

    parts = [f"{label}: median {m.get('median')} {unit};"]
    stab_label = _SPECTRUM_STAB_EN.get(cls, str(cls))
    stab_hint = _SPECTRUM_STAB_HINT_EN.get(cls, "")
    parts.append(
        f"operating range (P10–P90) {m.get('p10')}–{m.get('p90')} {unit}, "
        f"stability nIQR={m.get('niqr')} — {stab_label}"
        + (f" ({stab_hint})" if stab_hint else "") + "."
    )

    if modes and len(modes) >= 2:
        parts.append(f"Detected {len(modes)} operating modes:")
        for i, mode in enumerate(modes, 1):
            parts.append(f"Mode {i}: ~{mode['center']} {unit} ({mode['share_pct']}% of time).")

    rem = m.get("outliers_removed_pct") or 0
    if rem:
        parts.append(f"Outliers removed ({rem}% of points).")
    else:
        parts.append(f"Outliers {m.get('outlier_pct')}% (beyond 3·IQR).")
    parts.append(
        f"Distribution {_SPECTRUM_NORM_EN.get(m.get('normality'), str(m.get('normality')))} "
        f"(skewness {m.get('skewness')}, kurtosis {m.get('kurtosis')})."
    )
    return " ".join(parts)


def _format_pressure_spectrum(b: dict, *, report_profile: str = "full",
                              report_lang: str = "ru") -> dict:
    """Форматирует блок kind='pressure_spectrum' для LaTeX (§3.4 / §4).

    Заголовок и Plotly-гистограммы (ps-{id}-chart-ptube / -chart-dp) добавляет
    шаблон. Здесь — таблица метрик стабильности (P_уст и ΔP на всю ширину) +
    краткое описание метода. PARITY: синхронно с _buildPressureSpectrumHtml.

    report_profile="brief": гасит финальный текст-интерпретацию спектра
    (методологический абзац), таблица метрик остаётся. См. TZ_brief_report.md §1.1a.

    report_lang: "ru" (умолчание) | "en" — период/бины, шапка и названия метрик
    таблицы из _SPECTRUM_L / _SPECTRUM_ROW_LABELS.
    """
    from backend.services.daily_report_service import _tex_escape

    SL = _SPECTRUM_L.get(report_lang, _SPECTRUM_L["ru"])
    SR = _SPECTRUM_ROW_LABELS.get(report_lang, _SPECTRUM_ROW_LABELS["ru"])

    snap = b.get("data_snapshot") or {}
    block_id = b.get("block_id") or 0
    period = snap.get("period") or {}
    sigs = snap.get("signals") or {}
    params = b.get("params") or {}
    parts = params.get("parts") or {}
    bimodal_enabled = parts.get("show_bimodal", True)  # по умолчанию включено

    pm = (sigs.get("p_tube") or {}).get("metrics") or {}
    dm = (sigs.get("dp") or {}).get("metrics") or {}
    # Стабильность: если бимодальное И включён show_bimodal — показываем "bimodal", иначе общий класс
    p_bimodal = bimodal_enabled and (sigs.get("p_tube") or {}).get("is_bimodal")
    d_bimodal = bimodal_enabled and (sigs.get("dp") or {}).get("is_bimodal")
    p_class = "bimodal" if p_bimodal else ((sigs.get("p_tube") or {}).get("stability_class") or "—")
    d_class = "bimodal" if d_bimodal else ((sigs.get("dp") or {}).get("stability_class") or "—")

    # Классификация стабильности (RU — эталон; EN — двойник для report_lang="en").
    CLASS_RU = {"stable": "стабильный", "moderate": "умеренный", "unstable": "нестабильный",
                "bimodal": "бимодальный", "degenerate": "вырожденный", "no_data": "нет данных"}
    CLASS_EN = {"stable": "stable", "moderate": "moderate", "unstable": "unstable",
                "bimodal": "bimodal", "degenerate": "degenerate", "no_data": "no data"}
    CLASS_L = CLASS_EN if report_lang == "en" else CLASS_RU
    NORM_RU = {"normal": "типичное", "near_normal": "приемлемое",
               "non_normal": "с переходными режимами"}
    NORM_EN = {"normal": "typical", "near_normal": "acceptable",
               "non_normal": "with transitional regimes"}
    NORM_L = NORM_EN if report_lang == "en" else NORM_RU

    def f(m, key, d=2):
        v = m.get(key)
        try:
            return f"{float(v):.{d}f}"
        except (TypeError, ValueError):
            return "—"

    lines: list[str] = []
    lines.append(
        SL["period_bins"]
        % (_tex_escape(str(period.get("from") or "—")), _tex_escape(str(period.get("to") or "—")),
           f(snap, "bin_width_pressure"), f(snap, "bin_width_dp"))
    )
    if snap.get("block_status") and snap.get("block_status") != "ok":
        lines.append(SL["status"] % _tex_escape(str(snap["block_status"])))
    lines.append("")

    # Таблица метрик спектра (на всю ширину). Пустая строка перед таблицей
    # ОБЯЗАТЕЛЬНА (паттерн «Адаптации»): без разрыва абзаца tabularx встаёт в один
    # абзац с подписью и «прижимается» (не на всю ширину).
    lines.append(SL["caption"])
    lines.append(r"\vspace{0.15em}")
    lines.append("")
    lines.append(r"{\footnotesize")
    lines.append(r"\begin{tabularx}{\textwidth}{|X|R{3cm}|R{3cm}|}")
    lines.append(r"\hline")
    lines.append(SL["header"])
    lines.append(r"\hline")
    rows = [
        (SR["median"], "median", 2),
        (SR["iqr"], "iqr", 3),
        (SR["niqr"], "niqr", 3),
        (SR["std"], "std", 3),
        (SR["cv_median"], "cv_median", 1),
        (SR["w90"], "w90", 3),
        (SR["skewness"], "skewness", 2),
        (SR["kurtosis"], "kurtosis", 2),
    ]
    if report_profile == "brief":
        # Сокращённый отчёт: только значимые показатели (решение заказчика) —
        # медиана, размах, асимметрия; «Распределение» и «Стабильность»
        # добавляются ниже отдельными строками и остаются всегда.
        _keep = {"median", "w90", "skewness"}
        rows = [r for r in rows if r[1] in _keep]
    for label, key, d in rows:
        lines.append(f"{label} & {f(pm, key, d)} & {f(dm, key, d)} \\\\")
        lines.append(r"\hline")
    lines.append(
        f"{SL['label_distribution']} & {_tex_escape(NORM_L.get(pm.get('normality'), '—'))} & "
        f"{_tex_escape(NORM_L.get(dm.get('normality'), '—'))} \\\\"
    )
    lines.append(r"\hline")
    # Цветовой акцент (как в HTML): стабильный—зелёный, умеренный—оранж., нестабильный—красный, бимодальный—фиолет.
    _CLASS_COLOR = {"stable": "tileGreen", "moderate": "tileOrange", "unstable": "tileRed", "bimodal": "tilePurple"}

    def _stab(cls):
        txt = _tex_escape(CLASS_L.get(cls, cls))
        col = _CLASS_COLOR.get(cls)
        return f"\\textcolor{{{col}}}{{\\textbf{{{txt}}}}}" if col else f"\\textbf{{{txt}}}"

    lines.append(
        f"\\textbf{{{SL['label_stability']}}} & {_stab(p_class)} & {_stab(d_class)} \\\\"
    )
    lines.append(r"\hline")
    lines.append(r"\end{tabularx}}")
    lines.append("")

    # Авто-описание полученных данных (по P_уст и ΔP). RU — из snapshot (заморожено
    # на момент сохранения блока); EN — реконструируется из тех же метрик (см.
    # _describe_signal_en), т.к. snapshot.description хранится только на русском.
    if report_lang == "en":
        desc_pt = _describe_signal_en(sigs.get("p_tube") or {})
        desc_dp = _describe_signal_en(sigs.get("dp") or {})
    else:
        desc_pt = (sigs.get("p_tube") or {}).get("description")
        desc_dp = (sigs.get("dp") or {}).get("description")
    if desc_pt or desc_dp:
        lines.append(r"\vspace{0.2em}")
        lines.append(SL["data_desc_title"])
        if desc_pt:
            lines.append(r"\smallskip $\bullet$~" + _tex_escape(str(desc_pt)) + r"\par")
        if desc_dp:
            lines.append(r"\smallskip $\bullet$~" + _tex_escape(str(desc_dp)) + r"\par")
        lines.append("}")
        lines.append("")

    # ── Отображение режимов работы (бимодальность) ──
    p_modes = (sigs.get("p_tube") or {}).get("modes") or []
    d_modes = (sigs.get("dp") or {}).get("modes") or []
    # Показываем только если включён show_bimodal
    if bimodal_enabled and (len(p_modes) >= 2 or len(d_modes) >= 2):
        lines.append(r"\vspace{0.3em}")
        lines.append(r"{\footnotesize")
        lines.append(r"\colorbox{blue!8}{\parbox{\dimexpr\textwidth-2\fboxsep}{")
        lines.append(SL["bimodal_banner"])

        def render_modes_tex(label: str, modes: list, unit: str) -> list:
            if len(modes) < 2:
                return []
            out = []
            out.append(SL["modes_count_tmpl"] % (_tex_escape(label), len(modes)))
            for i, m in enumerate(modes, 1):
                m_niqr = m.get("niqr")
                m_stab = m.get("stability_class", "no_data")
                m_stab_l = CLASS_L.get(m_stab, m_stab)
                m_color = _CLASS_COLOR.get(m_stab)
                stab_txt = f"\\textcolor{{{m_color}}}{{\\textbf{{{m_stab_l}}}}}" if m_color else f"\\textbf{{{m_stab_l}}}"
                out.append(
                    SL["mode_line_tmpl"] % (
                        i, str(m.get("center", "")), _tex_escape(unit),
                        str(m.get("share_pct", "")),
                        f"{m_niqr:.3f}" if m_niqr is not None else "---",
                        stab_txt,
                    )
                )
            return out

        lines.extend(render_modes_tex(SL["signal_p_tube"], p_modes, SL["unit_ata"]))
        lines.extend(render_modes_tex(SL["signal_dp"], d_modes, SL["unit_ata"]))
        lines.append(SL["bimodal_footnote"])
        lines.append(r"}}}")
        lines.append("")

    # ── Сравнение спектров (наложение) — отображаем встроенный snap.comparison ──
    # PARITY: вердикт вычислен в JS (buildPressureSpectrumComparison) при
    # сохранении блока; здесь только рендер. Графики-наложения — в Plotly-скриншоте.
    cmp = snap.get("comparison") or {}
    cmp_items = cmp.get("items") or []
    if cmp_items:
        def fc(v, d=2):
            try:
                return f"{float(v):.{d}f}"
            except (TypeError, ValueError):
                return "—"
        lines.append(r"\vspace{0.3em}")
        lines.append(SL["cmp_banner"])
        for it in cmp_items:
            lines.append(
                SL["cmp_relative_tmpl"]
                # Метка базы («Наблюдение: …») хранится в снапшоте по-русски.
                % _tex_escape(_title_en(str(it.get("label") or ""), report_lang))
            )
            lines.append(r"\vspace{0.1em}")
            lines.append(r"{\scriptsize")
            lines.append(r"\begin{tabularx}{\textwidth}{|X|>{\centering\arraybackslash}X|>{\centering\arraybackslash}X|>{\centering\arraybackslash}X|}")
            lines.append(r"\hline")
            lines.append(
                _L(r"\textbf{Сигнал} & \textbf{Медиана (оп.$\to$тек.)} & "
                   r"\textbf{nIQR (оп.$\to$тек.)} & \textbf{Режим} \\", report_lang)
            )
            lines.append(r"\hline")
            for s in it.get("signals") or []:
                # Если бимодальность включена И сигнал бимодальный — показываем "бимодальный"
                ov_key = "bimodal" if (bimodal_enabled and s.get("ov_bimodal")) else s.get("ov_class")
                base_key = "bimodal" if (bimodal_enabled and s.get("base_bimodal")) else s.get("base_class")
                oc = CLASS_L.get(ov_key, ov_key or "—")
                bc = CLASS_L.get(base_key, base_key or "—")
                # label приходит из снапшота (RU, вычислен в JS при сохранении) —
                # переводим по известной паре "P устьевое" / "ΔP" через тот же словарь,
                # что и в bimodal-блоке выше (_SPECTRUM_SIGNAL_LABEL_EN).
                s_label = _SPECTRUM_SIGNAL_LABEL_EN.get(s.get("label") or "", s.get("label") or "") \
                    if report_lang == "en" else (s.get("label") or "")
                lines.append(
                    "%s & %s $\\to$ %s & %s $\\to$ %s & %s $\\to$ %s \\\\" % (
                        _tex_escape(str(s_label)),
                        fc(s.get("ov_median")), fc(s.get("base_median")),
                        fc(s.get("ov_niqr"), 3), fc(s.get("base_niqr"), 3),
                        _tex_escape(str(oc)), _tex_escape(str(bc)),
                    )
                )
                lines.append(r"\hline")
            lines.append(r"\end{tabularx}}")
            for s in it.get("signals") or []:
                v = s.get("verdict")
                if v:
                    # Вердикт вычислен в JS и заморожен по-русски — для EN
                    # переводим по шаблонам (см. _spec_verdict_to_en).
                    v_txt = str(v)
                    if report_lang == "en":
                        v_txt = _spec_verdict_to_en(v_txt)
                    lines.append(r"\smallskip $\bullet$~" + _tex_escape(v_txt) + r"\par")
        lines.append("}")
        lines.append("")

    # Описание метода (нейтральные формулировки — без «хорошо/плохо», акцент на сравнении)
    # brief: текст-интерпретация гасится, таблица метрик остаётся.
    if report_profile != "brief":
        lines.append(r"\vspace{0.2em}")
        lines.append(SL["method_desc"])

    return {
        "block_id": block_id,
        "kind": "pressure_spectrum",
        "title": _tex_escape(str(b.get("title") or snap.get("label") or "Спектр распределения давления")),
        "latex_content": "\n".join(lines),
        # Признак «уже отформатирован» для _maybe_format_adapt_block в роутере —
        # иначе блок переформатируется _format_adaptation_block (не знает этот kind)
        # и latex_content (таблица/описание/сравнение) теряется, остаются только графики.
        "has_data": True,
    }


def _format_param_correlation(b: dict) -> dict:
    """Форматирует блок kind='param_correlation' для LaTeX (§3.4 / §4).

    Заголовок и Plotly-график (pc-{id}-chart) добавляет шаблон. Здесь —
    параметры регрессии + описание метода. PARITY с _buildParamCorrelationHtml.
    """
    from backend.services.daily_report_service import _tex_escape

    snap = b.get("data_snapshot") or {}
    block_id = b.get("block_id") or 0
    period = snap.get("period") or {}
    xs = snap.get("x") or {}
    ys = snap.get("y") or {}
    r = snap.get("regression") or {}

    def f(v, d=3):
        try:
            return f"{float(v):.{d}f}"
        except (TypeError, ValueError):
            return "—"

    r2 = r.get("r2")
    strength = "—"
    try:
        r2f = float(r2)
        strength = "сильная" if r2f >= 0.7 else ("умеренная" if r2f >= 0.4 else "слабая")
    except (TypeError, ValueError):
        pass
    try:
        slope = float(r.get("slope"))
        trend = "прямая" if slope > 0 else ("обратная" if slope < 0 else "нет")
    except (TypeError, ValueError):
        trend = "—"

    lines: list[str] = []
    lines.append(
        r"{\footnotesize \textbf{Период:} %s~--~%s.\quad \textbf{Зависимость:} %s $\to$ %s. \textbf{Точек:} %s.}"
        % (_tex_escape(str(period.get("from") or "—")), _tex_escape(str(period.get("to") or "—")),
           _tex_escape(str(xs.get("label") or "X")), _tex_escape(str(ys.get("label") or "Y")),
           snap.get("n_points") or 0)
    )
    if snap.get("block_status") and snap.get("block_status") != "ok":
        lines.append(r"\par {\footnotesize\itshape Статус данных: %s.}" % _tex_escape(str(snap["block_status"])))
    lines.append("")
    lines.append(r"{\scriptsize \textbf{Табл.} Параметры линейной регрессии.}")
    lines.append(r"\vspace{0.15em}")
    lines.append(r"{\footnotesize")
    lines.append(r"\begin{tabularx}{\textwidth}{|X|R{4cm}|}")
    lines.append(r"\hline")
    lines.append(f"Наклон (slope) & {f(r.get('slope'), 4)} \\\\")
    lines.append(r"\hline")
    lines.append(f"Свободный член (intercept) & {f(r.get('intercept'), 3)} \\\\")
    lines.append(r"\hline")
    lines.append(f"\\textbf{{$R^2$ (сила связи)}} & \\textbf{{{f(r2, 3)} --- {_tex_escape(strength)}}} \\\\")
    lines.append(r"\hline")
    lines.append(f"Характер зависимости & {_tex_escape(trend)} \\\\")
    lines.append(r"\hline")
    lines.append(r"\end{tabularx}}")
    lines.append("")
    lines.append(
        r"{\footnotesize\itshape Каждая точка --- минутный замер (%s по горизонтали, %s по вертикали). "
        r"Линия --- регрессия (МНК): наклон показывает, насколько Y растёт с ростом X, $R^2$ --- тесноту "
        r"связи. Для $\Delta P\to Q$ положительный наклон подтверждает: больше перепад --- выше дебит. "
        r"Сдвиг линии между этапами вверх/круче --- улучшение режима.}"
        % (_tex_escape(str(xs.get("label") or "X")), _tex_escape(str(ys.get("label") or "Y")))
    )

    return {
        "block_id": block_id,
        "kind": "param_correlation",
        "title": _tex_escape(str(b.get("title") or snap.get("label") or "Зависимость параметров")),
        "latex_content": "\n".join(lines),
        # См. комментарий в _format_pressure_spectrum: без has_data роутер
        # переформатирует блок и теряет latex_content.
        "has_data": True,
    }


def _format_baseline_tile(
    db: Session, well_id: int, source: str,
    *, render_charts: bool = True,
) -> dict | None:
    """Готовит плитку утверждённого baseline для PDF (B1/B2/Адаптация).

    Возвращает None, если для скважины нет утверждённого baseline данного
    источника. Иначе — dict с готовым контентом плитки:
      • заголовок, период, дни, описание для PDF (`notes`)
      • 5 «карточек» метрик: Q общий / Q рабочий / ΔP / P уст-шл / простой
        (каждая — пара ср./мед.)
      • при render_charts: 3 PNG (давления / ΔP / Q) через тот же
        compute_full_flow, что страница скважины.

    Параметр `source`:
      * 'observation' → B2 (наши данные UniTool за этап наблюдения)
      * 'customer'    → B1 (данные заказчика UzKorGaz)
    """
    from backend.services.daily_report_service import _tex_escape
    from backend.models.customer_baseline import CustomerBaseline

    bl = (
        db.query(CustomerBaseline)
        .filter(CustomerBaseline.well_id == well_id,
                CustomerBaseline.source == source,
                CustomerBaseline.is_pinned.is_(True))
        .order_by(CustomerBaseline.id.desc())
        .first()
    )
    if not bl:
        return None

    sd_min = bl.shutdown_min_total or 0
    sd_h   = (sd_min / 60.0) if sd_min else 0.0
    sd_days = bl.shutdown_days_count

    tile = {
        "id":          bl.id,
        "name":        _tex_escape(bl.name or ""),
        "source":      source,
        "period_from": bl.period_from.isoformat() if bl.period_from else "",
        "period_to":   bl.period_to.isoformat()   if bl.period_to   else "",
        "days":        bl.days_count or 0,
        "notes":       _tex_escape((bl.notes or "").strip()),
        # 5 карточек метрик ─────────────────────────────
        "q_total_avg_fmt":      _fmt_num(bl.q_total_avg,    2),
        "q_total_median_fmt":   _fmt_num(bl.q_total_median, 2),
        "q_working_avg_fmt":    _fmt_num(bl.q_working_avg,    2),
        "q_working_median_fmt": _fmt_num(bl.q_working_median, 2),
        "dp_avg_fmt":           _fmt_num(bl.dp_avg,    2),
        "dp_median_fmt":        _fmt_num(bl.dp_median, 2),
        "p_wellhead_median_fmt":_fmt_num(bl.p_wellhead_median, 2),
        "p_flowline_median_fmt":_fmt_num(bl.p_flowline_median, 2),
        "shutdown_min_total":   int(sd_min) if sd_min else 0,
        "shutdown_hours_fmt":   _fmt_num(sd_h, 1),
        "shutdown_days":        sd_days or 0,
    }

    # ── 3 PNG-графика (только для UniTool/B2/Адаптация — у заказчика B1
    # источник суточный, графики иначе строятся; их пока пропускаем) ──
    tile["chart_pressures"] = None
    tile["chart_dp"]        = None
    tile["chart_flow"]      = None
    if render_charts and source != "customer":
        try:
            from backend.services.block_chart_renderer import (
                render_baseline_tile_charts,
            )
            from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
            _ensure_dirs()
            prefix = (TEMP_DIR / f"tile_{source}_{well_id}_{bl.id}").resolve()
            paths = render_baseline_tile_charts(
                well_id, bl.period_from, bl.period_to, prefix,
            )
            tile["chart_pressures"] = paths.get("pressures")
            tile["chart_dp"]        = paths.get("dp")
            tile["chart_flow"]      = paths.get("flow")
        except Exception:
            log.exception("baseline tile charts failed for well %s", well_id)

    return tile


# Дефолтный текст блока «Рекомендации (ТПАВ)» для анализа нестабильности.
# ЗЕРКАЛО: backend/static/js/chapter_render.js (STABILITY_RECOMMENDATION_DEFAULT) и
# backend/templates/customer_daily.html (префилл textarea). Менять — во всех трёх.
STABILITY_RECOMMENDATION_DEFAULT_EN = (
    "Based on the assessment of the instability criteria, the well is recommended for "
    "monitoring in order to determine the feasibility of optimisation works.\n"
    "To do so it is necessary to:\n"
    "1. Install an SMOD monitoring system recording wellhead parameters — wellhead "
    "(tubing) pressure and line pressure downstream of the choke (flowline).\n"
    "2. Perform a detailed analysis and comparison of the data obtained: assess the key "
    "flow-rate parameters taking into account the actual operating time of the well.\n"
    "3. Based on the comparison of actual data, take a final decision on the feasibility "
    "of adaptation works using surfactant technology for this well."
)


STABILITY_RECOMMENDATION_DEFAULT = (
    "По результатам оценки критериев нестабильности скважина рекомендуется к постановке "
    "на наблюдение для сбора фактических данных о режимах работы.\n\n"
    "Для этого необходимо:\n"
    "1. Установить систему мониторинга SMOD с фиксацией устьевых параметров — давления "
    "на устье (трубного) и давления в линии за штуцером (линейного).\n"
    "2. Выполнить детальный анализ и сопоставление полученных данных: оценить ключевые "
    "параметры дебита с учётом фактического рабочего времени скважины.\n"
    "3. На основании сопоставления фактических данных принять окончательное решение о "
    "целесообразности проведения работ по адаптации технологии применения ТПАВ для "
    "данной скважины."
)


def _format_stability_block(b: dict, report_lang: str = "ru") -> dict:
    """Готовит блок kind='stability_rose' под LaTeX. Графики — через Plotly
    (plotly_png_service снимает диви prev-{id}-strose / -strosebar), matplotlib
    НЕ используется. Снимок: см. stability_rose_service.compute_stability_rose.
    """
    from backend.services.daily_report_service import _tex_escape
    snap = b.get("data_snapshot") or {}
    p = b.get("params") or {}
    block_id = b.get("block_id") or "x"

    AX = ("trend", "rough", "cyc", "dp", "uplift", "freq", "purge")
    # Подписи и описания в снапшоте заморожены по-русски; для EN берём зеркала
    # из stability_rose_service по тем же 7 ключам осей (пересчёта данных нет).
    labels = snap.get("labels") or {}
    if report_lang == "en":
        try:
            from backend.services import stability_rose_service as _srs
            labels = _srs.labels("en")
        except Exception:
            log.exception("stability labels(en) failed")
    petals = snap.get("petals") or {}
    weights = snap.get("weights") or {}
    contrib = snap.get("contributions") or {}

    metric_rows = []
    for k in AX:
        v = petals.get(k)
        if report_lang == "en":
            zone = ("no data" if v is None
                    else "calm" if v < 33 else "attention" if v < 66 else "alarm")
        else:
            zone = ("нет данных" if v is None
                    else "спокоен" if v < 33 else "внимание" if v < 66 else "тревога")
        metric_rows.append({
            "label":      _tex_escape(str(labels.get(k, k))),
            "value_fmt":  "—" if v is None else f"{float(v):.0f}",
            "weight_fmt": f"{float(weights.get(k) or 0.0):.2f}",
            "actual_fmt": f"{float(contrib.get(k) or 0.0):.1f}",
            "zone":       _tex_escape(zone),
        })

    _parts_in = dict(b.get("parts") or p.get("parts") or {})
    _DEF = ("method", "prefix_note", "rose_chart", "contributions_chart", "metrics_table",
            "descriptions", "description", "recommendation", "suffix_note")
    parts = {k: (bool(_parts_in.get(k)) if k in _parts_in else True) for k in _DEF}
    _pre = str(p.get("prefix_note") or b.get("prefix_note") or "").strip()
    _suf = str(p.get("suffix_note") or b.get("suffix_note") or "").strip()

    # Рекомендации (ТПАВ): редактируемый текст (params.recommendation), при пустом —
    # дефолт. Только для режима нестабильности (кандидат), не для оценки ПАВ.
    # Parity с chapter_render.js (recHtml в ветке stability_rose).
    _rec_default = (STABILITY_RECOMMENDATION_DEFAULT_EN if report_lang == "en"
                    else STABILITY_RECOMMENDATION_DEFAULT)
    _rec_raw = str(p.get("recommendation") or "").strip() or _rec_default
    if snap.get("analysis_mode") == "effectiveness":
        recommendation_tex = ""
    else:
        recommendation_tex = r"\par ".join(
            r" \\ ".join(_tex_escape(ln) for ln in para.split("\n") if ln.strip())
            for para in _rec_raw.split("\n\n") if para.strip()
        )

    level = snap.get("level") or "stable"
    level_label = {"candidate": "КАНДИДАТ на проверку",
                   "watch": "Наблюдать", "stable": "Стабильный режим"}.get(level, level)
    w = snap.get("windows") or {}

    # Пер-параметрные пояснения (parity с HTML descrHtml в chapter_render.js).
    descr = snap.get("descriptions") or {}
    if report_lang == "en":
        try:
            from backend.services import stability_rose_service as _srs
            descr = {k: v for k, v in _srs.descriptions("en").items() if descr.get(k)}
        except Exception:
            log.exception("stability descriptions(en) failed")
    descr_rows = [
        {"label": _tex_escape(str(labels.get(k, k))), "text": _tex_escape(str(descr.get(k) or ""))}
        for k in AX if descr.get(k)
    ]

    # Переходной/вводный блок «Назначение и метод» (parity с methodHtml в HTML).
    _en = (report_lang == "en")
    _src_lbl = (("LoRa (minute)" if _en else "LoRa (минутные)") if snap.get("source") == "lora"
                else ("UzKorGaz (daily)" if _en else "УзКорГаз (суточные)"))
    _wt = int(w.get("trend_days") or 30)
    _wd = int(w.get("downtime_days") or 90)
    if _en:
        method_note_tex = (
            r"\textbf{Purpose and method.} To analyse the stability of well operation and "
            r"to assess a candidate for optimisation works using \textbf{surfactants}, "
            r"the \textbf{" + _tex_escape(_src_lbl) + r"} data on daily flow rates as of "
            r"\textbf{" + _tex_escape(str(snap.get("anchor") or "---")) + r"} were analysed. "
            r"The method is based on detecting signs of unstable well operation (accumulation "
            r"and periodic unloading of liquid) over fixed observation windows: flow-rate and "
            r"pressure dynamics --- \textbf{" + str(_wt) + r"}~days, downtime and blowdowns "
            r"--- \textbf{" + str(_wd) + r"}~days, flow-rate response after a shutdown --- "
            r"the entire available history. The windows are fixed deliberately, so that the "
            r"result is reproducible and comparable across wells and dates. For each of the 7 "
            r"parameters the deviation from a stable regime is calculated (0 --- calm, 100 --- "
            r"maximum instability); their weighted sum gives the instability index "
            r"\textbf{I} (0--100), and \textbf{L*} is the number of days of stable operation "
            r"up to the specified date. The more red petals point outwards, the higher the "
            r"probability that the well is a candidate for water encroachment and surfactant "
            r"treatment."
        )
    else:
        method_note_tex = (
            r"\textbf{Назначение и метод.} Для анализа стабильности работы скважины и оценки "
            r"кандидата на проведение работ по оптимизации с применением \textbf{ТПАВ} "
            r"проводился анализ данных \textbf{" + _tex_escape(_src_lbl) + r"} по суточным "
            r"дебитам на дату \textbf{" + _tex_escape(str(snap.get("anchor") or "—")) + r"}. "
            r"Метод основан на выявлении признаков нестабильной работы скважины (накопление и "
            r"периодический вынос жидкости) по фиксированным окнам наблюдения: динамика дебита "
            r"и давлений --- \textbf{" + str(_wt) + r"}~сут, простои и продувки --- \textbf{"
            + str(_wd) + r"}~сут, отклик дебита после остановки --- вся доступная история. "
            r"Окна фиксированы намеренно --- чтобы результат был воспроизводим и сравним между "
            r"скважинами и датами. По каждому из 7 параметров рассчитывается отклонение от "
            r"стабильного режима (0 --- спокоен, 100 --- максимум нестабильности); их "
            r"взвешенная сумма даёт индекс нестабильности \textbf{I} (0--100), а \textbf{L*} "
            r"--- число суток устойчивой работы к указанной дате. Чем больше красных лепестков "
            r"наружу --- тем выше вероятность, что скважина является кандидатом на обводнение "
            r"и обработку ТПАВ."
        )

    return {
        "block_id":        b.get("block_id"),
        "title":           _tex_escape(_title_en(str(b.get("title") or ""), report_lang)),
        "comment":         _tex_escape(str(b.get("comment") or "")),
        "well_number":     _tex_escape(str(snap.get("well_number") or "")),
        "anchor":          _tex_escape(str(snap.get("anchor") or "")),
        "source_label":    _tex_escape(_src_lbl),
        "index_I_fmt":     f"{float(snap.get('index_I') or 0.0):.1f}",
        "L_star":          int(snap.get("L_star") or 0),
        "level_label":     _tex_escape(_L(str(level_label), report_lang)),
        "choke_mm_fmt":    (f"{float(snap.get('choke_mm')):.1f}"
                            if snap.get("choke_mm") is not None else "—"),
        "win_trend":       int(w.get("trend_days") or 30),
        "win_downtime":    int(w.get("downtime_days") or 90),
        "verdict":         _tex_escape(str(snap.get("verdict") or "")),
        "metric_rows":     metric_rows,
        "plotly_rose_id":  f"prev-{block_id}-strose",
        "plotly_bar_id":   f"prev-{block_id}-strosebar",
        "has_data":        bool(snap.get("ok")),
        "parts":           parts,
        "method_note_tex": method_note_tex,
        "descr_rows":      descr_rows,
        "recommendation_tex": recommendation_tex,
        "prefix_note_tex": _tex_escape(_pre) if _pre else "",
        "suffix_note_tex": _tex_escape(_suf) if _suf else "",
    }


def _format_works_block(b: dict) -> dict:
    """Форматирует блок kind='works_analysis' для LaTeX (глава «Стабильность в период работ»).

    Зеркалит HTML-ветку `if (b.kind === 'works_analysis')` в chapter_render.js (строки 4860-5103).
    Графиков нет — только таблицы и текст из data_snapshot.

    Структура снимка: params{work_type,work_from,work_to,...}, windows{before,during,after},
    metrics_by_window, delta_after_vs_before, flags, confidence, dp_external_factor,
    descriptions (заморожены), percentile_ranks, comparison_periods{week_ref,month_ref},
    score_after, score_during, verdict_after, verdict_during, weight_profile, excluded_metrics.
    """
    from backend.services.daily_report_service import _tex_escape

    snap = b.get("data_snapshot") or {}
    p    = b.get("params") or {}

    _WT_LABELS = {
        "tpav": "ТПАВ", "grp": "ГРП", "choke": "смена штуцера",
        "cleaning": "чистка", "custom": "произвольные",
    }
    work_type = p.get("work_type") or (snap.get("params") or {}).get("work_type") or ""
    work_type_label = _WT_LABELS.get(work_type, work_type or "—")

    wins     = snap.get("windows") or {}
    mets     = snap.get("metrics_by_window") or {}
    delta    = snap.get("delta_after_vs_before") or {}
    flags    = snap.get("flags") or {}
    conf     = snap.get("confidence") or {}
    dpext    = snap.get("dp_external_factor") or {}
    descr    = snap.get("descriptions") or {}
    comp_per = snap.get("comparison_periods") or {}
    pct_rnk  = snap.get("percentile_ranks") or {}
    excl     = snap.get("excluded_metrics") or []

    def _fmtv(v, dec=2):
        if v is None:
            return "—"
        try:
            return f"{float(v):.{dec}f}"
        except (TypeError, ValueError):
            return "—"

    # Шапки окон (период + n_work/n_actual + confidence note)
    def _win_info(w):
        wd = wins.get(w) or {}
        m  = mets.get(w) or {}
        c  = conf.get(w)
        conf_note = (
            "ориент. (мало данных)" if c == "insufficient"
            else ("нет данных" if c == "no_data" else "")
        )
        n_work   = m.get("n_work")
        n_actual = m.get("n_actual")
        n_label  = (f"{n_work}/{n_actual} р./к.~дн." if (n_work is not None and n_actual is not None) else "")
        return {
            "from":      _tex_escape(str(wd.get("from") or "—")),
            "to":        _tex_escape(str(wd.get("to")   or "—")),
            "n_label":   _tex_escape(n_label),
            "conf_note": _tex_escape(conf_note),
        }

    window_info = {
        "before": _win_info("before"),
        "during": _win_info("during"),
        "after":  _win_info("after"),
    }

    # Строки таблицы метрик (порядок = HTML)
    # is_pos: True = ↑ хорошо (Q, ΔP); False = ↓ хорошо (вбросы, простои, продувки)
    METRIC_DEFS = [
        ("q_median",          "Дебит Q, тыс.м³/сут",      2, True),
        ("dp_median",         "ΔP, кгс/см²",              2, True),
        ("inj_freq",          "Частота вбросов, шт/сут",  3, False),
        ("downtime_fraction", "Простои, доля",             3, False),
        ("purge_count",       "Продувки, кол-во",          0, False),
    ]
    if flags.get("purge_split_available"):
        METRIC_DEFS.extend([
            ("purge_total_min",    "Время продувки, мин",         0, None),
            ("purge_self_min",     "в т.ч. сама продувка, мин",   0, None),
            ("purge_recovery_min", "в т.ч. набор давления, мин",  0, None),
        ])

    metric_rows = []
    for key, label, dec, is_pos in METRIC_DEFS:
        vB = (mets.get("before") or {}).get(key)
        vD = (mets.get("during") or {}).get(key)
        vA = (mets.get("after")  or {}).get(key)
        dv = delta.get(key) if is_pos is not None else None

        if dv is None:
            delta_str  = "—"
            delta_good = None
        else:
            try:
                dv_f = float(dv)
            except (TypeError, ValueError):
                dv_f = None
            if dv_f is None:
                delta_str  = "—"
                delta_good = None
            else:
                if abs(dv_f) < 1e-10:
                    # Нулевая дельта — нейтральный (серый), как в HTML
                    delta_str  = f"{dv_f:.{dec}f}"
                    delta_good = None
                else:
                    sign       = "+" if dv_f > 0 else ""
                    delta_str  = f"{sign}{dv_f:.{dec}f}"
                    delta_good = (dv_f > 0) == is_pos  # True=зелёный, False=красный

        metric_rows.append({
            "label":       _tex_escape(label),
            "before_fmt":  _fmtv(vB, dec),
            "during_fmt":  _fmtv(vD, dec),
            "after_fmt":   _fmtv(vA, dec),
            "delta_fmt":   _tex_escape(delta_str),
            "delta_good":  delta_good,
        })

    # Балл и цвет (пороги = HTML)
    score_after = snap.get("score_after")
    if score_after is None:
        score_color = "neutral"
    elif score_after >= 70:
        score_color = "good"
    elif score_after >= 55:
        score_color = "ok"
    elif score_after >= 45:
        score_color = "neutral"
    elif score_after >= 30:
        score_color = "warn"
    else:
        score_color = "bad"

    # Внешний фактор ΔP
    ext_frac = dpext.get("external_fraction")
    try:
        ext_pct_fmt = str(int(float(ext_frac) * 100)) if ext_frac is not None else "—"
    except (TypeError, ValueError):
        ext_pct_fmt = "—"

    # Исключённые метрики — через запятую, _tex_escaped
    excl_tex = _tex_escape(", ".join(str(e) for e in excl)) if excl else ""

    # Описания из снимка (заморожены, не переписывать)
    _DESCR_LABELS = {
        "q_median": "Дебит Q",
        "dp_median": "ΔP",
        "downtime": "Простои",
        "inj_freq": "Вбросы",
    }
    descr_rows = [
        {
            "label": _tex_escape(_DESCR_LABELS.get(k, k)),
            "text":  _tex_escape(str(v)),
        }
        for k, v in descr.items() if v
    ]

    # Перцентильные ранги
    pct_avail = snap.get("percentile_rank_available")
    pct_q  = pct_rnk.get("q_median_after")
    pct_dp = pct_rnk.get("dp_median_after")
    n_q    = pct_rnk.get("n_q_windows")
    n_dp   = pct_rnk.get("n_dp_windows")

    # Справочный контекст (week_ref/month_ref)
    comparison_rows = []
    for ref_key, ref_label in [("week_ref", "Неделя до"), ("month_ref", "Месяц до")]:
        ref = comp_per.get(ref_key)
        if ref:
            m = ref.get("metrics") or {}
            comparison_rows.append({
                "label":        _tex_escape(ref_label),
                "period_dates": _tex_escape(
                    f"{ref.get('from', '—')} --- {ref.get('to', '—')}"
                ),
                "q_fmt":        _fmtv(m.get("q_median"), 2),
                "dp_fmt":       _fmtv(m.get("dp_median"), 2),
                "downtime_fmt": _fmtv(m.get("downtime_fraction"), 3),
                "purge_fmt":    _fmtv(m.get("purge_count"), 0),
            })

    weight_profile = snap.get("weight_profile") or p.get("weight_profile") or "—"
    work_from = p.get("work_from") or (snap.get("params") or {}).get("work_from") or "—"
    work_to   = p.get("work_to")   or (snap.get("params") or {}).get("work_to")   or "—"

    return {
        "block_id":            b.get("block_id"),
        "title":               _tex_escape(str(b.get("title") or "")),
        "comment":             _tex_escape(str(b.get("comment") or "")),
        # Шапка
        "work_type_label":     _tex_escape(work_type_label),
        "work_from":           _tex_escape(str(work_from)),
        "work_to":             _tex_escape(str(work_to)),
        "choke_mm_fmt":        (f"{float(snap.get('choke_mm')):.1f}"
                                if snap.get("choke_mm") is not None else "—"),
        "weight_profile":      _tex_escape(str(weight_profile)),
        # Таблица окон
        "windows":             window_info,
        "metric_rows":         metric_rows,
        # Балл и вердикт
        "score_after_fmt":     _fmtv(score_after, 1) if score_after is not None else "—",
        "score_color":         score_color,
        "score_reliable":      snap.get("score_after_reliable", True),
        "verdict_after":       _tex_escape(str(snap.get("verdict_after") or "—")),
        "score_during_fmt":    _fmtv(snap.get("score_during"), 1) if snap.get("score_during") is not None else "—",
        "score_during_reliable": snap.get("score_during_reliable", True),
        "verdict_during":      _tex_escape(str(snap.get("verdict_during") or "—")),
        # Флаги
        "flag_dp_external":    bool(flags.get("dp_decline_external")),
        "ext_pct_fmt":         ext_pct_fmt,
        "flag_choke_changed":  bool(flags.get("choke_changed_during")),
        "excl_tex":            excl_tex,
        # Описания (только из снимка)
        "descr_rows":          descr_rows,
        # Перцентили
        "pct_avail":           pct_avail,
        "pct_q_fmt":           _fmtv(pct_q, 0) if pct_q is not None else "—",
        "pct_dp_fmt":          _fmtv(pct_dp, 0) if pct_dp is not None else "—",
        "n_q_windows":         int(n_q) if n_q is not None else "—",
        "n_dp_windows":        int(n_dp) if n_dp is not None else "—",
        # Справочный контекст
        "comparison_rows":     comparison_rows,
    }


def _format_rose_block(
    b: dict, *, render_charts: bool = True,
    chart_dir: Path | None = None,
) -> dict:
    """Готовит блок kind='criteria_rose' под LaTeX.

    Снапшот формата (см. backend/services/customer_rose_service.compute_rose):
        { ok, well_number, period_from, period_to, period_days,
          mode, weights_raw, weights, current_raw, history_median_raw,
          history{choke_mm, windows_count, ...}, ranks, contributions,
          score, weak_data, warnings, labels, labels_short, units }

    При render_charts=True — рендерит 2 PNG: розу и бар-чарт «вклад в балл».
    """
    from backend.services.daily_report_service import _tex_escape
    snap = b.get("data_snapshot") or {}
    p = b.get("params") or {}

    chart_rose_path = None
    chart_contrib_path = None
    if render_charts and snap.get("ok"):
        try:
            from backend.services.rose_chart_renderer import (
                render_rose_chart_png, render_contributions_chart_png,
            )
            from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
            block_id = b.get("block_id") or "x"
            if chart_dir is not None:
                chart_dir.mkdir(parents=True, exist_ok=True)
                rose_path = (chart_dir / f"rose_block_{block_id}.png").resolve()
                bar_path = (chart_dir / f"rose_bar_block_{block_id}.png").resolve()
            else:
                _ensure_dirs()
                rose_path = (TEMP_DIR / f"rose_block_{block_id}.png").resolve()
                bar_path = (TEMP_DIR / f"rose_bar_block_{block_id}.png").resolve()
            r1 = render_rose_chart_png(snap, rose_path)
            r2 = render_contributions_chart_png(snap, bar_path)
            chart_rose_path = str(r1) if r1 else None
            chart_contrib_path = str(r2) if r2 else None
        except Exception:
            log.exception("rose chart render failed for block %s", b.get("block_id"))

    # Сводная таблица 6 критериев — для LaTeX
    keys = ("decline", "p_wh_down", "p_wh_cv", "p_fl_up", "shutdown", "freq")
    labels = snap.get("labels") or {}
    units = snap.get("units") or {}
    current_raw = snap.get("current_raw") or {}
    history_med = snap.get("history_median_raw") or {}
    ranks = snap.get("ranks") or {}
    contrib = snap.get("contributions") or {}

    def _fmt_raw(v):
        if v is None:
            return "—"
        try:
            f = float(v)
        except (TypeError, ValueError):
            return "—"
        av = abs(f)
        if av >= 100:
            return f"{f:.1f}"
        if av >= 1:
            return f"{f:.2f}"
        if av >= 0.01:
            return f"{f:.3f}"
        return f"{f:.4f}"

    metric_rows = []
    for k in keys:
        rk = ranks.get(k)
        c = contrib.get(k) or {}
        # Зона: «лучше / норма / хуже / риск / нет данных»
        if rk is None:
            zone = "нет данных"
        elif rk > 75:
            zone = "риск (>75)"
        elif rk > 50:
            zone = "хуже нормы"
        elif rk < 50:
            zone = "лучше нормы"
        else:
            zone = "норма"
        metric_rows.append({
            "label":         _tex_escape(str(labels.get(k, k))),
            "current_fmt":   _fmt_raw(current_raw.get(k)),
            "history_fmt":   _fmt_raw(history_med.get(k)),
            "unit":          _tex_escape(str(units.get(k, ""))),
            "rank_fmt":      "—" if rk is None else f"{float(rk):.0f}",
            "weight_fmt":    f"{float(c.get('weight') or 0.0):.2f}",
            "actual_fmt":    f"{float(c.get('actual') or 0.0):.2f}",
            "zone":          _tex_escape(zone),
        })

    _parts_in = dict(b.get("parts") or p.get("parts") or {})
    _DEFAULT_ROSE_PARTS = (
        "prefix_note", "rose_chart", "contributions_chart", "metrics_table",
        "warnings", "description", "suffix_note",
    )
    parts = {k: (bool(_parts_in.get(k)) if k in _parts_in else True)
             for k in _DEFAULT_ROSE_PARTS}
    _pre = str(p.get("prefix_note") or b.get("prefix_note") or "").strip()
    _suf = str(p.get("suffix_note") or b.get("suffix_note") or "").strip()

    history = snap.get("history") or {}
    mode = str(snap.get("mode") or p.get("mode") or "balanced")
    mode_label = {
        "balanced": "сбалансированный",
        "liquid": "жидкость/обводнение",
        "gsp": "газ-сепаратор/шлейф",
        "purge_cycles": "продувочные циклы",
        "custom": "пользовательские веса",
    }.get(mode, mode)

    return {
        "block_id":           b.get("block_id"),
        "title":              _tex_escape(str(b.get("title") or "")),
        "comment":            _tex_escape(str(b.get("comment") or "")),
        "well_number":        _tex_escape(str(snap.get("well_number") or "")),
        "period_from":        _tex_escape(str(snap.get("period_from") or "")),
        "period_to":          _tex_escape(str(snap.get("period_to") or "")),
        "period_days":        int(snap.get("period_days") or 0),
        "mode":               _tex_escape(mode),
        "mode_label":         _tex_escape(mode_label),
        "score_fmt":          f"{float(snap.get('score') or 0.0):.1f}",
        "score_value":        float(snap.get("score") or 0.0),
        "weak_data":          bool(snap.get("weak_data")),
        "choke_mm_fmt":       (
            f"{float(history.get('choke_mm')):.1f}"
            if history.get("choke_mm") is not None else "—"
        ),
        "history_windows":    int(history.get("windows_count") or 0),
        "history_from":       _tex_escape(str(history.get("history_from") or "")),
        "history_to":         _tex_escape(str(history.get("history_to") or "")),
        "warnings":           [_tex_escape(str(w)) for w in (snap.get("warnings") or [])],
        "metric_rows":        metric_rows,
        "chart_rose_path":    chart_rose_path,
        "chart_contrib_path": chart_contrib_path,
        "has_data":           bool(snap.get("ok")),
        "parts":              parts,
        "prefix_note":        _pre,
        "suffix_note":        _suf,
        "prefix_note_tex":    _tex_escape(_pre) if _pre else "",
        "suffix_note_tex":    _tex_escape(_suf) if _suf else "",
    }


# ═══════════════════════════════════════════════════════════════════
#  _format_extended_metrics — форматирование расширенных метрик для LaTeX
# ═══════════════════════════════════════════════════════════════════
def _format_extended_metrics(em: dict | None, report_lang: str = "ru") -> dict:
    """Форматирует extended_metrics из snapshot для LaTeX-шаблона.

    Все числовые значения форматируются в строки, текст проходит _tex_escape.
    Если em пустой или None — возвращает пустой dict (шаблон проверит наличие).
    """
    if not em:
        return {}

    from backend.services.daily_report_service import _tex_escape

    ps = em.get("period_summary") or {}
    md = em.get("mode_distribution") or {}
    tm = em.get("transition_matrix") or {}
    ts = em.get("top_segments") or []
    concl = em.get("conclusion_text") or ""
    # Заключение заморожено в снапшоте по-русски. Для EN пересобираем ЕГО ЖЕ
    # из тех же замороженных метрик (пересчёта из сырых данных нет).
    if report_lang == "en" and concl:
        try:
            from backend.services.segment_analysis_module import _generate_conclusion
            _c_en = _generate_conclusion(
                str(em.get("well") or ""), em.get("date_from"), em.get("date_to"),
                em, int((em.get("mode_distribution") or {}).get("segments_count")
                        or em.get("segments_count") or 0),
                lang="en")
            if _c_en:
                concl = _c_en
        except Exception:
            log.exception("segment conclusion(en) failed")

    # Stability Score цвет → LaTeX color name
    color_map = {
        "#22c55e": "green!60!black",   # устойчивый
        "#eab308": "orange!80!black",  # умеренный
        "#f97316": "orange",           # нестабильный
        "#ef4444": "red!80!black",     # критический
    }
    stability_color = color_map.get(ps.get("stability_color", ""), "black")

    # Интерпретация тренда → стрелка LaTeX
    trend_arrow = {
        "рост": r"$\nearrow$",
        "стабильный": r"$\rightarrow$",
        "деградация": r"$\searrow$",
    }.get(ps.get("trend_interpretation", ""), "")

    # Mode distribution для таблицы
    def _pct(v):
        if v is None:
            return "—"
        return f"{float(v):.0f}"

    mode_rows = [
        {
            "type_tex": r"$\nearrow$ " + _L("Рост", report_lang),
            "days": str(md.get("rise_days", 0)),
            "pct": _pct(md.get("rise_pct")),
            "count": str(md.get("rise_count", 0)),
        },
        {
            "type_tex": r"$\rightarrow$ " + _L("Стабильный", report_lang),
            "days": str(md.get("stable_days", 0)),
            "pct": _pct(md.get("stable_pct")),
            "count": str(md.get("stable_count", 0)),
        },
        {
            "type_tex": r"$\searrow$ " + _L("Снижение", report_lang),
            "days": str(md.get("decline_days", 0)),
            "pct": _pct(md.get("decline_pct")),
            "count": str(md.get("decline_count", 0)),
        },
    ]

    # Top segments для списка
    top_list = []
    for i, seg in enumerate(ts[:3], start=1):
        top_list.append({
            "n": str(seg.get("idx", i - 1) + 1 if seg.get("idx") is not None else i),
            "rank": str(i),
            "start": _tex_escape(str(seg.get("start", ""))[:10]),
            "end": _tex_escape(str(seg.get("end", ""))[:10]),
            "period_tex": _tex_escape(
                f"{seg.get('start', '')}--{seg.get('end', '')}"
            ),
            "days": str(seg.get("days", "")),
            "score": str(round(seg.get("score", 0))) if seg.get("score") is not None else "—",
            "type_tex": _tex_escape(str(seg.get("type", ""))),
            "mean_q_fmt": f"{float(seg.get('mean_q_total') or 0):.1f}"
                          if seg.get("mean_q_total") is not None else "—",
        })

    # Transition matrix: форматируем как 3x3 строки
    matrix_raw = tm.get("matrix") or []
    matrix_rows = []
    labels = tm.get("labels") or ["рост", "стаб.", "сниж."]
    for i, row in enumerate(matrix_raw[:3]):
        cells = []
        for j, val in enumerate((row or [])[:3]):
            cells.append(f"{float(val):.2f}" if val is not None else "—")
        matrix_rows.append({
            "from_tex": _tex_escape(labels[i] if i < len(labels) else "?"),
            "cells": cells,
        })

    return {
        "has_data": bool(ps),
        # Period summary
        "stability_score": str(ps.get("stability_score", "—")),
        # Интерпретации приходят из снапшота по-русски — переводим на выводе.
        "stability_interpretation_tex": _tex_escape(
            _L(ps.get("stability_interpretation", ""), report_lang)
        ),
        "stability_color": stability_color,
        "recovery_index_fmt": (
            f"{float(ps.get('recovery_index')):.2f}"
            if ps.get("recovery_index") is not None else "—"
        ),
        "ri_interpretation_tex": _tex_escape(_L(ps.get("ri_interpretation", ""), report_lang)),
        "avg_segment_days_fmt": (
            f"{float(ps.get('avg_segment_duration_days')):.1f}"
            if ps.get("avg_segment_duration_days") is not None else "—"
        ),
        "trend_slope_fmt": (
            f"{float(ps.get('trend_slope_ols')):.4f}"
            if ps.get("trend_slope_ols") is not None else "—"
        ),
        "trend_r2_fmt": (
            f"{float(ps.get('trend_r2')):.2f}"
            if ps.get("trend_r2") is not None else "—"
        ),
        "trend_interpretation_tex": _tex_escape(
            ps.get("trend_interpretation", "")
        ),
        "trend_arrow": trend_arrow,
        "mode_changes_fmt": str(ps.get("mode_changes_count", "—")),
        "mode_freq_fmt": (
            f"{float(ps.get('mode_changes_per_month')):.1f}"
            if ps.get("mode_changes_per_month") is not None else "—"
        ),
        "mode_freq_interpretation_tex": _tex_escape(
            ps.get("mode_frequency_interpretation", "")
        ),
        # Mode distribution rows
        "mode_rows": mode_rows,
        # Mode distribution individual days for simple template
        "mode_rise_days": str(md.get("rise_days", 0)),
        "mode_stable_days": str(md.get("stable_days", 0)),
        "mode_decline_days": str(md.get("decline_days", 0)),
        # Transition matrix
        "matrix_rows": matrix_rows,
        "matrix_labels": [_tex_escape(l) for l in labels],
        # Top segments
        "top_list": top_list,
        # Conclusion
        "conclusion_tex": _tex_escape(concl) if concl else "",
    }


# ═══════════════════════════════════════════════════════════════════
#  _format_segment_block (PLAN B — PDF интеграция Core Segment Analysis)
# ═══════════════════════════════════════════════════════════════════
# Подготавливает блок kind='segment_analysis' под LaTeX-шаблон.
# Использует snapshot segment_v1 (PLAN A) — НЕ изменяет схему.
#
# Архитектура (по согласованию PLAN B):
#   • Renderer (segment_chart_renderer)  отвечает только за PNG-figure.
#   • Formatter (эта функция)            отвечает за данные + LaTeX-safe
#                                         форматирование + parts toggles.
#   • LaTeX template                     отвечает за compose/spacing.
#
# ОГРАНИЧЕНИЕ: краткие описания сегментов — ТОЛЬКО фактические
# (Q снизился на X%, ΔP снизился на Y%, простой Z мин/сут).
# Никаких diagnostic/causal формулировок («диагностический признак»,
# «возможная интерпретация», «требует проверки») — это отдельный этап.

#  PART_LABELS контракт — см. docs/contracts/segment_snapshot_contract.md §5
#  и backend/constants/segment_parts.py.
#
#  Источник правды для ключей чекбоксов — HTML PART_LABELS.segment_analysis
#  (backend/templates/customer_daily.html). Этот список должен оставаться
#  симметричным HTML, за исключением PAV-частей, которые намеренно
#  ИСКЛЮЧЕНЫ из PDF по scope PB-V2 (SEGMENT_ANALYSIS_PDF_EXCLUDED_PARTS).
#  dual_comparison не управляется чекбоксом — см.
#  SEGMENT_ANALYSIS_ALWAYS_ON_PARTS (выводится всегда).
#
#  При добавлении нового ключа: обновить и shared constant, и HTML, и
#  LaTeX-подсекцию `adaptation_report.tex` (см. контракт §9).
from backend.constants.segment_parts import (
    SEGMENT_ANALYSIS_RENDER_PARTS,
    SEGMENT_SNAPSHOT_SCHEMA_VERSION_SUPPORTED,
)
_DEFAULT_SEGMENT_PARTS = SEGMENT_ANALYSIS_RENDER_PARTS


def _format_segment_block(
    b: dict,
    *,
    render_charts: bool = True,
    chart_dir: Path | None = None,
    report_lang: str = "ru",
) -> dict:
    """Готовит блок kind='segment_analysis' под LaTeX-шаблон.

    Args:
        b: dict с полями block_id, title, comment, params, data_snapshot,
            prefix_note, suffix_note, parts (опц.).
        render_charts: если True — генерирует PNG через
            segment_chart_renderer.render_segment_q_chart.
        chart_dir: эфемерный каталог per-request (см.
            adaptation_report._build_pdf_response). Если None —
            fallback на TEMP_DIR.

    Returns:
        dict для LaTeX-шаблона (см. блок 2.N segment_analysis в
        adaptation_report.tex). Все текстовые поля прошли _tex_escape.

    ВАЖНО: если snap пустой или ok=False — возвращаем `has_data=False`,
    LaTeX-шаблон выведет короткое сообщение без падения.
    """
    from backend.services.daily_report_service import _tex_escape

    snap = b.get("data_snapshot") or {}
    p = b.get("params") or {}
    block_id = b.get("block_id") or "x"

    # Подробные описания сегментов (с реакцией на вброс) — если в снимке только
    # заглушки/пусто, генерируем на лету (тот же текст, что в живом анализе).
    try:
        from backend.services.segment_descriptions import (
            enrich_snapshot_descriptions, build_rich_descriptions)
        if report_lang == "en":
            # Описания в снапшоте заморожены по-русски. Пересобираем ИХ ЖЕ
            # (те же сегменты и числа) на английском — пересчёта из сырых
            # данных нет, snapshot-only не нарушается.
            _rich_en = build_rich_descriptions(snap, "en")
            if _rich_en:
                _i = snap.get("interpretation")
                if not isinstance(_i, dict):
                    _i = {}
                    snap["interpretation"] = _i
                _i["descriptions"] = _rich_en
            else:
                enrich_snapshot_descriptions(snap)
        else:
            enrich_snapshot_descriptions(snap)
    except Exception:
        log.exception("enrich_snapshot_descriptions failed (block_id=%s)", block_id)

    # ── Soft schema_version check (см. контракт §7) ────────────────
    # Legacy snapshot без schema_version трактуется как v=1.
    # Версия выше поддерживаемой не приводит к падению — рендер
    # продолжается best-effort, в лог пишется warning. В пользовательский
    # PDF никаких diagnostic-вставок не добавляем.
    try:
        _raw_v = snap.get("schema_version")
        _snap_v = int(_raw_v) if _raw_v is not None else 1
    except (TypeError, ValueError):
        _snap_v = 1
    if _snap_v > SEGMENT_SNAPSHOT_SCHEMA_VERSION_SUPPORTED:
        log.warning(
            "segment snapshot schema_version=%s > supported=%s "
            "(block_id=%s) — рендерю best-effort",
            _snap_v, SEGMENT_SNAPSHOT_SCHEMA_VERSION_SUPPORTED, block_id,
        )

    # ── PNG figure (только если render_charts=True и snapshot валиден) ──
    # Поддерживаем оба индикатора: ok=True (segment_v1) и block_status="ok" (obs_segment)
    chart_q_path: str | None = None
    is_valid = snap.get("ok") or snap.get("block_status") == "ok"
    if render_charts:
        if not is_valid:
            log.warning(
                "segment block %s: skipping chart (ok=%s, block_status=%s)",
                block_id, snap.get("ok"), snap.get("block_status"),
            )
        else:
            try:
                from backend.services.segment_chart_renderer import (
                    render_segment_q_chart,
                )
                from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
                if chart_dir is not None:
                    chart_dir.mkdir(parents=True, exist_ok=True)
                    png_path = (chart_dir / f"segment_q_{block_id}.png").resolve()
                else:
                    _ensure_dirs()
                    png_path = (TEMP_DIR / f"segment_q_{block_id}.png").resolve()
                result = render_segment_q_chart(snap, png_path)
                chart_q_path = str(result) if result else None
                if result is None:
                    log.warning(
                        "segment block %s: render_segment_q_chart returned None "
                        "(check logs for details: dates=%d, segments=%d)",
                        block_id,
                        len((snap.get("chart_data") or {}).get("dates") or []),
                        len(snap.get("segments_extended") or snap.get("segments") or []),
                    )
            except Exception:
                log.exception(
                    "render_segment_q_chart failed for block %s", block_id,
                )

    # ── Подготовка таблицы сегментов (11 колонок § PLAN B 3.3) ──
    # Поддерживаем оба формата: segments_extended (segment_v1) и segments (obs_segment)
    segments_rows = []
    for s in snap.get("segments_extended") or snap.get("segments") or []:
        change_pct = s.get("change_pct")
        # change_pct это число, например -9.0. Форматируем как «-9» + LaTeX-эскейпленный %.
        if change_pct is None:
            change_fmt_tex = "---"
        else:
            # _fmt_signed(change_pct, 0) даёт «-9» без знака %. Добавляем \% (LaTeX literal).
            value_str = _fmt_signed(change_pct, 0)
            if change_pct > 0:
                change_fmt_tex = (
                    r"\textcolor{green!50!black}{" + value_str + r"\%}"
                )
            elif change_pct < 0:
                change_fmt_tex = (
                    r"\textcolor{red!75!black}{" + value_str + r"\%}"
                )
            else:
                change_fmt_tex = r"0\%"
        period_tex = _tex_escape(
            f"{s.get('start','')}--{s.get('end','')}"
        )
        segments_rows.append({
            "num":           str(s.get("num", "")),
            "period_tex":    period_tex,
            "days":          str(s.get("days", "")),
            "q_total_fmt":   _fmt_num(s.get("mean_q"), 1),
            "q_working_fmt": _fmt_num(s.get("mean_q_working"), 1),
            "slope_fmt":     (
                _fmt_signed(s.get("slope_total"), 3)
                if s.get("slope_total") is not None else "---"
            ),
            "change_fmt_tex": change_fmt_tex,
            "shutdown_fmt":  _fmt_num(s.get("mean_shutdown"), 0),
            "working_fmt":   _fmt_num(s.get("working_pct"), 0),
            "p_flowline_fmt": _fmt_num(s.get("mean_p_flowline"), 1),
            "p_wellhead_fmt": _fmt_num(s.get("mean_p_wellhead"), 1),
            "dp_fmt":        _fmt_num(s.get("mean_dp"), 2),
            "type_tex":      _tex_escape(_translate_segment_type(str(s.get("type") or "—"), report_lang)),
        })

    # ── Определяем: это данные LoRa (один Q) или заказчика (Q общ + Q раб) ──
    # Если все q_working_fmt показывают "---" (None из _fmt_num) или равны q_total_fmt — это LoRa данные
    is_lora_segments = all(
        row.get("q_working_fmt") == "---" or row.get("q_working_fmt") == row.get("q_total_fmt")
        for row in segments_rows
    ) if segments_rows else True

    # ── Богатое «Описание сегментов» (HTML §6.4 эквивалент) ────
    # Использует cause / preshutdown_verdict / gradual_trend /
    # change_q_working_pct / mean_p_wellhead / mean_p_flowline /
    # mean_choke_mm / change_shutdown / change_dp_pct.
    # ВАЖНО: cause/preshutdown_verdict/gradual_trend — описания факта
    # из segment_analysis_module (разрешены diagnostic-policy).
    rich_segment_describes = _build_rich_segment_describes(
        snap.get("segments_extended") or [], report_lang,
    )

    # ── Развёрнутые описания из алгоритма (snap.descriptions[]) ─
    # v1: лежат в snap.descriptions; v2 (snapshot из segment_blocks_widget.js):
    # лежат в snap.interpretation.descriptions. Берём первый непустой источник.
    descriptions_lines = _build_descriptions_lines(
        snap.get("descriptions")
        or (snap.get("interpretation") or {}).get("descriptions")
        or [],
    )

    # ── События переломов: предпочитаем snap.cp_descriptions[] ─
    # Fallback на короткие cp_bullets (legacy snapshot без cp_descriptions).
    _cp_src = snap.get("cp_descriptions") or []
    # Разборы переломов заморожены по-русски. Для EN пересобираем «Главный
    # фактор …» из тех же сегментов снапшота (пересчёта из сырых данных нет).
    if report_lang == "en" and _cp_src:
        try:
            from backend.services.segment_analysis_module import _determine_change_cause
            _segs = snap.get("segments_extended") or snap.get("segments") or []
            _causes = [c for c in (
                _determine_change_cause(_segs[k], _segs[k - 1], "en")
                for k in range(1, len(_segs))) if c]
            if len(_causes) == len(_cp_src):
                _cp_src = _causes
        except Exception:
            log.exception("cp_descriptions(en) failed")
    cp_descriptions_lines = _build_descriptions_lines(_cp_src)
    cp_bullets = _build_cp_bullets(
        snap.get("cp_marks") or snap.get("changepoints") or [],
        snap.get("segments_extended") or snap.get("segments") or [],
    )
    cp_rows, hide_source_column = _build_cp_rows(
        snap.get("cp_marks") or snap.get("changepoints") or [],
        snap.get("segments_extended") or snap.get("segments") or [],
    )

    # ── Dual comparison ───────────────────────────────────────
    dual_summary = snap.get("dual_summary") or {}
    dual_summary_tex = {
        "primary":          str(dual_summary.get("primary_cp_count", 0)),
        "working":          str(dual_summary.get("working_cp_count", 0)),
        "common":           str(dual_summary.get("common_count", 0)),
        "common_dates_tex": _tex_escape(
            ", ".join(dual_summary.get("common_dates") or [])
        ),
        "only_total_tex":   _tex_escape(
            ", ".join(dual_summary.get("only_total_dates") or [])
        ),
        "only_working_tex": _tex_escape(
            ", ".join(dual_summary.get("only_working_dates") or [])
        ),
    }

    # ── Parts (atomic toggles, default True) ───────────────────
    saved_parts = dict(p.get("parts") or {})
    parts = {
        k: (bool(saved_parts.get(k)) if k in saved_parts else True)
        for k in _DEFAULT_SEGMENT_PARTS
    }

    # ── prefix/suffix_note ─────────────────────────────────────
    _pre = str(p.get("prefix_note") or b.get("prefix_note") or "").strip()
    _suf = str(p.get("suffix_note") or b.get("suffix_note") or "").strip()

    return {
        "block_id":       block_id,
        "kind":           "segment_analysis",
        "title":          _tex_escape(_title_en(str(b.get("title") or "Сегментный анализ"), report_lang)),
        "well_number":    _tex_escape(str(snap.get("well_number") or "")),
        "date_from":      _tex_escape(str(snap.get("date_from") or "")),
        "date_to":        _tex_escape(str(snap.get("date_to") or "")),
        "days_count":     snap.get("days_count") or 0,
        "n_points":       snap.get("n_points") or 0,
        "comment":        _tex_escape(str(b.get("comment") or "")),
        "prefix_note":    _pre,
        "suffix_note":    _suf,
        "prefix_note_tex": _tex_escape(_pre) if _pre else "",
        "suffix_note_tex": _tex_escape(_suf) if _suf else "",
        "chart_q_path":   chart_q_path,
        "segments_rows":  segments_rows,
        "is_lora_segments": is_lora_segments,  # True = данные LoRa (один Q), скрыть "Q раб"
        # HTML-эквивалент «Описание сегментов» (§6.4 — rich).
        "rich_segment_describes": rich_segment_describes,
        # HTML-эквивалент «Развёрнутые описания из алгоритма»
        "descriptions_lines": descriptions_lines,
        # HTML-эквивалент «События переломов» (snap.cp_descriptions).
        # Если пуст — fallback на cp_bullets из cp_marks (legacy snapshot).
        "cp_descriptions_lines": cp_descriptions_lines,
        "cp_bullets":     cp_bullets,
        "cp_rows":        cp_rows,
        "hide_source_column": hide_source_column,  # скрыть колонку "Метка" если все CP одного типа
        "dual_summary_tex": dual_summary_tex,
        "parts":          parts,
        # Расширенные метрики (Stability Score, Recovery Index, Mode Distribution и др.)
        "extended_metrics": _format_extended_metrics(snap.get("extended_metrics"), report_lang),
        "has_data":       bool(
            (snap.get("ok") or snap.get("block_status") == "ok")
            and (snap.get("segments_extended") or snap.get("segments") or [])
        ),
    }


def _build_factual_segment_notes(segments_extended: list) -> list[dict]:
    """Компактные ФАКТИЧЕСКИЕ описания сегментов (без causal claims).

    1-3 коротких строки на сегмент. Только числа и тип режима из
    snapshot. НЕТ формулировок «диагностический признак», «возможная
    интерпретация», «требует проверки».

    Returns: [{num, lines: [str, ...]}, ...]
        — lines уже прошли _tex_escape.
    """
    from backend.services.daily_report_service import _tex_escape
    out = []
    for i, s in enumerate(segments_extended):
        lines: list[str] = []
        seg_type = _translate_segment_type(str(s.get("type") or "—"))
        q_tot = s.get("mean_q")
        q_work = s.get("mean_q_working")
        mean_dp = s.get("mean_dp")
        shutdown = s.get("mean_shutdown")
        working_pct = s.get("working_pct")
        change_pct = s.get("change_pct")
        change_dp_pct = s.get("change_dp_pct")
        change_shutdown = s.get("change_shutdown")
        change_choke = s.get("change_choke")

        # Строка 1: тип, базовые средние.
        # ВАЖНО: пишем чистые строки с '%' — _tex_escape ниже заменит на \%.
        # Двойной эскейп категорически запрещён.
        l1 = f"Тип режима: {seg_type}."
        l1 += f" Q общ {_fmt_num(q_tot, 1)}, Q раб {_fmt_num(q_work, 1)} тыс.м³/сут,"
        l1 += f" ΔP {_fmt_num(mean_dp, 2)} кгс/см²,"
        l1 += f" простой {_fmt_num(shutdown, 0)} мин/сут (рабочее время {_fmt_num(working_pct, 0)}%)."
        lines.append(l1)

        # Строка 2 (только если есть prev и change_pct): изменения
        if i > 0 and change_pct is not None:
            parts2 = [f"Q общ {_fmt_signed(change_pct, 0)}%"]
            if change_dp_pct is not None:
                parts2.append(f"ΔP {_fmt_signed(change_dp_pct, 0)}%")
            if change_shutdown is not None:
                parts2.append(f"простой {_fmt_signed(change_shutdown, 0)} мин")
            if change_choke is not None and abs(change_choke) > 0.01:
                parts2.append(f"штуцер {_fmt_signed(change_choke, 1)} мм")
            l2 = "Изменение к предыдущему сегменту: " + ", ".join(parts2) + "."
            lines.append(l2)

        # Эскейп всех строк перед передачей в LaTeX (% → \%, & → \&, ...)
        out.append({
            "num":   str(s.get("num", "")),
            "lines": [_tex_escape(ln) for ln in lines],
        })
    return out


def _build_rich_segment_describes(segments_extended: list, lang: str = "ru") -> list[dict]:
    """Точный эквивалент HTML «📝 Описание сегментов» (§6.4).

    Источник: customer_daily.html `_buildSegmentBlockHtml`, ветка
    `on('descriptions') && segs.length` (карточка на сегмент).

    Использует поля из segments_extended:
      mean_q, mean_q_working, mean_dp, mean_p_wellhead,
      mean_p_flowline, mean_choke_mm, working_pct, type, color,
      change_pct, change_q_working_pct, change_dp_pct, change_shutdown,
      change_choke, gradual_trend, gradual_drift_pct,
      preshutdown_q, preshutdown_delta_pct, preshutdown_verdict, cause.

    cause / preshutdown_verdict / gradual_trend — описания факта
    (см. policy в feedback_diagnostic_interpretation_style.md). НИКАКИХ
    новых diagnostic-формулировок здесь НЕ добавляется.

    Returns: [{num, header, lines: [str, ...]}, ...] — каждая строка
        уже эскейплена через _tex_escape.
    """
    from backend.services.daily_report_service import _tex_escape
    out = []
    for i, s in enumerate(segments_extended):
        prev = segments_extended[i - 1] if i > 0 else None
        num = str(s.get("num", ""))
        seg_type = _translate_segment_type(str(s.get("type") or "—"), lang)
        _en = (lang == "en")
        # Шапка сегмента (как в HTML: «Сегмент N · DD.MM.YYYY–DD.MM.YYYY · X дн · тип: ...»)
        header_plain = (
            (f"Segment {num} · " if _en else f"Сегмент {num} · ")
            + f"{s.get('start','')}–{s.get('end','')} · "
            + (f"{s.get('days','—')} d · type: {seg_type}" if _en
               else f"{s.get('days','—')} дн · тип: {seg_type}")
        )

        lines: list[str] = []

        # Строка 1 — Средние. ВАЖНО: пишем чистый '%', _tex_escape сам в \%.
        if _en:
            l1 = (
                f"Averages: Q total {_fmt_num(s.get('mean_q'), 1)}, "
                f"Q operating {_fmt_num(s.get('mean_q_working'), 1)} 10³ m³/day, "
                f"ΔP {_fmt_num(s.get('mean_dp'), 2)} kgf/cm², "
                f"P wellhead {_fmt_num(s.get('mean_p_wellhead'), 1)}, "
                f"P line {_fmt_num(s.get('mean_p_flowline'), 1)} kgf/cm², "
                f"choke {_fmt_num(s.get('mean_choke_mm'), 1)} mm, "
                f"operating time {_fmt_num(s.get('working_pct'), 0)}%."
            )
        else:
            l1 = (
                f"Средние: Q общ {_fmt_num(s.get('mean_q'), 1)}, "
                f"Q раб {_fmt_num(s.get('mean_q_working'), 1)} тыс.м³/сут, "
                f"ΔP {_fmt_num(s.get('mean_dp'), 2)} кгс/см², "
                f"P уст {_fmt_num(s.get('mean_p_wellhead'), 1)}, "
                f"P шл {_fmt_num(s.get('mean_p_flowline'), 1)} кгс/см², "
                f"штуцер {_fmt_num(s.get('mean_choke_mm'), 1)} мм, "
                f"раб. время {_fmt_num(s.get('working_pct'), 0)}%."
            )
        lines.append(l1)

        # Строка 2 — Изменение vs предыдущий (если есть prev).
        if prev is not None:
            chg_q   = s.get("change_pct")
            chg_qw  = s.get("change_q_working_pct")
            chg_dp  = s.get("change_dp_pct")
            chg_sd  = s.get("change_shutdown")
            chg_ch  = s.get("change_choke")
            parts2: list[str] = []
            if chg_q is not None:
                parts2.append((f"Q total {_fmt_signed(chg_q, 1)}%" if _en
                               else f"Q общ {_fmt_signed(chg_q, 1)}%"))
            if chg_qw is not None:
                parts2.append((f"Q operating {_fmt_signed(chg_qw, 1)}%" if _en
                               else f"Q раб {_fmt_signed(chg_qw, 1)}%"))
            if chg_dp is not None:
                parts2.append(f"ΔP {_fmt_signed(chg_dp, 1)}%")
            if chg_sd is not None:
                parts2.append((f"downtime {_fmt_signed(chg_sd, 0)} min" if _en
                               else f"простой {_fmt_signed(chg_sd, 0)} мин"))
            if chg_ch is not None and abs(chg_ch) > 0.01:
                parts2.append((f"choke {_fmt_signed(chg_ch, 1)} mm" if _en
                               else f"штуцер {_fmt_signed(chg_ch, 1)} мм"))
            if parts2:
                lines.append(
                    ((f"Change vs Seg.{prev.get('num','—')}: " if _en
                      else f"Изменение vs Сег.{prev.get('num','—')}: "))
                    + ", ".join(parts2) + "."
                )

        # Строка 3 — Плавный тренд (если есть).
        gt = s.get("gradual_trend")
        if gt:
            gt_word = "спад" if gt == "down" else "рост"
            drift = s.get("gradual_drift_pct")
            lines.append(
                f"Плавный тренд: {gt_word} на {_fmt_signed(drift, 1)}% за период."
            )

        # Строка 4 — До простоя / после.
        psh_q = s.get("preshutdown_q")
        psh_v = s.get("preshutdown_verdict")
        if psh_q is not None and psh_v:
            psh_delta = s.get("preshutdown_delta_pct")
            lines.append(
                f"До простоя/после: {_fmt_num(psh_q, 1)} → "
                f"{_fmt_num(s.get('mean_q'), 1)} "
                f"({_fmt_signed(psh_delta, 0)}%). {psh_v}"
            )

        # Строка 5 — Основной фактор (cause, §6.2: описание факта).
        cause = s.get("cause")
        if cause:
            lines.append((f"Main factor: {cause}" if _en else f"Основной фактор: {cause}"))

        out.append({
            "num":    num,
            "color":  str(s.get("color") or "#666666"),
            "header": _tex_escape(header_plain),
            "lines":  [_tex_escape(ln) for ln in lines],
        })
    return out


def _safe_tex_full(s: str) -> str:
    """_tex_escape + защита от backslash.

    _tex_escape не покрывает '\\' (он не в списке). Чтобы текст из
    snap.descriptions[] / cp_descriptions[] не ронял xelatex на словах
    типа 'C:\\Users' или regexp-литералах, экранируем backslash вручную.

    Подход: сначала заменить '\\' на сентинель (любой символ,
    который точно не может встретиться), затем _tex_escape (он не
    тронет сентинель), затем сентинель → '\\textbackslash{}'.
    Так не возникает повторного эскейпа после первого прохода.
    """
    from backend.services.daily_report_service import _tex_escape
    if not s:
        return ""
    SENT = "\x00BS\x00"
    s = s.replace("\\", SENT)
    s = _tex_escape(s)
    return s.replace(SENT, r"\textbackslash{}")


def _build_descriptions_lines(items: list) -> list[str]:
    """Эскейпит и нормализует список текстовых описаний.

    Используется для:
      • snap.descriptions[]    — «📑 Развёрнутые описания (из алгоритма)»
      • snap.cp_descriptions[] — «🔻 События переломов»

    Каждый элемент:
      • приводится к str;
      • пропускается _safe_tex_full (% & _ # $ { } ~ ^ \\);
      • '\\n' → ' \\\\ ' (мягкий перенос внутри одного абзаца);
      • '\\r' удаляется;
      • пустые элементы пропускаются.
    """
    out: list[str] = []
    for raw in items or []:
        if raw is None:
            continue
        s = str(raw).replace("\r", "")
        if not s.strip():
            continue
        # Сначала экранируем (символы \n остаются), потом конвертируем \n.
        escaped = _safe_tex_full(s)
        # \n → '\\\\' (force linebreak в LaTeX без новой строки в исходнике)
        escaped = escaped.replace("\n", " \\\\ ")
        out.append(escaped)
    return out


def _build_cp_bullets(cp_marks: list, segments_extended: list) -> list[str]:
    """Короткие LaTeX-bullets для событий переломов.

    Формат: «дата | tag | Q prev→curr тыс.м³/сут | ΔP ±X% | [source]»
    Только фактические числа из snapshot. Уже эскейплено для LaTeX.
    """
    from backend.services.daily_report_service import _tex_escape
    out = []
    # Маппинг cp.idx → next-segment для контекста
    seg_by_start = {s.get("start_idx"): s for s in segments_extended}
    for cp in cp_marks:
        date = cp.get("date") or ""
        tag = cp.get("tag") or ""
        source = cp.get("source") or "only_total"
        source_label_map = {
            "confirmed":    "подтверждено обоими",
            "only_total":   "только в Q общем",
            "only_working": "только в Q рабочем",
        }
        source_lbl = source_label_map.get(source, source)
        # Контекст из следующего сегмента — фактические числа.
        # ВАЖНО: '%' пишем чистым — _tex_escape сам экранирует в \%.
        curr_seg = seg_by_start.get(cp.get("idx"))
        ctx_parts: list[str] = []
        if curr_seg is not None:
            cp_pct = curr_seg.get("change_pct")
            if cp_pct is not None:
                ctx_parts.append(f"Q {_fmt_signed(cp_pct, 0)}%")
            dp_pct = curr_seg.get("change_dp_pct")
            if dp_pct is not None:
                ctx_parts.append(f"ΔP {_fmt_signed(dp_pct, 0)}%")
        ctx = " | " + ", ".join(ctx_parts) if ctx_parts else ""
        # Каждый фрагмент эскейпим отдельно. Затем собираем в одну строку.
        bullet = (
            _tex_escape(f"{date} | ")
            + _tex_escape(tag)
            + _tex_escape(ctx)
            + " | [" + _tex_escape(source_lbl) + "]"
        )
        out.append(bullet)
    return out


def _build_cp_rows(cp_marks: list, segments_extended: list) -> tuple[list[dict], bool]:
    """Структурные строки точек перелома для ТАБЛИЦЫ (PDF + HTML-парность).

    Тип впадина/вершина определяется по знаку тренда ДО и ПОСЛЕ перелома:
    рост→спад = вершина (пик), спад→рост = впадина; монотонно = рост/спад.
    Стрелки — math-символы LaTeX (рендерятся в любом шрифте).

    Возвращает:
        (rows, hide_source_column) — hide_source_column=True если все CP одного типа.
    """
    from backend.services.daily_report_service import _tex_escape
    seg_by_start = {s.get("start_idx"): s for s in segments_extended}
    src_map = {
        "confirmed": "подтв. обоими", "only_total": "только Q общ",
        "only_working": "только Q раб",
    }
    rows: list[dict] = []
    sources_seen: set[str] = set()
    prev_q = None
    for cp in cp_marks:
        seg = seg_by_start.get(cp.get("idx"))
        q_pct = seg.get("change_pct") if seg else None
        dp_pct = seg.get("change_dp_pct") if seg else None
        cur = q_pct
        if prev_q is not None and cur is not None and prev_q > 0 and cur < 0:
            arrow, typ = r"$\wedge$", "вершина"
        elif prev_q is not None and cur is not None and prev_q < 0 and cur > 0:
            arrow, typ = r"$\vee$", "впадина"
        elif cur is None:
            arrow, typ = "---", "—"
        elif cur >= 0:
            arrow, typ = r"$\nearrow$", "рост"
        else:
            arrow, typ = r"$\searrow$", "спад"
        source_key = cp.get("source") or "only_total"
        sources_seen.add(source_key)
        rows.append({
            "date": _tex_escape(cp.get("date") or ""),
            "tag": _tex_escape(cp.get("tag") or ""),
            "q": _tex_escape(f"{_fmt_signed(q_pct, 0)}%") if q_pct is not None else "---",
            "dp": _tex_escape(f"{_fmt_signed(dp_pct, 0)}%") if dp_pct is not None else "---",
            "arrow": arrow, "type": typ,
            "source": _tex_escape(src_map.get(source_key, "")),
        })
        if cur is not None:
            prev_q = cur
    # Скрываем колонку "Метка", если все CP одного типа (<=1 уникальный source)
    hide_source_column = len(sources_seen) <= 1
    return rows, hide_source_column


def _format_observation_block(b: dict, *, render_charts: bool = True,
                              report_lang: str = "ru") -> dict:
    """Готовит блок kind='observation_analysis' под LaTeX.

    Снапшот может быть в двух форматах:
    1) wz3obs_v1 (старый): q_total_avg, p_wellhead_avg, dp_avg, ...
    2) wz3obs_v2 (новый): q_total_mean, p_tube_mean, dp_mean, ...

    Функция обрабатывает оба формата через fallback-геттеры.

    При render_charts=True — рендерит 3 PNG (давления / ΔP / Q) через
    тот же compute_full_flow, что страница скважины (АКСИОМА),
    по period_from/period_to. Это «JSON-рецепт»: backend сам строит
    графики заново из живых данных.

    ВАЖНО: Уважает params.parts — если chart_pressures=false, график не рендерится.
    """
    from backend.services.daily_report_service import _tex_escape
    import json as _json

    # Защита от случая когда data_snapshot — строка (некорректная десериализация JSONB)
    raw_snap = b.get("data_snapshot")
    if isinstance(raw_snap, str):
        try:
            snap = _json.loads(raw_snap)
        except Exception:
            snap = {}
    else:
        snap = raw_snap or {}

    # Аналогично для params
    raw_p = b.get("params")
    if isinstance(raw_p, str):
        try:
            p = _json.loads(raw_p)
        except Exception:
            p = {}
    else:
        p = raw_p or {}

    parts = p.get("parts") or {}
    # Ручной ввод: незаполненная метрика = «неизвестно» («---»), не ноль.
    # Для снапшотов по датчикам поведение прежнее.
    obs_is_manual = bool(snap.get("is_manual"))
    sd_min = snap.get("shutdown_min_total") or snap.get("downtime_hours", 0) * 60 or 0
    if obs_is_manual and snap.get("shutdown_min_total") is None:
        sd_min = None

    # ═══ Fallback-геттеры для поддержки v1 (_avg) и v2 (_mean) форматов ═══
    # Snapshot может приходить с разными именами полей:
    #   v1: q_total_avg, p_wellhead_avg, dp_avg
    #   v2: q_total_mean, p_tube_mean, dp_mean
    # Также JS сохраняет давления только median — fallback _avg → _median.
    def _get(*keys: str):
        """Возвращает первое непустое значение из списка ключей."""
        for k in keys:
            v = snap.get(k)
            if v is not None:
                return v
        return None

    # Q total: q_total_avg → q_total_mean → q_total_median (fallback)
    q_total_avg    = _get("q_total_avg", "q_total_mean")
    q_total_median = _get("q_total_median")
    # Q working: q_working_avg → q_working_mean → q_working_median
    q_working_avg    = _get("q_working_avg", "q_working_mean")
    q_working_median = _get("q_working_median")
    # P wellhead: p_wellhead_avg → p_tube_mean → p_wellhead_median (JS сохраняет только median)
    p_wellhead_median = _get("p_wellhead_median", "p_tube_median")
    p_wellhead_avg    = _get("p_wellhead_avg", "p_tube_mean", "p_wellhead_median", "p_tube_median")
    # P flowline: p_flowline_avg → p_line_mean → p_flowline_median (JS сохраняет только median)
    p_flowline_median = _get("p_flowline_median", "p_line_median")
    p_flowline_avg    = _get("p_flowline_avg", "p_line_mean", "p_flowline_median", "p_line_median")
    # ΔP: dp_avg → dp_mean
    dp_avg    = _get("dp_avg", "dp_mean")
    dp_median = _get("dp_median")

    # Хелпер: проверка включена ли часть (default = True)
    def part_on(key: str) -> bool:
        return parts.get(key, True)

    # ── Live-рендер 3 графиков по датам блока (АКСИОМА) ──
    # Уважаем params.parts — рендерим только включённые графики
    chart_pressures = chart_dp = chart_flow = None
    if render_charts:
        try:
            from datetime import date as _date
            from backend.services.block_chart_renderer import render_baseline_tile_charts
            from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
            _ensure_dirs()
            well_id  = b.get("well_id")
            block_id = b.get("block_id") or "x"
            d_from = snap.get("date_from") or p.get("date_from")
            d_to   = snap.get("date_to")   or p.get("date_to")
            if well_id and d_from and d_to:
                pf = _date.fromisoformat(str(d_from)[:10])
                pt = _date.fromisoformat(str(d_to)[:10])
                prefix = (TEMP_DIR / f"obs_block_{block_id}_w{well_id}").resolve()
                paths = render_baseline_tile_charts(well_id, pf, pt, prefix)
                # Включаем график только если соответствующая часть включена
                if part_on("chart_pressures"):
                    chart_pressures = paths.get("pressures")
                if part_on("chart_dp"):
                    chart_dp = paths.get("dp")
                if part_on("chart_q") or part_on("chart_flow"):
                    chart_flow = paths.get("flow")
        except Exception:
            log.exception("observation block charts failed for block %s", b.get("block_id"))

    # Описание блока разбиваем на абзацы для корректной вёрстки в LaTeX
    # (одной строкой в \textit{} тонет длинный текст и теряет переносы).
    desc_raw = str(b.get("comment") or "").strip()
    if report_lang == "en" and desc_raw:
        desc_raw = _obs_quality_text_en(b.get("data_snapshot") or {}, desc_raw)
    description_paragraphs = [
        _tex_escape(line) for line in desc_raw.split("\n") if line.strip()
    ]

    # Дополнительные поля с fallback (v1 → v2)
    days = snap.get("days") or snap.get("duration_days") or p.get("days") or 0
    utilization_pct = _get("utilization_pct")
    purge_count = _get("purge_count", "purge_count_total")
    reagent_count = snap.get("reagent_count")
    if not obs_is_manual:
        purge_count = purge_count or 0
        reagent_count = reagent_count or 0
    working_hours = _get("working_hours", "downtime_hours")  # fallback на инверсию

    return {
        "block_id":   b.get("block_id") or b.get("id"),  # DB возвращает `id`, UI — `block_id`
        "title":      _tex_escape(_title_en(str(b.get("title") or ""), report_lang)),
        "is_b2":      snap.get("is_b2", False),  # флаг B2-блока для спец.стилизации
        "comment":    _tex_escape(desc_raw),  # совместимость с прежним шаблоном
        "description_paragraphs": description_paragraphs,
        "date_from":  _tex_escape(str(snap.get("date_from") or p.get("date_from") or "—")),
        "date_to":    _tex_escape(str(snap.get("date_to")   or p.get("date_to")   or "—")),
        "days":       days,
        # ═══ Метрики: используем переменные с fallback v1→v2 ═══
        "q_total_avg_fmt":      _fmt_num(q_total_avg,    2),
        "q_total_median_fmt":   _fmt_num(q_total_median, 2),
        "q_working_avg_fmt":    _fmt_num(q_working_avg,    2),
        "q_working_median_fmt": _fmt_num(q_working_median, 2),
        "p_wellhead_avg_fmt":   _fmt_num(p_wellhead_avg,    2),
        "p_wellhead_median_fmt":_fmt_num(p_wellhead_median, 2),
        "p_flowline_avg_fmt":   _fmt_num(p_flowline_avg,    2),
        "p_flowline_median_fmt":_fmt_num(p_flowline_median, 2),
        "dp_avg_fmt":           _fmt_num(dp_avg,    2),
        "dp_median_fmt":        _fmt_num(dp_median, 2),
        "shutdown_min_total":   (
            "---" if sd_min is None else (int(sd_min) if sd_min else 0)
        ),
        "shutdown_hours_fmt":   (
            "---" if sd_min is None else _fmt_num(sd_min / 60.0, 1)
        ),
        "utilization_pct_fmt":  _fmt_num(utilization_pct, 1),
        "purge_count":          _fmt_num(purge_count, 0) if obs_is_manual else purge_count,
        "reagent_count":        _fmt_num(reagent_count, 0) if obs_is_manual else reagent_count,
        # Пометка «введено вручную» — обязательна в HTML и PDF (PARITY)
        "is_manual":            obs_is_manual,
        # Графики — только если часть включена в params.parts
        "chart_pressures":      chart_pressures,
        "chart_dp":             chart_dp,
        "chart_flow":           chart_flow,
        # Настройки отображения (передаём в LaTeX для условного рендера)
        "parts":                parts,
        # Дополнительные метрики для плиток
        "working_hours_fmt":    _fmt_num(working_hours, 2),
    }


_SEG_TYPE_LABELS = {
    "stable": "Стабильный", "rising": "Рост", "falling": "Падение",
    "volatile": "Волатильный", "unknown": "Неопределён",
    "initial": "Начальный", "decline": "Снижение", "rise": "Рост",
    "sharp_decline": "Резкое снижение", "sharp_rise": "Резкий рост",
}
# EN-вариант _SEG_TYPE_LABELS (report_lang="en") — см. GLOSSARY_report_en.md
# «Аналитика»: rise/stable/decline/sharp rise/sharp decline/initial.
_SEG_TYPE_LABELS_EN = {
    "stable": "Stable", "rising": "Rise", "falling": "Decline",
    "volatile": "Volatile", "unknown": "Undefined",
    "initial": "Initial", "decline": "Decline", "rise": "Rise",
    "sharp_decline": "Sharp decline", "sharp_rise": "Sharp rise",
}


def _seg_type_labels(lang: str = "ru") -> dict:
    """Словарь меток типа сегмента для report_lang. См. _SEG_TYPE_LABELS(_EN)."""
    return _SEG_TYPE_LABELS_EN if lang == "en" else _SEG_TYPE_LABELS


def _seg_summary_text(segs: list, lang: str = "ru") -> str:
    """ТЗ п.8: общий вывод по сегментам (число, преобладающие типы, тенденции,
    общий характер). Считается из segs → парность с HTML `_segSummaryText`
    (chapter_render.js). Render-time (не требует переанализа)."""
    n = len(segs or [])
    if not n:
        return ""
    cnt: dict = {}
    for s in segs:
        t = s.get("type") or s.get("segment_type") or "unknown"
        cnt[t] = cnt.get(t, 0) + 1
    rank = sorted(
        [(t, c) for t, c in cnt.items() if t not in ("initial", "unknown")],
        key=lambda x: -x[1],
    )
    n_rise = cnt.get("rise", 0) + cnt.get("sharp_rise", 0)
    n_decl = cnt.get("decline", 0) + cnt.get("sharp_decline", 0)
    n_stab = cnt.get("stable", 0)
    n_vol = cnt.get("volatile", 0)

    def _pl(x: int) -> str:
        if x % 10 == 1 and x % 100 != 11:
            return "режим"
        if x % 10 in (2, 3, 4) and x % 100 not in (12, 13, 14):
            return "режима"
        return "режимов"

    if lang == "en":
        # EN собирается ЦЕЛЬНЫМИ предложениями: пословный перевод кусков дал бы
        # неверный порядок слов.
        _lbl = _SEG_TYPE_LABELS_EN if "_SEG_TYPE_LABELS_EN" in globals() else {}
        e = [f"{n} well operating mode{'s' if n != 1 else ''} identified."]
        if rank:
            e.append(f"The predominant type is «{_lbl.get(rank[0][0], rank[0][0])}» ({rank[0][1]}).")
        d_en = []
        if n_rise:
            d_en.append(f"rise — {n_rise}")
        if n_stab:
            d_en.append(f"stable — {n_stab}")
        if n_decl:
            d_en.append(f"decline — {n_decl}")
        if n_vol:
            d_en.append(f"volatile — {n_vol}")
        if d_en:
            e.append("Distribution by character: " + ", ".join(d_en) + ".")
        q1e, q2e = segs[0].get("mean_q"), segs[-1].get("mean_q")
        try:
            if q1e is not None and q2e is not None and abs(float(q1e)) > 1e-9:
                ch = (float(q2e) - float(q1e)) / abs(float(q1e)) * 100
                dd = "increased" if ch > 5 else "decreased" if ch < -5 else "remained stable"
                e.append(f"Overall, the flow rate {dd} over the period "
                         f"(from {float(q1e):.1f} to {float(q2e):.1f} 10³ m³/day).")
        except (TypeError, ValueError):
            pass
        return " ".join(e)

    parts = [f"Выделено {n} {_pl(n)} работы скважины."]
    if rank:
        parts.append(f"Преобладает тип «{_SEG_TYPE_LABELS.get(rank[0][0], rank[0][0])}» ({rank[0][1]}).")
    distr = []
    if n_rise:
        distr.append(f"рост — {n_rise}")
    if n_stab:
        distr.append(f"стабильные — {n_stab}")
    if n_decl:
        distr.append(f"снижение — {n_decl}")
    if n_vol:
        distr.append(f"волатильные — {n_vol}")
    if distr:
        parts.append("Распределение по характеру: " + ", ".join(distr) + ".")
    q1 = segs[0].get("mean_q")
    q2 = segs[-1].get("mean_q")
    try:
        if q1 is not None and q2 is not None and abs(float(q1)) > 1e-9:
            chg = (float(q2) - float(q1)) / abs(float(q1)) * 100
            d = "вырос" if chg > 5 else "снизился" if chg < -5 else "остался стабильным"
            parts.append(f"В целом за период дебит {d} (с {float(q1):.1f} до {float(q2):.1f} тыс.м³/сут).")
    except (TypeError, ValueError):
        pass
    return " ".join(parts)


# Тексты _seg_brief_summary_lines по языку (report_lang) — см. GLOSSARY_report_en.md.
_SEG_BRIEF_L = {
    "ru": {
        "title": "Сводная статистика по сегментам:",
        "count_line": (r"Сегментов: \textbf{%d} \,\textbullet\, всего суток: \textbf{%s} "
                       r"\,\textbullet\, средняя длительность сегмента: \textbf{%s} ч.\par"),
        "distribution": r"Распределение по типам: %s.\par",
        "flow_line": (r"Дебит по сегментам ($Q$, тыс.м³/сут): мин \textbf{%s} "
                      r"\,\textbullet\, средний \textbf{%s} \,\textbullet\, макс \textbf{%s}.\par"),
        "dp_avg": r"средний $\Delta P$ по сегментам: \textbf{%s} кгс/см²",
        "work_avg": r"среднее рабочее время: \textbf{%s}\%%",
        "longest": r"Самый длинный сегмент: \textbf{№%s} (%s, %s ч).\par",
        "maxmin_q": (r"Максимальный $Q$: \textbf{№%s} (%s тыс.м³/сут). "
                     r"Минимальный $Q$: \textbf{№%s} (%s тыс.м³/сут)."),
    },
    "en": {
        "title": "Segment summary statistics:",
        "count_line": (r"Segments: \textbf{%d} \,\textbullet\, total days: \textbf{%s} "
                       r"\,\textbullet\, average segment duration: \textbf{%s} h.\par"),
        "distribution": r"Distribution by type: %s.\par",
        "flow_line": (r"Flow rate by segment ($Q$, 10\textsuperscript{3}~m\textsuperscript{3}/day): min \textbf{%s} "
                      r"\,\textbullet\, average \textbf{%s} \,\textbullet\, max \textbf{%s}.\par"),
        "dp_avg": r"average $\Delta P$ by segment: \textbf{%s} kgf/cm\textsuperscript{2}",
        "work_avg": r"average operating time: \textbf{%s}\%%",
        "longest": r"Longest segment: \textbf{No.~%s} (%s, %s h).\par",
        "maxmin_q": (r"Maximum $Q$: \textbf{No.~%s} (%s 10\textsuperscript{3}~m\textsuperscript{3}/day). "
                     r"Minimum $Q$: \textbf{No.~%s} (%s 10\textsuperscript{3}~m\textsuperscript{3}/day)."),
    },
}


def _seg_brief_summary_lines(segs: list, lang: str = "ru") -> list[str]:
    """brief_segments: компактная сводная статистика по сегментам вместо полной
    широкой таблицы (числа, без описаний словами; см. TZ brief_segments).

    lang: "ru" (умолчание) | "en" — тексты подписей из _SEG_BRIEF_L."""
    from backend.services.daily_report_service import _tex_escape

    L = _SEG_BRIEF_L.get(lang, _SEG_BRIEF_L["ru"])
    seg_labels = _seg_type_labels(lang)

    def _num(v) -> float | None:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _f(v, d=1) -> str:
        n = _num(v)
        return f"{n:.{d}f}" if n is not None else "—"

    n = len(segs)
    # ВНИМАНИЕ: поле "days" в снапшоте сегмента — это число точек ряда
    # (часовых), а НЕ суток: сегмент 01.03 00:00–01.03 23:00 имеет
    # days=24 при hours=23. Длительность берём ТОЛЬКО из "hours".
    hour_vals = [h for h in (_num(s.get("hours")) for s in segs) if h is not None]
    total_days = (sum(hour_vals) / 24.0) if hour_vals else None
    avg_hours = (sum(hour_vals) / len(hour_vals)) if hour_vals else None

    type_order = ("rise", "sharp_rise", "stable", "decline", "sharp_decline",
                  "volatile", "initial", "unknown")
    cnt: dict = {}
    for s in segs:
        t = s.get("type") or s.get("segment_type") or "unknown"
        cnt[t] = cnt.get(t, 0) + 1
    distr = ", ".join(
        f"{seg_labels.get(t, t)} {c}"
        for t, c in sorted(cnt.items(), key=lambda kv: type_order.index(kv[0]) if kv[0] in type_order else len(type_order))
    )

    q_vals = [q for q in (_num(s.get("mean_q") if s.get("mean_q") is not None else s.get("mean_value")) for s in segs) if q is not None]
    dp_vals = [d for d in (_num(s.get("mean_dp")) for s in segs) if d is not None]
    wk_vals = [w for w in (_num(s.get("working_pct")) for s in segs) if w is not None]

    def _period_label(s: dict) -> str:
        return "%s--%s" % (
            _tex_escape(str(s.get("start") or s.get("start_date") or "?")),
            _tex_escape(str(s.get("end") or s.get("end_date") or "?")),
        )

    longest = max((s for s in segs if _num(s.get("hours")) is not None),
                  key=lambda s: _num(s.get("hours")), default=None)
    max_q_seg = max((s for s in segs if _num(s.get("mean_q") if s.get("mean_q") is not None else s.get("mean_value")) is not None),
                     key=lambda s: _num(s.get("mean_q") if s.get("mean_q") is not None else s.get("mean_value")), default=None)
    min_q_seg = min((s for s in segs if _num(s.get("mean_q") if s.get("mean_q") is not None else s.get("mean_value")) is not None),
                     key=lambda s: _num(s.get("mean_q") if s.get("mean_q") is not None else s.get("mean_value")), default=None)

    out: list[str] = [
        r"{\footnotesize \textbf{%s}\par" % L["title"],
        (L["count_line"] % (n, _f(total_days), _f(avg_hours))),
    ]
    if distr:
        out.append(L["distribution"] % distr)
    if q_vals:
        out.append(
            L["flow_line"]
            % (_f(min(q_vals)), _f(sum(q_vals) / len(q_vals)), _f(max(q_vals)))
        )
    if dp_vals or wk_vals:
        _bits = []
        if dp_vals:
            _bits.append(L["dp_avg"] % _f(sum(dp_vals) / len(dp_vals), 2))
        if wk_vals:
            _bits.append(L["work_avg"] % _f(sum(wk_vals) / len(wk_vals), 0))
        out.append(" \\,\\textbullet\\, ".join(_bits) + r".\par")
    if longest is not None:
        out.append(
            L["longest"]
            % (longest.get("num", "?"), _period_label(longest), _f(longest.get("hours")))
        )
    if max_q_seg is not None and min_q_seg is not None:
        _mq = max_q_seg.get("mean_q") if max_q_seg.get("mean_q") is not None else max_q_seg.get("mean_value")
        _nq = min_q_seg.get("mean_q") if min_q_seg.get("mean_q") is not None else min_q_seg.get("mean_value")
        out.append(
            L["maxmin_q"]
            % (max_q_seg.get("num", "?"), _f(_mq), min_q_seg.get("num", "?"), _f(_nq))
        )
    out.append("}")
    out.append("")
    return out


# Направление тренда → LaTeX-стрелка (math-mode, не зависит от шрифта).
# Зеркало dirLabel() в chapter_render.js (↑/↓/→).
_DIR_TEX = {"rising": r"$\uparrow$", "falling": r"$\downarrow$", "stable": r"$\rightarrow$"}


def _obs_quality_text_en(snap: dict, ru_text: str) -> str:
    """EN-версия авто-текста «Качественная оценка» блока наблюдения.

    Текст генерируется визардом и хранится в comment по-русски. Здесь он
    ПЕРЕСОБИРАЕТСЯ по-английски из тех же метрик снапшота (пересчёта из сырых
    данных нет). Если текст не машинный (оператор написал свой) — возвращаем
    как есть: переводить авторский текст нельзя.
    """
    if not ru_text.startswith("Этап наблюдения зафиксирован по данным датчиков"):
        return ru_text
    g = lambda k: snap.get(k)
    def f(v, d=2):
        try:
            return f"{float(v):.{d}f}"
        except (TypeError, ValueError):
            return "—"
    parts = []
    parts.append(
        f"The observation stage is recorded from UniTool sensor data from "
        f"{g('date_from') or g('period_from') or '—'} to "
        f"{g('date_to') or g('period_to') or '—'}, duration "
        f"{g('duration_label') or (str(g('duration_days') or g('days') or '—') + ' days')}."
    )
    parts.append(
        f"Baseline parameters: Q median {f(g('flow_median'))} 10³ m³/day, "
        f"ΔP median {f(g('dp_median'))} kgf/cm², RBD {f(g('utilization_pct'), 1)}%, "
        f"operating hours {g('working_hours') if g('working_hours') is not None else '—'} "
        f"of {g('hours_with_data') if g('hours_with_data') is not None else '—'}."
    )
    tr_words = []
    for name, key, unit in (("Q", "q_trend", "10³ m³/day"), ("ΔP", "dp_trend", "kgf/cm²")):
        tr = snap.get(key) or {}
        try:
            slope = float(tr.get("slope_per_day") or 0)
        except (TypeError, ValueError):
            continue
        if abs(slope) < 0.01:
            continue
        word = {"up": "rise", "down": "decline"}.get(tr.get("direction"), "stable")
        tr_words.append(f"{name}: {word} {slope:+.3f} {unit}/day")
    parts.append(("Dynamics: " + "; ".join(tr_words) + ".") if tr_words
                 else "The parameters changed insignificantly over the period --- the regime is stable.")
    return " ".join(parts)


def _format_observation_rfc_block(b: dict, *, render_charts: bool = True,
                                  report_lang: str = "ru") -> dict:
    """Готовит RFC-блоки наблюдения (observation_baseline/period/segment) под LaTeX §3.4.

    Зеркало chapter_render.js::_buildObservationBlockHtml — те же таблицы и строки,
    что в HTML (инвариант PARITY). Графики: Plotly-PNG (id prev-{id}-obs-metrics/
    -obs-ts/-obs-cmp/-obs-seg, снимаются роутером тем же renderChapter) с
    matplotlib-фолбэком (observation_chart_renderer) при сбое headless-браузера.
    """
    from backend.services.daily_report_service import _tex_escape, TEMP_DIR, _ensure_dirs
    import json as _json

    raw_snap = b.get("data_snapshot")
    if isinstance(raw_snap, str):
        try:
            snap = _json.loads(raw_snap)
        except Exception:
            snap = {}
    else:
        snap = raw_snap or {}
    raw_p = b.get("params")
    if isinstance(raw_p, str):
        try:
            p = _json.loads(raw_p)
        except Exception:
            p = {}
    else:
        p = raw_p or {}

    parts = p.get("parts") or {}

    def part_on(key: str) -> bool:
        return parts.get(key, True)

    kind = b.get("kind") or ""
    block_id = b.get("block_id") or b.get("id") or "x"
    m = snap.get("metrics") or {}
    period = snap.get("period") or {}

    def _mv(metric: str, stat: str):
        return (m.get(metric) or {}).get(stat)

    def _dir(metric: str) -> str:
        return _DIR_TEX.get((m.get(metric) or {}).get("direction"), "")

    out: dict = {
        "block_id": block_id,
        "kind": kind,
        "title": _tex_escape(str(b.get("title") or "")),
        "date_from": _tex_escape(str(period.get("from") or snap.get("date_from") or "—")),
        "date_to": _tex_escape(str(period.get("to") or snap.get("date_to") or "—")),
        "days": period.get("days") or snap.get("days") or 0,
        "parts": parts,
        "block_status": snap.get("block_status") or "ok",
    }

    # Вступительный / заключительный текст оператора
    out["prefix_note"] = _tex_escape(str(p.get("prefix_note") or "").strip()) if part_on("prefix_note") else ""
    out["suffix_note"] = _tex_escape(str(p.get("suffix_note") or "").strip()) if part_on("suffix_note") else ""
    desc_raw = str(snap.get("description") or b.get("comment") or "").strip()
    if _en and desc_raw:
        desc_raw = _obs_quality_text_en(snap, desc_raw)
    out["description_paragraphs"] = (
        [_tex_escape(ln) for ln in desc_raw.split("\n") if ln.strip()]
        if part_on("description") else []
    )

    # ── Качество данных ──
    q = snap.get("quality") or {}
    qm = q.get("metrics") or {}
    out["show_quality"] = bool(part_on("quality") and qm)
    out["coverage_pct_fmt"] = _fmt_num(qm.get("coverage_pct"), 1)
    out["gap_count"] = qm.get("gap_count") or 0
    out["days_with_data"] = qm.get("days_with_data") or 0

    # ── Флаги ──
    flags = snap.get("flags") or {}
    out["flags_list"] = (
        [_tex_escape(str(k)) for k, v in flags.items() if v] if part_on("flags") else []
    )

    # ── baseline: расширенная таблица метрик (Q/ΔP/Pуст/Pшлейф + простой) ──
    out["show_metrics_baseline"] = bool(kind == "observation_baseline" and part_on("metrics_table"))
    if out["show_metrics_baseline"]:
        out["b_q"] = {k: _fmt_num(_mv("q", k), 2) for k in ("mean", "median", "min", "max")}
        out["b_q_dir"] = _dir("q")
        out["b_dp"] = {k: _fmt_num(_mv("dp", k), 2) for k in ("mean", "median", "min", "max")}
        out["b_dp_dir"] = _dir("dp")
        out["b_ptube"] = {k: _fmt_num(_mv("p_tube", k), 2) for k in ("mean", "median", "min", "max")}
        out["b_ptube_dir"] = _dir("p_tube")
        out["b_pline"] = {k: _fmt_num(_mv("p_line", k), 2) for k in ("mean", "median", "min", "max")}
        out["b_pline_dir"] = _dir("p_line")
        dt = m.get("downtime") or {}
        out["has_downtime"] = dt.get("total_hours") is not None
        out["downtime_hours_fmt"] = _fmt_num(dt.get("total_hours"), 1)
        out["downtime_pct_fmt"] = _fmt_num(dt.get("downtime_pct_of_period"), 1)

    # ── period: таблица метрик (среднее/медиана) ──
    out["show_metrics_period"] = bool(kind == "observation_period" and part_on("metrics_table"))
    if out["show_metrics_period"]:
        out["p_q_mean_fmt"] = _fmt_num(_mv("q", "mean"), 2)
        out["p_q_med_fmt"] = _fmt_num(_mv("q", "median"), 2)
        out["p_ptube_med_fmt"] = _fmt_num(_mv("p_tube", "median"), 2)
        out["p_pline_med_fmt"] = _fmt_num(_mv("p_line", "median"), 2)
        out["p_dp_mean_fmt"] = _fmt_num(_mv("dp", "mean"), 2)
        out["p_dp_med_fmt"] = _fmt_num(_mv("dp", "median"), 2)
        dt = m.get("downtime") or {}
        out["p_downtime_hours_fmt"] = _fmt_num(dt.get("total_hours"), 1)
        out["p_downtime_pct_fmt"] = _fmt_num(dt.get("downtime_pct_of_period"), 1)

    # ── period: сравнение с baseline (B1) ──
    comparisons = snap.get("comparisons") or {}
    cmp_b1 = comparisons.get("with_b1") or {}
    # Ключи дельт snapshot: p_tube_mean / p_line_mean / dp_mean / q_mean (каждый {abs, pct}).
    _en = (report_lang == "en")
    _CMP_KEYS = [
        ("p_tube_mean", r"$P_\text{wh}$" if _en else r"$P_\text{уст}$"),
        ("p_line_mean", r"$P_\text{line}$" if _en else r"$P_\text{лин}$"),
        ("dp_mean", r"$\Delta P$"), ("q_mean", "$Q$"),
    ]
    out["cmp_b1_rows"] = []
    if part_on("comparison_with_b1") and cmp_b1.get("status") == "ok":
        deltas = cmp_b1.get("deltas") or {}
        for k, label in _CMP_KEYS:
            dv = deltas.get(k)
            if not dv:
                continue
            pct = dv.get("pct")
            arrow = _DIR_TEX["rising"] if (pct or 0) > 0 else (_DIR_TEX["falling"] if (pct or 0) < 0 else _DIR_TEX["stable"])
            out["cmp_b1_rows"].append({
                "label": label,
                "abs_fmt": _fmt_num(dv.get("abs"), 2),
                "pct_fmt": _fmt_num(pct, 1),
                "arrow": arrow,
            })
    # ── period: сравнение с заказчиком ──
    cmp_cust = comparisons.get("with_customer") or {}
    out["show_cmp_customer"] = bool(
        part_on("comparison_with_customer")
        and cmp_cust and (cmp_cust.get("q_delta_pct") is not None or cmp_cust.get("dp_delta_pct") is not None)
    )
    out["cmp_cust_q_fmt"] = _fmt_num(cmp_cust.get("q_delta_pct"), 1)
    out["cmp_cust_dp_fmt"] = _fmt_num(cmp_cust.get("dp_delta_pct"), 1)

    # ── Диагностика (общая для period/segment) — коды verdict → читаемый текст ──
    # Шумовые вердикты (match/no_significant_change/stable/insufficient_data) скрываем,
    # показываем только содержательные расхождения/улучшения.
    _VERDICT_RU = ({
        "diverge": "divergence", "improvement": "improvement",
        "partial_match": "partial match",
    } if _en else {
        "diverge": "расхождение", "improvement": "улучшение",
        "partial_match": "частичное совпадение",
    })
    _DIAG_TGT_RU = ({
        "q_mean": "flow rate Q", "q": "flow rate Q", "p_tube_mean": "P wellhead",
        "p_tube": "P wellhead", "p_line_mean": "P flowline", "p_line": "P flowline",
        "dp_mean": "differential", "dp": "differential", "shutdown_pct": "downtime",
        "cv_p_tube": "P stability",
    } if _en else {
        "q_mean": "дебит Q", "q": "дебит Q", "p_tube_mean": "P устье", "p_tube": "P устье",
        "p_line_mean": "P шлейф", "p_line": "P шлейф", "dp_mean": "перепад",
        "dp": "перепад", "shutdown_pct": "простой", "cv_p_tube": "стабильность P",
    })
    _DIAG_CTX_RU = ({"vs_b1": "relative to B1", "vs_customer": "relative to UzKorGaz"} if _en
                    else {"vs_b1": "относительно B1", "vs_customer": "относительно УзКорГаз"})
    diag = snap.get("diagnostics") or []
    diag_lines = []
    if part_on("diagnostics"):
        for d in diag:
            ru = _VERDICT_RU.get(d.get("verdict"))
            if not ru:
                continue
            tgt = _DIAG_TGT_RU.get(d.get("target"), str(d.get("target") or ""))
            ctx = _DIAG_CTX_RU.get(d.get("context"), "")
            mag = d.get("magnitude")
            mag_s = f" ({mag:+.1f}%)" if isinstance(mag, (int, float)) else ""
            diag_lines.append(_tex_escape(f"{tgt} {ctx}: {ru}{mag_s}".strip()))
    out["diagnostics"] = diag_lines

    # ── segment: таблица сегментов ──
    segments = snap.get("segments") or []
    out["segments_rows"] = []
    if kind == "observation_segment" and part_on("segments_table"):
        for i, s in enumerate(segments):
            out["segments_rows"].append({
                "num": s.get("num") or (i + 1),
                "start": _tex_escape(str(s.get("start_date") or "—")),
                "end": _tex_escape(str(s.get("end_date") or "—")),
                "q_fmt": _fmt_num(s.get("mean_q"), 2),
                "dp_fmt": _fmt_num(s.get("mean_dp"), 2),
                "dir": _DIR_TEX.get(s.get("direction"), "—"),
            })
    # ── segment: точки перелома ──
    changepoints = snap.get("changepoints") or []
    out["changepoints"] = []
    if kind == "observation_segment" and part_on("changepoints"):
        for cp in changepoints:
            mag = cp.get("magnitude_pct")
            mag_fmt = (f"{mag:+.1f}\\%" if isinstance(mag, (int, float)) else "—")
            out["changepoints"].append({
                "date": _tex_escape(str(cp.get("date") or "—")),
                "mag": mag_fmt,
            })

    # ── Графики: matplotlib-фолбэк (Plotly-PNG приоритетнее, ключи в шаблоне) ──
    out["chart_metrics"] = out["chart_ts"] = out["chart_cmp"] = out["chart_seg"] = None
    if render_charts:
        try:
            from backend.services import observation_chart_renderer as _ocr
            _ensure_dirs()
            base = (TEMP_DIR / f"obs_rfc_{block_id}").resolve()
            if kind == "observation_baseline" and part_on("chart_metrics"):
                pth = f"{base}_metrics.png"
                _ocr.render_baseline_chart(snap, pth)
                out["chart_metrics"] = pth
            elif kind == "observation_period":
                if part_on("chart_timeseries"):
                    pth = f"{base}_ts.png"
                    _ocr.render_period_timeseries_chart(snap, pth)
                    out["chart_ts"] = pth
                # chart_compare_b1 НЕ рендерим: snapshot хранит только дельты
                # {abs, pct} без абсолютных baseline/current → HTML-график тоже
                # не строится (deltas[k].baseline_value=null). Паритет: сравнение
                # с B1 показывается ТАБЛИЦЕЙ (cmp_b1_rows) в HTML и PDF.
            elif kind == "observation_segment" and part_on("chart_segments"):
                pth = f"{base}_seg.png"
                _ocr.render_segment_chart(snap, pth)
                out["chart_seg"] = pth
        except Exception:
            log.exception("observation rfc block matplotlib fallback failed for block %s", block_id)

    return out


# Тексты _format_segment_analysis_for_observation по языку (report_lang) —
# заголовок периода/таблицы сегментов + шапка колонок (см. GLOSSARY_report_en.md).
_SEG_TABLE_L = {
    "ru": {
        "period_line": r"{\footnotesize \textit{Период: %s~--~%s, сегментов: %d.}}",
        "caption": r"{\scriptsize \textbf{Табл.~3.4.}\ Характеристики выделенных режимов работы скважины.}",
        "header": (
            r"\multicolumn{1}{|c|}{\textbf{\#}} & \multicolumn{1}{c|}{\textbf{Тип}} & "
            r"\multicolumn{1}{c|}{\textbf{Период}} & \multicolumn{1}{c|}{\textbf{$Q$ ср}} & "
            r"\multicolumn{1}{c|}{\textbf{Тренд}} & \multicolumn{1}{c|}{\textbf{$\Delta$\%}} & "
            r"\multicolumn{1}{c|}{\textbf{Раб\%}} & \multicolumn{1}{c|}{\textbf{$P_{\text{у}}$}} & "
            r"\multicolumn{1}{c|}{\textbf{$P_{\text{шл}}$}} & \multicolumn{1}{c|}{\textbf{$\Delta P$}} \\"
        ),
    },
    "en": {
        "period_line": r"{\footnotesize \textit{Period: %s~--~%s, segments: %d.}}",
        "caption": r"{\scriptsize \textbf{Table~3.4.}\ Characteristics of the identified well operating modes.}",
        "header": (
            r"\multicolumn{1}{|c|}{\textbf{No.}} & \multicolumn{1}{c|}{\textbf{Type}} & "
            r"\multicolumn{1}{c|}{\textbf{Period}} & \multicolumn{1}{c|}{\textbf{$Q$ avg}} & "
            r"\multicolumn{1}{c|}{\textbf{Trend}} & \multicolumn{1}{c|}{\textbf{$\Delta$\%}} & "
            r"\multicolumn{1}{c|}{\textbf{Op.\%}} & \multicolumn{1}{c|}{\textbf{$P_{\text{wh}}$}} & "
            r"\multicolumn{1}{c|}{\textbf{$P_{\text{fl}}$}} & \multicolumn{1}{c|}{\textbf{$\Delta P$}} \\"
        ),
    },
}


def _format_segment_analysis_for_observation(
    b: dict, *, render_charts: bool = True, report_profile: str = "full",
    brief_segments: bool = True, report_lang: str = "ru",
) -> dict:
    """Готовит блок kind='segment_analysis' под LaTeX для §3.4.

    Заголовок и график (Plotly `segprev-{id}-qchart` / matplotlib-фолбэк) рисует
    шаблон §3.4 — здесь только текстовая часть: период + широкая таблица сегментов
    (tabularx на всю ширину) + описания всех сегментов + сводка. Паритет с HTML
    (chapter_render.js): те же колонки и тот же текст descriptions из snapshot.

    report_profile="brief": описания сегментов словами и итоговый вывод гасятся —
    остаются только график и таблица (требование заказчика, TZ_brief_report.md §1.1a).

    report_profile="brief" + brief_segments=True (умолчание): вместо полной
    широкой таблицы сегментов — компактная сводная статистика (график остаётся
    неизменным). brief_segments=False: раздел целиком скрывается гейтом
    в _attached_blocks.tex (эта функция всё равно вызывается, её результат
    просто не попадает в PDF) — сюда не нужно проваливаться отдельной веткой.

    report_lang: "ru" (умолчание) | "en" — заголовок/шапка таблицы из _SEG_TABLE_L,
    метки типов сегмента из _seg_type_labels(), сводка brief из _seg_brief_summary_lines.
    """
    from backend.services.daily_report_service import _tex_escape, TEMP_DIR, _ensure_dirs

    L = _SEG_TABLE_L.get(report_lang, _SEG_TABLE_L["ru"])
    seg_labels = _seg_type_labels(report_lang)
    snap = b.get("data_snapshot") or {}
    block_id = b.get("block_id") or 0
    title = str(b.get("title") or "")
    # Глава «Периоды» → новые формулировки раздела (интро в шаблоне по ab.is_period,
    # заголовок описаний ниже). Наблюдение/Адаптация — прежний текст.
    is_period = (b.get("params") or {}).get("chapter") == "period"

    segs = snap.get("segments_extended") or snap.get("segments") or []
    period = snap.get("period") or {}
    pf = str(period.get("from") or snap.get("date_from") or "?")
    pt = str(period.get("to") or snap.get("date_to") or "?")
    interp = snap.get("interpretation") or {}
    descriptions = interp.get("descriptions") or []
    # Описания заморожены по-русски: для EN пересобираем из тех же сегментов
    # (как в §2.2 главы «Заказчик»), пересчёта из сырых данных нет.
    if report_lang == "en" and descriptions:
        try:
            from backend.services.segment_descriptions import build_rich_descriptions
            _d_en = build_rich_descriptions(snap, "en")
            if _d_en:
                descriptions = _d_en
        except Exception:
            log.exception("segment descriptions(en) failed")
    summary = str(interp.get("summary") or "")

    def _f(v, d=2):
        try:
            return f"{float(v):.{d}f}"
        except (TypeError, ValueError):
            return "—"

    def _sg(v, d=3):
        try:
            return f"{float(v):+.{d}f}"
        except (TypeError, ValueError):
            return "—"

    # matplotlib-график как фолбэк (если Plotly-снимок не получился)
    seg_chart_path = None
    if render_charts:
        try:
            from backend.services.observation_chart_renderer import render_segment_analysis_chart
            _ensure_dirs()
            abs_path = str((TEMP_DIR / f"seg_obs_{block_id}.png").resolve())
            render_segment_analysis_chart(snap, abs_path)
            seg_chart_path = abs_path
        except Exception:
            log.exception("segment_analysis matplotlib chart failed for block %s", block_id)

    lines: list[str] = []
    lines.append(
        L["period_line"] % (_tex_escape(pf), _tex_escape(pt), len(segs))
    )
    lines.append("")

    # Решение заказчика: в сокращённом отчёте нужны И таблица
    # «Характеристики выделенных режимов работы скважины», И сводная
    # статистика по сегментам. Таблица печатается всегда (_brief_summary=False),
    # сводка добавляется ниже отдельным блоком.
    _brief_summary = False
    _brief_add_summary = bool(segs) and report_profile == "brief" and brief_segments

    # Широкая таблица сегментов (на всю ширину страницы)
    if segs and not _brief_summary:
        lines.append(L["caption"])
        lines.append(r"\vspace{0.15em}")
        lines.append("")
        # Item 3/9/10: № и Тип — узкие; Период — фикс. ширина (даты в одну строку);
        # числовые столбцы — вправо (RaggedLeft X); заголовки — по центру (multicolumn).
        # C{}/P{} из преамбулы вшивают \footnotesize → даты не влезли бы в 2.6см
        # (нужен scriptsize). Поэтому фикс-колонки задаём явно с \scriptsize.
        lines.append(r"{\scriptsize")
        lines.append(
            r"\begin{tabularx}{\textwidth}"
            r"{|>{\centering\arraybackslash\scriptsize}m{0.45cm}"
            r"|>{\RaggedRight\arraybackslash\scriptsize}m{1.5cm}"
            r"|>{\centering\arraybackslash\scriptsize}m{2.6cm}"
            r"|*{7}{>{\RaggedLeft\arraybackslash}X|}}"
        )
        lines.append(r"\hline")
        lines.append(L["header"])
        lines.append(r"\hline")
        for s in segs:
            num = s.get("num", "?")
            label = seg_labels.get(
                s.get("type") or s.get("segment_type") or "unknown",
                s.get("type") or "",
            )
            per = "%s--%s" % (
                _tex_escape(str(s.get("start") or s.get("start_date") or "?")),
                _tex_escape(str(s.get("end") or s.get("end_date") or "?")),
            )
            slope = s.get("slope_total")
            if slope is None:
                slope = s.get("slope")
            lines.append(
                f"{num} & {_tex_escape(label)} & {per} & "
                f"{_f(s.get('mean_q') if s.get('mean_q') is not None else s.get('mean_value'))} & "
                f"{_sg(slope)} & {_f(s.get('change_pct'), 0)} & {_f(s.get('working_pct'), 0)} & "
                f"{_f(s.get('mean_p_wellhead'))} & {_f(s.get('mean_p_flowline'))} & "
                f"{_f(s.get('mean_dp'))} \\\\"
            )
            lines.append(r"\hline")
        lines.append(r"\end{tabularx}}")
        lines.append("")
    elif _brief_summary:
        lines.extend(_seg_brief_summary_lines(segs, lang=report_lang))

    # Описание сегментов (тот же текст, что в HTML — interpretation.descriptions)
    # ТЗ п.14: увеличен вертикальный интервал между описаниями (\smallskip → \medskip).
    # brief: описания словами гасятся — «если сегментный анализ то график, таблица,
    # без описаний словами» (TZ_brief_report.md §1.1a).
    if descriptions and report_profile != "brief":
        lines.append(r"\vspace{0.3em}")
        if report_lang == "en":
            _desc_title = ("Characteristics of operating modes by segment" if is_period
                           else "Segment descriptions")
        else:
            _desc_title = ("Характеристика режимов работы по сегментам" if is_period
                           else "Описание сегментов")
        lines.append(r"{\footnotesize \textbf{%s (%d):}\par" % (_desc_title, len(descriptions)))
        for d in descriptions:
            lines.append(r"\medskip " + _tex_escape(str(d)) + r"\par")
        lines.append("}")
        lines.append("")

    # ТЗ п.8: общий вывод по сегментам (число, преобладающие типы, тенденции).
    # Парность с HTML (_segSummaryText). interp.summary в текущей версии не
    # генерируется → считаем из segs; если summary задан явно — используем его.
    # Сводная статистика по сегментам (краткий отчёт) — после таблицы.
    if _brief_add_summary:
        lines.append(r"\vspace{0.2em}")
        lines.extend(_seg_brief_summary_lines(segs, report_lang))

    # Вывод по сегментам нужен и в сокращённом отчёте (решение заказчика).
    # summary приходит из снапшота и сгенерирован по-русски (segment_result.html).
    # Для EN не переводим замороженный текст, а пересобираем вывод из тех же
    # сегментов по-английски.
    seg_sum = (_seg_summary_text(segs, "en") if report_lang == "en"
               else (summary or _seg_summary_text(segs, report_lang)))
    if seg_sum:
        lines.append(r"\vspace{0.2em}")
        lines.append(r"{\footnotesize \textbf{" + _L("Вывод по сегментам:", report_lang) + "} " + _tex_escape(seg_sum) + "}")

    latex_content = "\n".join(lines)

    return {
        "block_id": block_id,
        "title": _tex_escape(title),
        "kind": "segment_analysis",
        "is_period": is_period,  # шаблон: новый интро раздела для главы «Периоды»
        "seg_chart_path": seg_chart_path,
        "latex_content": latex_content,
        "_chart_paths": [seg_chart_path] if seg_chart_path else [],
    }


def _format_segment_comparison_for_observation(b: dict, *, render_charts: bool = True,
                                               report_lang: str = "ru") -> dict:
    """Готовит блок kind='segment_comparison' под LaTeX для §3.4.

    Использует render_segment_comparison() из observation_chapter_renderer.
    """
    from backend.services.daily_report_service import _tex_escape, TEMP_DIR, _ensure_dirs
    from backend.services.observation_chapter_renderer import (
        render_segment_comparison, RenderContext,
    )

    snap = b.get("data_snapshot") or {}
    p = b.get("params") or {}
    block_id = b.get("block_id") or 0

    _ensure_dirs()
    output_dir = str(TEMP_DIR)

    ctx = RenderContext(
        output_dir=output_dir,
        block_id=block_id,
        title=str(b.get("title") or ""),
        block_status="ok",
        skip_figures=not render_charts,
        parts=p.get("parts") or {},
        prefix_note=p.get("prefix_note") or "",
        suffix_note=p.get("suffix_note") or "",
        comment=str(b.get("comment") or ""),
    )

    try:
        result = render_segment_comparison(snap, ctx)
        latex_content = result.latex
        chart_paths = [fig.absolute_path for fig in result.figures]
    except Exception:
        log.exception("segment_comparison render failed for block %s", block_id)
        latex_content = f"\\textit{{Ошибка рендера блока {block_id}}}"
        chart_paths = []

    return {
        "block_id": block_id,
        "title": _tex_escape(str(b.get("title") or "")),
        "kind": "segment_comparison",
        "latex_content": latex_content,
        "_chart_paths": chart_paths,
    }


# Пороги вердикта эффективности по приросту суточной добычи ΔQ = Q(R★) − Q(B2),
# тыс.м³/сут. ОБЯЗАНЫ совпадать с порогами в chapter_render.js (инвариант PARITY).
EFF_DQ_GOOD = 3.0   # ≥ — технологический эффект значительный, продолжить работы
EFF_DQ_MIN = 1.0    # ≥ — эффект есть, но экономически нецелесообразно; |·|< — незначимый
EFF_BORDER_TOL = 0.5  # допуск «на границе»: порог−допуск ≤ ΔQ(R) < порог → borderline
EFF_CHOKE_MAX = 10.0  # мм: штуцер меньше — к borderline добавляется абзац об увеличении

# Предварительное экспертное заключение об эффективности работ (рекомендательное).
# ЗЕРКАЛО: backend/static/js/chapter_render.js (EFF_EXPERT_VERDICTS / EFF_EXTERNAL_NOTE /
# _effAutoVerdict). Менять — в обоих местах (инвариант PARITY HTML/PDF).
# Названия этапа для подстановки в текст «эффективность не подтверждена».
EFF_STAGE_WORDS = {
    "ru": {"adapt":  {"nom": "этапа адаптации", "gen": "период адаптации"},
           "period": {"nom": "отчётного периода", "gen": "отчётный период"}},
    "en": {"adapt":  {"nom": "the adaptation stage", "gen": "the adaptation period"},
           "period": {"nom": "the reporting period", "gen": "the reporting period"}},
}

EFF_EXPERT_VERDICTS = {
    "effective": {"title": "Работы эффективны", "text": (
        "Работы демонстрируют устойчивую положительную эффективность. Полученный "
        "технологический и экономический эффект подтверждает целесообразность дальнейшего "
        "применения технологии. Рекомендуется продолжить работы в текущем режиме с "
        "последующим мониторингом показателей.")},
    "reduced": {"title": "Эффективность снижена", "text": (
        "Наблюдается снижение эффективности проводимых мероприятий по сравнению с "
        "предыдущими периодами. Целесообразно продолжить работы с анализом причин снижения "
        "эффективности и рассмотрением возможности корректировки технологических параметров "
        "(режимов дозирования, периодичности обработки, выбора реагента и др.). При "
        "отсутствии положительной динамики по результатам последующего наблюдения может быть "
        "рассмотрена корректировка либо временная приостановка работ.")},
    "insufficient": {"title": "Недостаточная эффективность", "text": (
        "Полученные результаты не позволяют подтвердить экономическую целесообразность "
        "дальнейшего проведения работ в текущем режиме. Рекомендуется провести дополнительный "
        "анализ причин низкой эффективности и рассмотреть возможность временной приостановки "
        "работ по данной скважине с сохранением наблюдения за её эксплуатационными "
        "показателями. Окончательное решение принимается ответственным специалистом.")},
    # Факт ниже базы по ОБОИМ показателям (среднее и медиана). Формулировка
    # намеренно обтекаемая: утверждать «экономически нецелесообразно» по одному
    # периоду нельзя, а отрицательный «дополнительный объём» не выводим вовсе.
    "not_confirmed": {"title": "Эффективность не подтверждена", "text": (
        "По результатам {stage} не получено достаточных оснований для подтверждения "
        "эффективности технологии в текущих условиях эксплуатации. Среднесуточный дебит "
        "за {stage_gen} не превысил уровень, зафиксированный на этапе наблюдения, "
        "вследствие чего ожидаемый технологический эффект в рамках рассматриваемого "
        "периода не подтверждён. Полученные результаты свидетельствуют о необходимости "
        "дополнительного анализа факторов, влияющих на работу скважины, и уточнения "
        "дальнейшей стратегии проведения работ.")},
    "nodata": {"title": "Недостаточно данных", "text": (
        "Имеющихся данных недостаточно для достоверной оценки эффективности технологии. "
        "Рекомендуется продолжить наблюдение и выполнить повторную оценку после накопления "
        "необходимого объёма статистических данных.")},
    # Только глава «Адаптация»: средний R < порог, но оптимум R★ ≥ порог → потенциал есть.
    # text — шаблон с подстановками {..} (см. _eff_fill_text).
    # Структура: 1) стабильное окно, 2) переходные процессы, 3) статистика добычи.
    "potential": {"title": "Нестабильный положительный эффект", "text": (
        "В ходе адаптации выделено стабильное окно работы ({opt_days} сут., {opt_pct}% времени "
        "периода) с приростом дебита {dq_opt} тыс.м³/сут относительно режима наблюдения, "
        "что превышает установленный порог значимости. "
        "Период адаптации включает переходные процессы: вывод скважины на установившийся "
        "режим, подбор оптимального ПАВ и режима дозирования. В связи с этим средние "
        "показатели за весь период не являются репрезентативной оценкой потенциала технологии. "
        "За период добыто {ad_cum} тыс.м³, прирост относительно наблюдения составил "
        "{dq_R_avg} тыс.м³/сут (медиана {dq_R_med} тыс.м³/сут). "
        "Скважина демонстрирует потенциал к устойчивой работе при поддержании выявленного "
        "режима. Рекомендуется продолжить работы с ориентацией на параметры оптимального "
        "режима и последующим мониторингом показателей для подтверждения стабильности эффекта.")},
    # Факт на границе порога, но оптимум порог превышает.
    # text — для Периодов, text_adapt — для Адаптации (другой порядок абзацев).
    # text/extra — шаблоны с подстановками {..} (см. _eff_fill_text).
    "borderline": {"title": "Работы эффективны в оптимальном режиме",
     # --- Периоды: сначала факт за период, потом оптимальное окно ---
     "text": (
        "Достигнутый прирост среднего дебита за период составил {dq_R_avg} тыс.м³/сут "
        "(медиана {dq_R_med} тыс.м³/сут) — несколько ниже установленного порога значимости. "
        "При этом в рамках периода выделен оптимальный режим работы ({opt_from} — "
        "{opt_to}, не менее {opt_pct}% времени) с приростом {dq_opt} тыс.м³/сут, что "
        "превышает установленный порог. Это указывает на наличие технологического потенциала: "
        "при поддержании режима, соответствующего выделенному оптимальному интервалу, "
        "эффективность работ достигает целевого уровня. Целесообразно продолжить работы с "
        "ориентацией на параметры оптимального режима и последующим мониторингом показателей."),
     # --- Адаптация: 1) стабильное окно, 2) переходные процессы, 3) статистика ---
     "text_adapt": (
        "В рамках периода адаптации выделен оптимальный режим работы ({opt_from} — "
        "{opt_to}, {opt_days} сут., {opt_pct}% времени периода) с приростом дебита "
        "{dq_opt} тыс.м³/сут относительно режима наблюдения, что превышает установленный "
        "порог значимости. "
        "Период адаптации включает переходные процессы: вывод скважины на установившийся "
        "режим, подбор оптимального ПАВ и режима дозирования. "
        "За период добыто {ad_cum} тыс.м³, прирост относительно наблюдения составил "
        "{dq_R_avg} тыс.м³/сут (медиана {dq_R_med} тыс.м³/сут) — несколько ниже порога, "
        "что объясняется влиянием переходных процессов. "
        "Скважина демонстрирует технологический потенциал: при поддержании режима, "
        "соответствующего выделенному оптимальному интервалу, эффективность работ достигает "
        "целевого уровня. Целесообразно продолжить работы с ориентацией на параметры "
        "оптимального режима."),
     "extra": (
        "Дополнительно: при текущем диаметре штуцера {choke} мм и подтверждённом положительном "
        "эффекте может быть рассмотрено увеличение диаметра штуцера при соответствующей "
        "оптимизации режима дозирования реагента — с целью реализации выявленного потенциала "
        "по дебиту. Решение принимается по согласованию с ответственным специалистом.")},
}
EFF_EXTERNAL_NOTE = (
    "При оценке результатов необходимо учитывать влияние внешних производственных факторов, "
    "которые могли временно повлиять на эксплуатационные показатели скважины и не связаны "
    "непосредственно с эффективностью применяемой технологии. В связи с этим выводы по "
    "отчётному периоду следует рассматривать с учётом указанных обстоятельств.")
EFF_SUPPLY_DELAY_NOTE = (
    "Наблюдается снижение эффективности проводимых мероприятий по сравнению с предыдущими "
    "периодами, обусловленное вынужденным ограничением дозирования вследствие задержки поставки "
    "химических реагентов. Для восстановления достигнутых показателей эффективности целесообразно "
    "возобновить работы по дозированию в полном объёме после поступления реагентов на склад.")

# EN-версии оговорок (report_lang="en"). Правятся синхронно с RU выше.
EFF_EXTERNAL_NOTE_EN = (
    "When assessing the results, the influence of external production factors should be taken "
    "into account: they may have temporarily affected the operating indicators of the well and "
    "are not directly related to the effectiveness of the technology applied. The conclusions "
    "for the reporting period should therefore be considered in the light of these circumstances.")
EFF_SUPPLY_DELAY_NOTE_EN = (
    "A decrease in the effectiveness of the measures is observed compared with previous periods, "
    "caused by a forced restriction of dosing due to a delay in the supply of chemical reagents. "
    "To restore the effectiveness achieved, it is advisable to resume dosing in full once the "
    "reagents have been received at the warehouse.")

# EN-вариант EFF_EXPERT_VERDICTS (report_lang="en") — те же ключи/плейсхолдеры
# {..}, перевод по GLOSSARY_report_en.md. Менять синхронно с RU-версией выше.
EFF_EXPERT_VERDICTS_EN = {
    "effective": {"title": "Treatment is effective", "text": (
        "The treatment demonstrates sustained positive effectiveness. The technological "
        "and economic effect obtained confirms the feasibility of continued application of "
        "the technology. It is recommended to continue operations in the current mode with "
        "subsequent monitoring of indicators.")},
    "reduced": {"title": "Reduced effectiveness", "text": (
        "A decrease in the effectiveness of the measures carried out is observed compared "
        "to previous periods. It is advisable to continue operations while analysing the "
        "causes of the reduced effectiveness and considering adjustment of technological "
        "parameters (dosing regime, treatment frequency, reagent selection, etc.). If no "
        "positive dynamics are observed following further monitoring, an adjustment or "
        "temporary suspension of operations may be considered.")},
    "insufficient": {"title": "Insufficient effectiveness", "text": (
        "The results obtained do not confirm the economic feasibility of continuing "
        "operations in the current mode. It is recommended to carry out further analysis "
        "of the causes of low effectiveness and consider a temporary suspension of "
        "operations on this well while continuing to monitor its operating indicators. "
        "The final decision is made by the responsible specialist.")},
    "not_confirmed": {"title": "Effectiveness not confirmed", "text": (
        "The results of {stage} do not provide sufficient grounds to confirm the "
        "effectiveness of the technology under the current operating conditions. The "
        "average daily flow rate over {stage_gen} did not exceed the level recorded during "
        "the observation stage, therefore the expected technological effect has not been "
        "confirmed within the period under review. The results indicate the need for "
        "additional analysis of the factors affecting well performance and for refining "
        "the further strategy of the works.")},
    "nodata": {"title": "Insufficient data", "text": (
        "The available data are insufficient for a reliable assessment of the technology's "
        "effectiveness. It is recommended to continue monitoring and repeat the assessment "
        "once a sufficient volume of statistical data has been accumulated.")},
    "potential": {"title": "Unstable positive effect", "text": (
        "During adaptation a stable operating window ({opt_days} days, {opt_pct}% of the "
        "period) was identified with a flow rate increase of {dq_opt} 10³ m³/day relative "
        "to the observation regime, which exceeds the established significance threshold. "
        "The adaptation period includes transient processes: bringing the well to a steady "
        "operating regime, selecting the optimal surfactant and dosing regime. "
        "Accordingly, the average indicators for the whole period are not a representative "
        "estimate of the technology's potential. "
        "Over the period {ad_cum} 10³ m³ were produced; the increase relative to "
        "observation was {dq_R_avg} 10³ m³/day (median {dq_R_med} 10³ m³/day). "
        "The well demonstrates the potential for stable operation if the identified regime "
        "is maintained. "
        "It is recommended to continue the works oriented towards the parameters of the "
        "optimal regime, with subsequent monitoring of the indicators to confirm the "
        "stability of the effect.")},
    "borderline": {"title": "Treatment is effective in the optimal mode", "text": (
        "The increase in the average flow rate achieved over the period amounted to "
        "{dq_R_avg} 10³ m³/day (median {dq_R_med} 10³ m³/day) --- slightly below the "
        "established significance threshold. "
        "At the same time, an optimal operating mode was identified within the period "
        "({opt_from} --- {opt_to}, at least {opt_pct}% of the time) with an increase of "
        "{dq_opt} 10³ m³/day, which exceeds the established threshold. This indicates the "
        "presence of technological potential: if a mode corresponding to the identified "
        "optimal interval is maintained, the effectiveness of the works reaches the target "
        "level. It is advisable to continue the works oriented towards the parameters of "
        "the optimal mode, with subsequent monitoring of the indicators."),
     "text_adapt": (
        "Within the adaptation period an optimal operating mode was identified "
        "({opt_from} --- {opt_to}, {opt_days} days, {opt_pct}% of the period) with a flow "
        "rate increase of {dq_opt} 10³ m³/day relative to the observation regime, which "
        "exceeds the established significance threshold. The adaptation period includes "
        "transient processes: bringing the well to a steady regime, selecting the optimal "
        "surfactant and dosing regime. Over the period {ad_cum} 10³ m³ were produced; the "
        "increase relative to observation was {dq_R_avg} 10³ m³/day (median {dq_R_med} "
        "10³ m³/day) --- slightly below the threshold, which is explained by the influence "
        "of the transient processes. The well demonstrates technological potential: if a "
        "mode corresponding to the identified optimal interval is maintained, the "
        "effectiveness of the works reaches the target level. It is advisable to continue "
        "the works oriented towards the parameters of the optimal mode."),
     "extra": (
        "Additionally: given the current choke diameter of {choke} mm and the confirmed "
        "positive effect, an increase in choke diameter may be considered, with "
        "corresponding optimisation of the reagent dosing regime, in order to realise the "
        "identified flow rate potential. The decision is made in agreement with the "
        "responsible specialist.")},
}

# Заголовки абзацев ("lead") блока «Оценка эффективности» по языку (report_lang).
_EFF_LEAD_L = {
    "ru": {"fact_result": "Фактический результат", "transient": "Переходные режимы",
           "optimal_window": "Оптимальное окно"},
    "en": {"fact_result": "Actual result", "transient": "Transient modes",
           "optimal_window": "Optimal window"},
}

# Нарратив вердикта «Оценка эффективности» (verdict_parts + строки-дельты
# lines_b2/lines_b1) по языку (report_lang). Шаблоны заполняются через
# _eff_fill_text (замена {ключ} — та же механика, что и EFF_EXPERT_VERDICTS).
# RU — эталон (byte-identical исходным f-строкам), EN — перевод целыми фразами.
_EFF_VERDICT_L = {
    "ru": {
        "period_cum": "За {days} сут проведения работ по оптимизации суммарный дебит газа составил ≈ {v} тыс.м³. ",
        "period_daily": "Среднесуточный дебит периода: {mm} тыс.м³/сут.",
        "adapt_cum": "За {days} сут адаптации скважина дала ≈ {v} тыс.м³ газа (накопленная добыча этапа). ",
        "adapt_daily": "Среднесуточный дебит адаптации: {mm} тыс.м³/сут.",
        "mm_avg": "среднее {v}",
        "mm_med": "медиана {v}",
        "delta_avg_part": "среднее {a}→{b} ({sgn} тыс.м³/сут{pct})",
        "delta_med_part": "медиана {a}→{b} ({sgn} тыс.м³/сут{pct})",
        "lbl_obs": "наблюдения (B2)",
        "lbl_uzk": "данных УзКорГаз",
        "lbl_hist": "адаптации (ист.)",
        "lbl_period_tmpl": "периода «{name}»",
        "change_prefix": " Изменение относительно ",
        "change_join": "; относительно ",
        "change_suffix": ".",
        "extra_prod": " Относительно режима наблюдения за этот период дополнительно получено ≈ {v} тыс.м³.",
        "transient": ("Период адаптации включает вывод скважины на установившийся режим, поэтому часть "
                      "периода занимают переходные процессы — средний дебит R занижает достигнутый "
                      "рабочий уровень."),
        "reagent_type_part": "тип: {types}",
        "reagent_interval_part": "средний интервал ≈ {h} сут",
        "reagent_suffix": " В окне выполнено {cnt} вбросов реагента{tail}.",
        "opt_stable": ("Оптимальное окно R★ ({oq} тыс.м³/сут) отличается от среднего "
                       "по периоду ({rq} тыс.м³/сут) незначительно ({pct}%, "
                       "в пределах порога ±{thr}%). Это указывает на устойчивый "
                       "режим работы скважины; подобранный режим дозирования реагента можно "
                       "считать рабочим."),
        "opt_reserve": ("R★ — окно наилучшей фактической работы скважины{days_part}"
                        ": среднесуточный дебит {oq} тыс.м³/сут — на {dsgn} тыс.м³/сут{pct_part}"
                        " выше среднего по периоду. Наличие устойчиво лучшего окна указывает "
                        "на возможный резерв режима — рекомендуется продолжить анализ и поиск "
                        "оптимального режима дозирования."),
        "opt_days_part": " (≈ {d} сут)",
        "opt_pct_part": " ({pct}%)",
        "opt_adapt": ("R★ — окно наилучшей фактической работы скважины в ходе адаптации (реально "
                      "достигнутый максимум, не прогноз). В этом окне среднесуточный дебит составил "
                      "{oq} тыс.м³/сут — на {dsgn} тыс.м³/сут{pct_part}"
                      " выше наблюдения; это показывает устойчиво достижимый уровень режима{tail}"),
        "opt_adapt_good_tail": ". Технологический эффект значительный — рекомендуется продолжить работы.",
        "opt_adapt_plain_tail": ".",
        "line_q": "Дебит Q: {a} → {b} — {sgn} тыс.м³/сут{pct}.",
        "line_dp": "Перепад ΔP: {a} → {b} — {sgn} кгс/см².",
        "line_kiv": "Рабочее время (КИВ): {a}% → {b}% — {sgn} п.п.",
    },
    "en": {
        "period_cum": "Over {days} days of optimisation works, the total gas flow rate amounted to ≈ {v} 10³ m³. ",
        "period_daily": "Average daily flow rate for the period: {mm} 10³ m³/day.",
        "adapt_cum": "Over {days} days of adaptation the well produced ≈ {v} 10³ m³ of gas (cumulative stage output). ",
        "adapt_daily": "Average daily flow rate during adaptation: {mm} 10³ m³/day.",
        "mm_avg": "mean {v}",
        "mm_med": "median {v}",
        "delta_avg_part": "mean {a}→{b} ({sgn} 10³ m³/day{pct})",
        "delta_med_part": "median {a}→{b} ({sgn} 10³ m³/day{pct})",
        "lbl_obs": "observation (B2)",
        "lbl_uzk": "UzKorGaz data",
        "lbl_hist": "adaptation (hist.)",
        "lbl_period_tmpl": "period «{name}»",
        "change_prefix": " Change relative to ",
        "change_join": "; relative to ",
        "change_suffix": ".",
        "extra_prod": " Relative to the observation regime, an additional ≈ {v} 10³ m³ was produced over this period.",
        "transient": ("The adaptation period includes bringing the well to a steady operating regime, so part "
                      "of the period is taken up by transient processes — the average R flow rate understates "
                      "the achieved operating level."),
        "reagent_type_part": "type: {types}",
        "reagent_interval_part": "average interval ≈ {h} days",
        "reagent_suffix": " {cnt} reagent injections were performed within the window{tail}.",
        "opt_stable": ("Optimal window R★ ({oq} 10³ m³/day) differs from the period "
                       "average ({rq} 10³ m³/day) only slightly ({pct}%, "
                       "within the ±{thr}% threshold). This indicates a stable "
                       "well operating regime; the selected reagent dosing regime can be "
                       "considered effective."),
        "opt_reserve": ("R★ is the window of the well's best actual performance{days_part}"
                        ": average daily flow rate {oq} 10³ m³/day — {dsgn} 10³ m³/day{pct_part}"
                        " higher than the period average. The presence of a consistently better window "
                        "indicates a possible regime reserve — it is recommended to continue the analysis "
                        "and search for the optimal dosing regime."),
        "opt_days_part": " (≈ {d} days)",
        "opt_pct_part": " ({pct}%)",
        "opt_adapt": ("R★ is the window of the well's best actual performance during adaptation (an actually "
                      "achieved maximum, not a forecast). In this window the average daily flow rate was "
                      "{oq} 10³ m³/day — {dsgn} 10³ m³/day{pct_part}"
                      " higher than observation; this shows a consistently achievable operating level{tail}"),
        "opt_adapt_good_tail": ". The technological effect is significant — it is recommended to continue the works.",
        "opt_adapt_plain_tail": ".",
        "line_q": "Flow rate Q: {a} → {b} — {sgn} 10³ m³/day{pct}.",
        "line_dp": "Differential pressure ΔP: {a} → {b} — {sgn} kgf/cm².",
        "line_kiv": "Operating time (RBD): {a}% → {b}% — {sgn} pp.",
    },
}

# Анализ периодичности вбросов реагента (2.7, reagent_irv_summary) по языку
# (report_lang) — режим регулярности, диапазоны интервалов, корреляция, категории
# Score, рекомендация. Зеркало текста в chapter_render.js (RU остаётся эталоном).
_PERIODICITY_L = {
    "ru": {
        "regular": "регулярный", "moderate": "умеренно нерегулярный", "irregular": "нерегулярный",
        "range_up_to": "до {v}", "range_between": "{a}–{b}", "range_more": "более {v}",
        "grp_short": "Короткие", "grp_mid": "Средние", "grp_long": "Длинные",
        "grp_suffix": " интервалы",
        "corr_weak": "слабая связь", "corr_pos": "положительная связь (длиннее → лучше)",
        "corr_neg": "отрицательная связь (короче → лучше)",
        "cat_good": "хороший", "cat_mid": "средний", "cat_low": "неявный",
        "score_line": "({rng}): средний Score {sc} ({cat}) — {n} набл.",
        "recommend": "Рекомендация:",
        "recommend_body": "поддерживать интервал {rng} для максимальной эффективности.",
    },
    "en": {
        "regular": "regular", "moderate": "moderately irregular", "irregular": "irregular",
        "range_up_to": "up to {v}", "range_between": "{a}–{b}", "range_more": "more than {v}",
        "grp_short": "Short", "grp_mid": "Medium", "grp_long": "Long",
        "grp_suffix": " intervals",
        "corr_weak": "weak correlation", "corr_pos": "positive correlation (longer → better)",
        "corr_neg": "negative correlation (shorter → better)",
        "cat_good": "good", "cat_mid": "medium", "cat_low": "unclear",
        "score_line": "({rng}): average Score {sc} ({cat}) — {n} obs.",
        "recommend": "Recommendation:",
        "recommend_body": "maintain interval {rng} for maximum effectiveness.",
    },
}


def _eff_fill_text(tpl: str, ctx: dict) -> str:
    """Подстановка {ключей} в шаблон текста заключения. ЗЕРКАЛО _effFillText
    (chapter_render.js) — обе стороны делают буквальную замену (PARITY)."""
    out = str(tpl or "")
    for k, v in ctx.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def _eff_g(v) -> str:
    """Число без хвостовых нулей (3.0→«3», 12.5→«12.5») — пороги/штуцер/сутки.
    ЗЕРКАЛО _effG (chapter_render.js)."""
    if v is None:
        return "—"
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return str(v)


def _eff_date(raw) -> str:
    """ISO «2026-03-25T12:00» → «25-03-2026» (формат дат главы «Период»).
    ЗЕРКАЛО _effDate (chapter_render.js)."""
    s = str(raw or "")[:10]
    parts = s.split("-")
    return f"{parts[2]}-{parts[1]}-{parts[0]}" if len(parts) == 3 else (s or "—")


def _eff_below_baseline(snap: dict) -> bool:
    """Факт этапа ниже базы (наблюдения) И по среднему, И по медиане.

    Только при этом условии допустима формулировка «дебит не превысил уровень
    наблюдения» — если превышение есть, но меньше порога, она была бы неверной.
    ЗЕРКАЛО: _effBelowBaseline (chapter_render.js)."""
    snap = snap or {}
    obs = snap.get("observation") or {}
    ad = snap.get("adaptation") or {}
    pairs = [(ad.get("flow_avg"), obs.get("flow_avg")),
             (ad.get("flow_median"), obs.get("flow_median"))]
    known = [(a, b) for a, b in pairs if a is not None and b is not None]
    return bool(known) and len(known) == 2 and all(a <= b for a, b in known)


def _eff_auto_verdict(dq, eff_dq_good: float, eff_dq_min: float,
                      decline_pct=None, eff_decline_thr: float = 20.0,
                      is_period: bool = False, dq_r=None,
                      eff_border_tol: float = EFF_BORDER_TOL) -> str:
    """Авто-выбор варианта заключения. ЗЕРКАЛО _effAutoVerdict (chapter_render.js).

    dq = ΔQ оптимума (R★ − наблюдение); dq_r = ΔQ факта периода (R − наблюдение).
    decline_pct = спад медианы Q текущего периода относительно этапа Адаптации
    (%, положит = снижение); ≥ eff_decline_thr → «снижена» (приоритетно).
    None — сравнения с адаптацией нет.

    Глава «Отчёт за период» (is_period) — правило на ДВЕ дельты: факт (effective/
    reduced) решает dq_r, оптимум добавляет вариант borderline «на границе».
    Глава «Адаптация» (is_period=False) — правило по dq (оптимум), с вариантом
    potential (оптимум хорош, средний недотягивает → нестабильный эффект с потенциалом)."""
    if not is_period:
        if dq is None:
            return "nodata"
        if decline_pct is not None and decline_pct >= eff_decline_thr:
            return "reduced"
        # potential: оптимум выше порога, но средний за период ниже → переходные процессы
        if dq >= eff_dq_good and dq_r is not None and dq_r < eff_dq_good:
            return "potential"
        if dq >= eff_dq_good:
            return "effective"
        if dq <= -eff_dq_min:
            return "reduced"
        return "insufficient"
    if dq_r is None:
        return "nodata"
    if decline_pct is not None and decline_pct >= eff_decline_thr:
        return "reduced"
    # borderline: оптимум выше порога, средний за период ниже → показываем borderline
    # (раньше было potential, но его текст подходит только для Адаптации)
    if dq is not None and dq >= eff_dq_good and dq_r < eff_dq_good:
        return "borderline"
    if dq_r >= eff_dq_good:
        return "effective"
    if dq_r <= -eff_dq_min:
        return "reduced"
    return "insufficient"


def _eff_compute_verdict(snap: dict, p: dict, lang: str = "ru") -> dict:
    """Полное вычисление экспертного заключения из снапшота + params: выбор варианта,
    подстановки borderline, абзац о штуцере, свой текст (вместо/дополнительно).
    ЗЕРКАЛО _effComputeVerdict (chapter_render.js). Менять — в обоих местах.
    Возвращает {key, title, text, extra, custom} — текст ещё НЕ экранирован для LaTeX.

    lang: "ru" (умолчание) | "en" — источник текстов вердиктов: EFF_EXPERT_VERDICTS
    (ru) | EFF_EXPERT_VERDICTS_EN (en). Ключи/плейсхолдеры {..} идентичны в обоих."""
    snap = snap or {}
    p = p or {}
    opt = snap.get("optimal") or {}
    obs = snap.get("observation") or {}
    ad = snap.get("adaptation") or {}

    def _num(key, default):
        try:
            v = p.get(key)
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    is_period = (p.get("chapter") == "period")
    thr = _num("eff_dq_good", EFF_DQ_GOOD)
    dq_min = _num("eff_dq_min", EFF_DQ_MIN)
    decline_thr = _num("eff_decline_pct", 20.0)
    tol = _num("eff_border_tol", EFF_BORDER_TOL)
    choke_max = _num("eff_choke_max", EFF_CHOKE_MAX)
    # Обе дельты — из метрик снапшота (без досчётов из рядов).
    dq = (opt.get("flow_median") - obs.get("flow_median")
          if (opt.get("flow_median") is not None
              and obs.get("flow_median") is not None) else None)
    dq_r = (ad.get("flow_median") - obs.get("flow_median")
            if (ad.get("flow_median") is not None
                and obs.get("flow_median") is not None) else None)
    ovr = p.get("eff_verdict")
    _below = _eff_below_baseline(snap)
    if ovr and ovr != "auto" and ovr in EFF_EXPERT_VERDICTS:
        key = ovr                      # ручной выбор оператора — приоритет
        # Единственное исключение: оператор выбрал «недостаточная эффективность»
        # И факт действительно ниже базы. Категория та же, меняется только
        # формулировка — на обтекаемую (требование заказчика).
        if key == "insufficient" and _below:
            key = "not_confirmed"
    elif _below:
        # Дебит не превысил базу ни по среднему, ни по медиане: любые выводы
        # об эффективности и рекомендации «продолжить» здесь неуместны.
        key = "not_confirmed"
    else:
        key = _eff_auto_verdict(dq, thr, dq_min, _eff_decline_vs_adapt(snap),
                                decline_thr, is_period, dq_r, tol)
    _verdicts_src = EFF_EXPERT_VERDICTS_EN if lang == "en" else EFF_EXPERT_VERDICTS
    V = _verdicts_src.get(key) or {}
    title = V.get("title", "")
    text = V.get("text", "")
    extra = ""
    if key == "borderline":
        # Адаптация vs Периоды: разная структура текста (text_adapt vs text)
        text = V.get("text_adapt" if not is_period else "text", text)
        # dq_r_avg, dq_r_med — прирост Q (среднее и медиана) относительно наблюдения
        dq_r_avg = (ad.get("flow_avg") - obs.get("flow_avg")
                    if (ad.get("flow_avg") is not None
                        and obs.get("flow_avg") is not None) else dq_r)
        dq_r_med = dq_r  # уже рассчитано выше
        # opt_pct — доля оптимального окна от длительности периода, %
        ad_days = ad.get("duration_days") or 1
        opt_days = opt.get("duration_days") or 0
        opt_pct = round(opt_days / ad_days * 100) if ad_days > 0 else 0
        # ad_cum — накопленная добыча за период адаптации (для text_adapt)
        ad_cum = ad.get("flow_cumulative")
        text = _eff_fill_text(text, {
            "dq_R_avg": _fmt_num(dq_r_avg), "dq_R_med": _fmt_num(dq_r_med),
            "dq_opt": _fmt_num(dq), "thr": _eff_g(thr),
            "opt_from": _eff_date(opt.get("date_from")),
            "opt_to": _eff_date(opt.get("date_to")),
            "opt_days": _eff_g(opt_days),
            "opt_pct": _eff_g(opt_pct),
            "ad_cum": _fmt_num(ad_cum),
        })
        # choke_mm — из снапшота; в старых блоках нет → абзац не выводится
        # (снапшот-frozen, без досчётов из choke_label).
        choke = ad.get("choke_mm")
        if (choke is not None and choke < choke_max
                and dq_r is not None and dq_r > 0):
            extra = _eff_fill_text(V.get("extra", ""), {"choke": _eff_g(choke)})
    elif key == "not_confirmed":
        text = _eff_fill_text(text, {
            "stage": (EFF_STAGE_WORDS[lang if lang == "en" else "ru"]
                      ["period" if is_period else "adapt"]["nom"]),
            "stage_gen": (EFF_STAGE_WORDS[lang if lang == "en" else "ru"]
                          ["period" if is_period else "adapt"]["gen"]),
        })
    elif key == "potential":
        # dq_r_avg, dq_r_med — прирост Q (среднее и медиана) относительно наблюдения
        dq_r_avg = (ad.get("flow_avg") - obs.get("flow_avg")
                    if (ad.get("flow_avg") is not None
                        and obs.get("flow_avg") is not None) else dq_r)
        dq_r_med = dq_r  # уже рассчитано выше
        # opt_pct — доля оптимального окна от длительности периода, %
        ad_days = ad.get("duration_days") or 1
        opt_days_val = opt.get("duration_days") or 0
        opt_pct = round(opt_days_val / ad_days * 100) if ad_days > 0 else 0
        # ad_cum — накопленная добыча за период адаптации
        ad_cum = ad.get("flow_cumulative")
        text = _eff_fill_text(text, {
            "dq_opt": _fmt_num(dq),
            "opt_days": _eff_g(opt_days_val),
            "opt_pct": _eff_g(opt_pct),
            "ad_cum": _fmt_num(ad_cum),
            "dq_R_avg": _fmt_num(dq_r_avg),
            "dq_R_med": _fmt_num(dq_r_med),
        })
    # Свой текст: 'replace' — вместо штатного, 'append' — дополнительным абзацем,
    # 'notes_only' — скрыть основной текст, оставить только заголовок + примечания.
    mode = p.get("eff_custom_mode") or "off"
    ct = str(p.get("eff_custom_title") or "").strip()
    cx = str(p.get("eff_custom_text") or "").strip()
    custom = ""
    if mode == "replace" and cx:
        title = ct or title
        text = cx
        extra = ""
    elif mode == "append" and cx:
        custom = cx
    elif mode == "notes_only":
        # Скрыть основной текст вердикта; примечания (external/supply) покажутся отдельно.
        text = ""
        extra = ""
    return {"key": key, "title": title, "text": text, "extra": extra, "custom": custom}


def _eff_decline_vs_adapt(snap: dict):
    """Спад медианы Q текущего периода относительно этапа Адаптации (ист.), %.
    ЗЕРКАЛО _effDeclineVsAdapt (chapter_render.js)."""
    hist = snap.get("histAdaptation") or {}
    ad = snap.get("adaptation") or {}
    cur = ad.get("flow_median")
    if cur is None:
        cur = (snap.get("optimal") or {}).get("flow_median")
    base = hist.get("flow_median")
    if base is None or cur is None or not base:
        return None
    return (base - cur) / base * 100.0


# PARITY с chapter_render.js PCMP_ROWS (9 строк) + PCMP_PURGE_ROWS (3 строки)
_PCMP_ROWS = [
    ("Дебит Q (медиана), тыс.м³/сут", "q_median", 2),
    ("Дебит Q (среднее), тыс.м³/сут", "q_avg", 2),
    ("Перепад ΔP (медиана), кгс/см²", "dp_median", 2),
    ("P трубное (медиана), кгс/см²", "p_tube_median", 2),
    ("P линейное (медиана), кгс/см²", "p_line_median", 2),
    ("КИВ (рабочее время), %", "utilization_pct", 1),
    ("Простой, ч", "downtime_hours", 1),
    ("Вбросов реагента, шт", "reagent_count", 0),
    ("Расход реагента, л", "reagent_qty", 1),
]
_PCMP_LOWER_BETTER = {"downtime_hours"}  # ΔP: рост=улучшение (ТЗ, глобально), убран отсюда

_PCMP_PURGE_ROWS = [
    ("Продувок (детекция), шт", "purge_venting_count", 0),
    ("Стравливание (время), ч", "purge_venting_hours", 2),
    ("Набор давления, ч", "purge_buildup_hours", 2),
]
_PCMP_PURGE_LOWER_BETTER = {"purge_venting_count", "purge_venting_hours", "purge_buildup_hours"}


def _format_period_comparison(b: dict) -> dict:
    """Форматирование блока period_comparison под LaTeX (PARITY с
    chapter_render.js::_buildPeriodComparisonHtml).

    snapshot: { current:{label,metrics,series}, targets:[{label,metrics,series}] }.
    Графики prcmp-{block_id}-q/-dp снимаются plotly_png_service (как в HTML).
    """
    from backend.services.daily_report_service import _tex_escape
    snap = b.get("data_snapshot") or {}
    p = b.get("params") or {}
    cur = snap.get("current") or {}
    targets = snap.get("targets") or []
    cm = cur.get("metrics") or {}
    parts = p.get("parts") or {}
    on = lambda k: parts.get(k) is not False  # noqa: E731

    def _dcell(curv, val, d, lower):
        try:
            curv = float(curv); val = float(val)
        except (TypeError, ValueError):
            return {"text": "---", "color": "gray"}
        if curv == 0:
            return {"text": "---", "color": "gray"}
        diff = val - curv
        pct = diff / abs(curv) * 100.0
        better = (diff < 0) if lower else (diff > 0)
        color = "gray" if abs(pct) < 5 else ("green!55!black" if better else "red!70!black")
        s = "+" if diff >= 0 else ""
        return {"text": rf"{s}{diff:.{d}f} ({s}{pct:.1f}\%)", "color": color}

    cmp_rows = []
    for lbl, key, d in _PCMP_ROWS:
        curv = cm.get(key)
        cells = []
        for t in targets:
            val = (t.get("metrics") or {}).get(key)
            cells.append({"val_fmt": _fmt_num(val, d),
                          "delta": _dcell(curv, val, d, key in _PCMP_LOWER_BETTER)})
        cmp_rows.append({"label": _tex_escape(lbl), "cur_fmt": _fmt_num(curv, d), "cells": cells})

    # PARITY: таблица продувок (если есть данные у текущего или у таргетов)
    has_purge_data = (
        cm.get("purge_venting_count") is not None
        or any((t.get("metrics") or {}).get("purge_venting_count") is not None for t in targets)
    )
    purge_rows = []
    if has_purge_data:
        for lbl, key, d in _PCMP_PURGE_ROWS:
            curv = cm.get(key)
            cells = []
            for t in targets:
                val = (t.get("metrics") or {}).get(key)
                cells.append({"val_fmt": _fmt_num(val, d),
                              "delta": _dcell(curv, val, d, key in _PCMP_PURGE_LOWER_BETTER)})
            purge_rows.append({"label": _tex_escape(lbl), "cur_fmt": _fmt_num(curv, d), "cells": cells})

    def _sgn(v, d=2):
        if v is None:
            return "—"
        try:
            v = float(v)
        except (TypeError, ValueError):
            return "—"
        return ("+" if v >= 0 else "") + f"{v:.{d}f}"

    text_lines = []
    for t in targets:
        tm = t.get("metrics") or {}
        ps = []
        # Для оценки технологического эффекта используем СРЕДНЕЕ (q_avg),
        # а не медиану — среднее отражает реальный объём добычи с учётом простоев.
        if cm.get("q_avg") is not None and tm.get("q_avg") is not None:
            dd = cm["q_avg"] - tm["q_avg"]
            pct = f" ({_sgn(dd / abs(tm['q_avg']) * 100, 1)}%)" if tm.get("q_avg") else ""
            ps.append(f"дебит Q средн. {_fmt_num(tm['q_avg'], 2)} → {_fmt_num(cm['q_avg'], 2)} ({_sgn(dd)} тыс.м³/сут{pct})")
        # Для ΔP используем медиану — более устойчива к выбросам датчиков
        if cm.get("dp_median") is not None and tm.get("dp_median") is not None:
            ps.append(f"перепад ΔP мед. {_fmt_num(tm['dp_median'], 2)} → {_fmt_num(cm['dp_median'], 2)} ({_sgn(cm['dp_median'] - tm['dp_median'])} кгс/см²)")
        if cm.get("utilization_pct") is not None and tm.get("utilization_pct") is not None:
            ps.append(f"КИВ {_fmt_num(tm['utilization_pct'], 1)}% → {_fmt_num(cm['utilization_pct'], 1)}% ({_sgn(cm['utilization_pct'] - tm['utilization_pct'], 1)} п.п.)")
        if ps:
            text_lines.append(_tex_escape(f"Относительно «{t.get('label', '')}»: {'; '.join(ps)}."))

    return {
        "block_id": b.get("block_id"),
        "kind": "period_comparison",
        "title": _tex_escape(str(b.get("title") or "")),
        "comment": _tex_escape(str(b.get("comment") or "")),
        "date_from": _tex_escape(str(p.get("date_from") or "—")),
        "date_to": _tex_escape(str(p.get("date_to") or "—")),
        "cmp_current_label": _tex_escape(str(cur.get("label") or "Текущий период")),
        "cmp_current_sub": _tex_escape(str(cur.get("sublabel") or "")),
        "cmp_targets": [
            {"label": _tex_escape(str(t.get("label") or "")),
             "sublabel": _tex_escape(str(t.get("sublabel") or ""))}
            for t in targets
        ],
        "cmp_rows": cmp_rows,
        "purge_rows": purge_rows,
        "has_purge_data": has_purge_data,
        "text_lines": text_lines,
        "show_summary_table": on("summary_table"),
        "show_purge_table": on("purge_table"),
        "show_overlay_charts": on("overlay_charts"),
        "show_purge_charts": on("purge_charts"),
        "show_description": on("description"),
        "has_data": bool(targets and cur),
    }


def _format_period_block(
    b: dict, *, render_charts: bool = True, db=None, chart_dir=None,
    report_profile: str = "full", brief_segments: bool = True,
    report_lang: str = "ru",
) -> dict:
    """Форматирование блока главы «Отчёт за период» (chapter='period').

    Зеркало adaptation_blocks_fmt: period_full_analysis формируется как
    adaptation_period_analysis (тот же снапшот { adaptation, observation, optimal,
    comparison, b1 }), period_comparison — как adaptation_comparison. Общие блоки
    (segment_analysis/segment_comparison/sensor_customer_comparison/
    pressure_spectrum/param_correlation) — теми же форматтерами, что в адаптации.

    base['kind'] сохраняет ИСХОДНЫЙ period-вид — для .tex-диспетчера и парности с
    chapter_render.js (HTML диспетчеризует по period_full_analysis).

    report_profile: "full" (умолчание, поведение не меняется) | "brief" —
    пробрасывается в форматтеры, которые гасят описательный текст.

    report_lang: "ru" (умолчание) | "en" — пробрасывается в форматтеры, которые
    локализуют текстовые подписи (см. GLOSSARY_report_en.md).
    """
    kind = b.get("kind")
    if kind == "segment_analysis":
        # ПРАВИЛЬНАЯ таблица сегментов (как в Наблюдении §3.4): один столбец
        # фактического дебита Q, заполненные P (из снапшота), без пустой «Q раб».
        # Тот же форматтер, что использует глава «Наблюдение» — логику не дублируем.
        return _format_segment_analysis_for_observation(
            b, render_charts=render_charts, report_profile=report_profile,
            brief_segments=brief_segments, report_lang=report_lang,
        )
    if kind == "segment_comparison":
        # «Сравнение участков» из cmp_segments.js сохраняется в формате wz3cmp_v1 —
        # его понимает форматтер/шаблон adaptation_comparison (читает ab.segments), а
        # render_segment_comparison (формат главы Наблюдение) даёт «0 сегментов» → пусто.
        # HTML (_buildSegmentComparisonHtml) wz3cmp_v1 рендерит верно → PARITY требует
        # того же в PDF. Формат наблюдения (RFC) идёт прежним путём.
        _snap = b.get("data_snapshot") or {}
        if _snap.get("_v") == "wz3cmp_v1":
            _b = dict(b)
            _b["kind"] = "adaptation_comparison"
            return _format_adaptation_block(_b, render_charts=render_charts, db=db,
                                            report_lang=report_lang)
        return _format_segment_comparison_for_observation(b, render_charts=render_charts)
    if kind == "sensor_customer_comparison":
        return _format_sensor_customer_comparison(
            b, render_charts=render_charts, chart_dir=chart_dir,
            report_profile=report_profile, report_lang=report_lang,
        )
    if kind == "pressure_spectrum":
        return _format_pressure_spectrum(b, report_profile=report_profile,
                                         report_lang=report_lang)
    if kind == "param_correlation":
        return _format_param_correlation(b)
    if kind == "period_comparison":
        return _format_period_comparison(b)
    if kind == "adaptation_effectiveness":
        # «Оценка эффективности» периода — тот же форматтер/рендер/.tex, что в Адаптации.
        return _format_adaptation_block(b, render_charts=render_charts, db=db,
                                        report_lang=report_lang)
    if kind == "reagent_irv_summary":
        # ИРВ реагентов периода — тот же форматтер/рендер/.tex, что в Адаптации.
        return _format_adaptation_block(b, render_charts=render_charts, db=db,
                                        report_lang=report_lang)
    # period_full_analysis → формат как adaptation_period_analysis, kind сохраняем
    _b = dict(b)
    _b["kind"] = "adaptation_period_analysis"
    fmt = _format_adaptation_block(_b, render_charts=render_charts, db=db,
                                   report_lang=report_lang)
    fmt["kind"] = kind  # вернуть исходный period-вид для .tex
    return fmt


def _format_period_block_with_meta(
    pb: dict, *, render_charts: bool = True, db=None, chart_dir=None,
    report_profile: str = "full", brief_segments: bool = True,
    report_lang: str = "ru",
) -> dict:
    """_format_period_block + проброс period_report_id/block_id на верхний уровень.

    Нужно для общего отчёта (Step 7): _finalize группирует period-блоки по
    period_report_id и собирает несколько периодов в один документ.
    """
    fmt = _format_period_block(
        pb, render_charts=render_charts, db=db, chart_dir=chart_dir,
        report_profile=report_profile, brief_segments=brief_segments,
        report_lang=report_lang,
    )
    fmt["period_report_id"] = (pb.get("params") or {}).get("period_report_id")
    if not fmt.get("block_id"):
        fmt["block_id"] = pb.get("block_id")
    return fmt


def _format_adaptation_block(b: dict, *, render_charts: bool = True, db=None,
                             report_lang: str = "ru") -> dict:
    """Готовит блок одного из видов §4 под LaTeX.

    Поддерживаемые kind:
      • adaptation_period_analysis — снапшот { adaptation, observation,
        b1, comparison, optimal }
      • adaptation_comparison      — то же что comparison (wz3cmp_v1)
      • optimal_window             — { regime, observation, b1 }
      • reagent_irv_summary        — { injections_total, irv_count,
        scores, best_reagent }

    При render_charts=True для adaptation_period_analysis — рендерит 3 PNG
    (давления / ΔP / Q) из данных снапшота chart_data.

    Параметр db: SQLAlchemy session для запроса датчиков SMOD (если intro нет в снапшоте).

    report_lang: "ru" (умолчание) | "en" — язык вердикта «Оценка эффективности»
    (EFF_EXPERT_VERDICTS) и анализа периодичности вбросов (см. _EFF_LEAD_L,
    _PERIODICITY_L). GLOSSARY_report_en.md.
    """
    from backend.services.daily_report_service import _tex_escape
    kind = b.get("kind")
    snap = b.get("data_snapshot") or {}
    p = b.get("params") or {}
    # Период vs адаптация: _format_period_block временно ставит kind=
    # 'adaptation_period_analysis', поэтому здесь различаем по params.chapter
    # (глава «Отчёт за период» → 'period'). Управляет только period-only правками
    # (формат даты событий, карточки, вывод по продувкам). Адаптация не затрагивается.
    is_period = (p.get("chapter") == "period")

    # Настраиваемые пороги оценки эффективности (из params; дефолты = модульные
    # константы EFF_DQ_GOOD/EFF_DQ_MIN — по умолчанию поведение прежнее).
    def _eff_thr(key, default):
        try:
            v = p.get(key)
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default
    eff_dq_good = _eff_thr("eff_dq_good", EFF_DQ_GOOD)
    eff_dq_min = _eff_thr("eff_dq_min", EFF_DQ_MIN)

    base = {
        "block_id":   b.get("block_id"),
        "kind":       kind,
        "title":      _tex_escape(str(b.get("title") or "")),
        "comment":    _tex_escape(str(b.get("comment") or "")),
        "date_from":  _tex_escape(str(p.get("date_from") or "—")),
        "date_to":    _tex_escape(str(p.get("date_to")   or "—")),
    }

    # ── Рендер 3 графиков ИЗ ДАННЫХ СНАПШОТА (не из БД!) ──
    # PARITY: period_full_analysis рисует те же графики, что adaptation_period_analysis.
    chart_pressures = chart_dp = chart_flow = None
    if render_charts and kind in ("adaptation_period_analysis", "period_full_analysis"):
        try:
            from backend.services.block_chart_renderer import render_adaptation_charts_from_snapshot
            from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
            _ensure_dirs()

            well_id = b.get("well_id")
            block_id = b.get("block_id") or "x"
            adapt = snap.get("adaptation") or {}


            # Берём данные из снапшота — это то, что было проанализировано
            chart_data = adapt.get("chart_data") or []
            events = adapt.get("events_for_chart") or []
            masks = adapt.get("masks") or []

            if chart_data:
                prefix = (TEMP_DIR / f"adapt_block_{block_id}_w{well_id}").resolve()
                paths = render_adaptation_charts_from_snapshot(chart_data, events, prefix, masks=masks)
                chart_pressures = paths.get("pressures")
                chart_dp = paths.get("dp")
                chart_flow = paths.get("flow")
        except Exception:
            log.exception("adaptation block charts failed for block %s", b.get("block_id"))

    base.update({
        "chart_pressures": chart_pressures,
        "chart_dp": chart_dp,
        "chart_flow": chart_flow,
    })

    if kind == "adaptation_comparison":
        cmp_fmt = _format_comparison_block(b)
        base.update({
            "metric_label": cmp_fmt["metric_label"],
            "method_label": cmp_fmt["method_label"],
            "segments":     cmp_fmt["segments"],
            "chart_path":   cmp_fmt["chart_path"],
            "has_data":     cmp_fmt["has_data"],
        })
        return base

    if kind == "optimal_window":
        regime = snap.get("regime") or {}
        base.update({
            "regime_from":      _tex_escape(str(regime.get("start") or p.get("optimal_from") or "—")),
            "regime_to":        _tex_escape(str(regime.get("end")   or p.get("optimal_to")   or "—")),
            "p_tube_median_fmt":  _fmt_num(regime.get("p_tube_median"),   2),
            "p_line_median_fmt":  _fmt_num(regime.get("p_line_median"),   2),
            "dp_median_fmt":      _fmt_num(regime.get("dp_median"),       2),
            "flow_median_fmt":    _fmt_num(regime.get("flow_median"),     2),
            "flow_avg_fmt":       _fmt_num(regime.get("flow_avg"),        2),
            "utilization_pct_fmt":_fmt_num(regime.get("utilization_pct"), 1),
            "score_fmt":          _fmt_num(regime.get("score"), 2),
            "duration_label":     _tex_escape(_dur_en(str(regime.get("duration_label") or ""), report_lang)),
            "has_data":           bool(regime),
        })
        return base

    if kind == "adaptation_effectiveness":
        # ═══ Блок «Оценка эффективности» — зеркало _buildAdaptationEffectivenessHtml ═══
        EFF_L = _EFF_LEAD_L.get(report_lang, _EFF_LEAD_L["ru"])
        EV = _EFF_VERDICT_L.get(report_lang, _EFF_VERDICT_L["ru"])
        opt = snap.get("optimal") or {}
        obs = snap.get("observation") or {}
        b1 = snap.get("b1") or {}
        ad = snap.get("adaptation") or {}
        recommend = (p.get("recommendation") or "").strip()
        # Настройки «что включать» (params.parts) — PARITY с _buildAdaptationEffectivenessHtml.
        eff_parts = p.get("parts") or {}
        eff_on = lambda k: eff_parts.get(k) is not False  # noqa: E731

        def _f(v, d=2):
            return _fmt_num(v, d)

        def _sgn(v, d=2):
            if v is None or (isinstance(v, float) and v != v):
                return "—"
            return ("+" if v >= 0 else "") + f"{v:.{d}f}"

        oq = opt.get("flow_median"); bq = obs.get("flow_median")
        odp = opt.get("dp_median");  bdp = obs.get("dp_median")
        ou = opt.get("utilization_pct"); bu = obs.get("utilization_pct")
        b1q = b1.get("flow_median") or b1.get("q_total_median")
        b1dp = b1.get("dp_median")

        # ─── Дельты относительно наблюдения (B2) ───
        lines_b2 = []
        dq = None
        if oq is not None and bq is not None:
            dq = oq - bq
            pct = f" ({_sgn(dq / bq * 100, 1)}%)" if bq else ""
            lines_b2.append(_tex_escape(_eff_fill_text(EV["line_q"], {"a": _f(bq), "b": _f(oq), "sgn": _sgn(dq), "pct": pct})))
        if odp is not None and bdp is not None:
            lines_b2.append(_tex_escape(_eff_fill_text(EV["line_dp"], {"a": _f(bdp), "b": _f(odp), "sgn": _sgn(odp - bdp)})))
        if ou is not None and bu is not None:
            lines_b2.append(_tex_escape(_eff_fill_text(EV["line_kiv"], {"a": _f(bu, 1), "b": _f(ou, 1), "sgn": _sgn(ou - bu, 1)})))

        # ─── Дельты относительно заказчика (B1) ───
        lines_b1 = []
        if oq is not None and b1q is not None:
            pct = f" ({_sgn((oq - b1q) / b1q * 100, 1)}%)" if b1q else ""
            lines_b1.append(_tex_escape(_eff_fill_text(EV["line_q"], {"a": _f(b1q), "b": _f(oq), "sgn": _sgn(oq - b1q), "pct": pct})))
        if odp is not None and b1dp is not None:
            lines_b1.append(_tex_escape(_eff_fill_text(EV["line_dp"], {"a": _f(b1dp), "b": _f(odp), "sgn": _sgn(odp - b1dp)})))

        # ─── Вердикт: ФАКТ (R vs B2) + накопленная добыча + ПОТЕНЦИАЛ (R★) ───
        # R — фактический режим адаптации (с переходными процессами, скважина выходит
        # на режим), R★ — потенциал (оптимистический сценарий). Оба относительно B2.
        rq = ad.get("flow_avg") if ad.get("flow_avg") is not None else ad.get("flow_median")
        bq_avg = obs.get("flow_avg") if obs.get("flow_avg") is not None else bq
        ad_days = ad.get("duration_days") or 0
        ad_cum = ad.get("flow_cumulative")
        # Ветка chapter='period' (Отчёт за период) — зеркало _buildAdaptationEffectivenessHtml:
        # без «переходных режимов», отсылки к текущему периоду, логика стабильно/резерв.
        is_period = (p.get("chapter") == "period")
        try:
            stable_pct = float(p.get("stable_pct")) if p.get("stable_pct") is not None else 10.0
        except (TypeError, ValueError):
            stable_pct = 10.0
        hist = snap.get("histAdaptation") or {}
        has_hist = hist.get("flow_median") is not None

        verdict_parts = []  # [{"lead","body"}] — структурированное заключение (абзацы)
        # 1. Фактический результат
        if is_period:
            # Период: суммарная добыча за период + дельты дебита к включённым источникам.
            if rq is not None or (ad_cum is not None and ad_days):
                body = ""
                if ad_cum is not None and ad_days:
                    body += _eff_fill_text(EV["period_cum"], {"days": ad_days, "v": _f(ad_cum, 1)})
                if rq is not None:
                    # Приводим и среднее, и медиану дебита (сравнение по обоим).
                    pad_avg = ad.get("flow_avg")
                    pad_med = ad.get("flow_median")
                    mm = []
                    if pad_avg is not None:
                        mm.append(_eff_fill_text(EV["mm_avg"], {"v": _f(pad_avg)}))
                    if pad_med is not None:
                        mm.append(_eff_fill_text(EV["mm_med"], {"v": _f(pad_med)}))
                    body += _eff_fill_text(EV["period_daily"], {"mm": ", ".join(mm)})

                    # Абсолютная дельта (тыс.м³/сут) + % — ЗЕРКАЛО _mmDelta
                    # (chapter_render.js). При нулевой базе % опускаем (деление на 0).
                    def _mm_delta(label, src_avg, src_med):
                        parts = []
                        if pad_avg is not None and src_avg is not None:
                            pct = f", {_sgn((pad_avg - src_avg) / src_avg * 100, 1)}%" if src_avg else ""
                            parts.append(_eff_fill_text(EV["delta_avg_part"], {
                                "a": _f(src_avg), "b": _f(pad_avg), "sgn": _sgn(pad_avg - src_avg), "pct": pct}))
                        if pad_med is not None and src_med is not None:
                            pct = f", {_sgn((pad_med - src_med) / src_med * 100, 1)}%" if src_med else ""
                            parts.append(_eff_fill_text(EV["delta_med_part"], {
                                "a": _f(src_med), "b": _f(pad_med), "sgn": _sgn(pad_med - src_med), "pct": pct}))
                        return f"{label}: " + ", ".join(parts) if parts else None

                    dl = [_mm_delta(EV["lbl_obs"], obs.get("flow_avg"), obs.get("flow_median"))]
                    if eff_on("series_b1"):
                        dl.append(_mm_delta(EV["lbl_uzk"], b1.get("flow_avg"),
                                            b1.get("flow_median") if b1.get("flow_median") is not None else b1q))
                    if has_hist and eff_on("series_adapt"):
                        dl.append(_mm_delta(EV["lbl_hist"], hist.get("flow_avg"), hist.get("flow_median")))
                    # Выбранные предыдущие периоды (галочки «Предыдущие периоды») — по каждому.
                    for pp in (snap.get("prevPeriods") or []):
                        m = pp.get("metrics") or {}
                        dl.append(_mm_delta(_eff_fill_text(EV["lbl_period_tmpl"],
                                                           {"name": _title_en(pp.get("label", ""), report_lang)}),
                                            m.get("flow_avg"), m.get("flow_median")))
                    dlc = [x for x in dl if x]
                    if dlc:
                        body += EV["change_prefix"] + EV["change_join"].join(dlc) + EV["change_suffix"]
                verdict_parts.append({"lead": EFF_L["fact_result"], "body": body})
        elif rq is not None or (ad_cum is not None and ad_days):
            # Адаптация: формат унифицирован с периодом — показываем и среднее, и медиану.
            # ЗЕРКАЛО chapter_render.js (блок else if для адаптации).
            body = ""
            if ad_cum is not None and ad_days:
                body += _eff_fill_text(EV["adapt_cum"], {"days": ad_days, "v": _f(ad_cum, 1)})
            if rq is not None:
                pad_avg = ad.get("flow_avg")
                pad_med = ad.get("flow_median")
                mm = []
                if pad_avg is not None:
                    mm.append(_eff_fill_text(EV["mm_avg"], {"v": _f(pad_avg)}))
                if pad_med is not None:
                    mm.append(_eff_fill_text(EV["mm_med"], {"v": _f(pad_med)}))
                body += _eff_fill_text(EV["adapt_daily"], {"mm": ", ".join(mm)})

                # Дельты относительно наблюдения (B2) — и среднее, и медиана.
                def _mm_delta(label, src_avg, src_med):
                    parts = []
                    if pad_avg is not None and src_avg is not None:
                        pct = f", {_sgn((pad_avg - src_avg) / src_avg * 100, 1)}%" if src_avg else ""
                        parts.append(_eff_fill_text(EV["delta_avg_part"], {
                            "a": _f(src_avg), "b": _f(pad_avg), "sgn": _sgn(pad_avg - src_avg), "pct": pct}))
                    if pad_med is not None and src_med is not None:
                        pct = f", {_sgn((pad_med - src_med) / src_med * 100, 1)}%" if src_med else ""
                        parts.append(_eff_fill_text(EV["delta_med_part"], {
                            "a": _f(src_med), "b": _f(pad_med), "sgn": _sgn(pad_med - src_med), "pct": pct}))
                    return f"{label}: " + ", ".join(parts) if parts else None

                dl = [_mm_delta(EV["lbl_obs"], obs.get("flow_avg"), obs.get("flow_median"))]
                dlc = [x for x in dl if x]
                if dlc:
                    body += EV["change_prefix"] + EV["change_join"].join(dlc) + EV["change_suffix"]
                # Дополнительная добыча за период (по среднему, как раньше).
                # Только ПОЛОЖИТЕЛЬНЫЙ дополнительный объём. Фраза «дополнительно
                # получено ≈ -164 тыс.м³» бессмысленна: дополнительной добычи нет,
                # и выводить её как отрицательное число нельзя (требование заказчика).
                if ad_days and pad_avg is not None and bq_avg is not None:
                    extra = (pad_avg - bq_avg) * ad_days
                    if extra > 0:
                        body += _eff_fill_text(EV["extra_prod"], {"v": _f(extra, 1)})
            verdict_parts.append({"lead": EFF_L["fact_result"], "body": body})
        # 2. Переходные режимы — только для адаптации (для периода не выводим)
        if not is_period:
            verdict_parts.append({"lead": EFF_L["transient"], "body": EV["transient"]})
        # 3. Оптимальное окно
        if is_period:
            # Период: R★ vs средний по периоду. Близко (≤порога) → режим стабилен;
            # заметно выше → устойчиво лучшее окно, резерв режима.
            if oq is not None and rq is not None:
                d_opt = oq - rq
                pct_opt = (d_opt / rq * 100) if rq else None
                opt_days = opt.get("duration_days")

                # Вбросы реагента в окне R★: кол-во, тип, средний интервал.
                def _reagent_suffix(o):
                    cnt = o.get("reagent_count")
                    if not cnt:
                        return ""
                    stats = o.get("reagent_stats") or []
                    types = ", ".join(s.get("name") for s in stats if s.get("name"))
                    iv_h = o.get("reagent_interval_avg_h")
                    extra = []
                    if types:
                        extra.append(_eff_fill_text(EV["reagent_type_part"], {"types": types}))
                    if iv_h is not None:
                        extra.append(_eff_fill_text(EV["reagent_interval_part"], {"h": _f(iv_h / 24.0, 1)}))
                    tail = f" ({'; '.join(extra)})" if extra else ""
                    return _eff_fill_text(EV["reagent_suffix"], {"cnt": cnt, "tail": tail})

                if pct_opt is not None and abs(pct_opt) <= stable_pct:
                    obody = _eff_fill_text(EV["opt_stable"], {
                        "oq": _f(oq), "rq": _f(rq), "pct": _sgn(pct_opt, 1), "thr": _f(stable_pct, 0)})
                else:
                    days_part = _eff_fill_text(EV["opt_days_part"], {"d": _f(opt_days, 0)}) if opt_days is not None else ""
                    pct_part = _eff_fill_text(EV["opt_pct_part"], {"pct": _sgn(pct_opt, 1)}) if pct_opt is not None else ""
                    obody = _eff_fill_text(EV["opt_reserve"], {
                        "days_part": days_part, "oq": _f(oq), "dsgn": _sgn(d_opt), "pct_part": pct_part})
                obody += _reagent_suffix(opt)
                verdict_parts.append({"lead": EFF_L["optimal_window"], "body": obody})
        elif dq is not None:
            pct_o = (dq / bq * 100) if bq else None
            pct_part = _eff_fill_text(EV["opt_pct_part"], {"pct": _sgn(pct_o, 1)}) if pct_o is not None else ""
            # Если факт ниже базы — рекомендация «продолжить работы» противоречит
            # заключению «эффективность не подтверждена»; оставляем нейтральный хвост.
            tail = (EV["opt_adapt_good_tail"]
                    if (dq >= eff_dq_good and not _eff_below_baseline(snap))
                    else EV["opt_adapt_plain_tail"])
            obody = _eff_fill_text(EV["opt_adapt"], {
                "oq": _f(oq), "dsgn": _sgn(dq), "pct_part": pct_part, "tail": tail})
            verdict_parts.append({"lead": EFF_L["optimal_window"], "body": obody})
        verdict = " ".join(p["body"] for p in verdict_parts)  # fallback-строка

        # ── Предварительное экспертное заключение — единый источник
        # _eff_compute_verdict (правило по ДВУМ дельтам, шаблон borderline, штуцер,
        # свой текст). PARITY: _effComputeVerdict в chapter_render.js. ──
        _eff_v = _eff_compute_verdict(snap, p, lang=report_lang)
        _eff_vkey = _eff_v["key"]
        _eff_expert_text = _eff_v["text"]
        _eff_expert_extra = _eff_v["extra"]
        _eff_expert_custom = _eff_v["custom"]
        _eff_ext_on = p.get("eff_external_note") is True
        _eff_supply_on = p.get("eff_supply_delay_on") is True
        _eff_supply_text = p.get("eff_supply_delay_text") or (
            EFF_SUPPLY_DELAY_NOTE_EN if report_lang == "en" else EFF_SUPPLY_DELAY_NOTE)

        # ── Применяем настройки «что включать» (parity с HTML) ──
        show_b2 = eff_on("series_b2")
        show_b1 = eff_on("series_b1")
        show_r = eff_on("series_r")
        if not show_b2:
            lines_b2 = []
        if not show_b1:
            lines_b1 = []
        if not eff_on("verdict"):
            verdict = ""
        if not eff_on("recommendation"):
            recommend = ""

        # ── Сводная таблица (столбцы по периодам, фильтр теми же series-тогглами) ──
        b1q_t = b1.get("flow_median") if b1.get("flow_median") is not None else b1.get("q_total_median")
        b1down_t = (b1.get("shutdown_min_total") / 60) if b1.get("shutdown_min_total") is not None else b1.get("downtime_hours")
        # Метка R: для периода — имя периода (periodTitle), не «Адаптация».
        r_label = (f"R ({_title_en(str(snap.get('periodTitle')), report_lang)})"
                   if (is_period and snap.get("periodTitle"))
                   else _L("R (Адаптация)", report_lang))
        b1a_t = b1.get("flow_avg") if b1.get("flow_avg") is not None else b1.get("q_total_avg")  # среднее заказчика
        # Индекс 7 = среднее дебита (q_avg) — таблица показывает И медиану (idx 2), И среднее.
        hist_down = ((hist.get("shutdown_min_total") / 60)
                     if hist.get("shutdown_min_total") is not None else hist.get("downtime_hours"))

        def _eff_col(flag, label, o):
            dn = ((o.get("shutdown_min_total") / 60)
                  if o.get("shutdown_min_total") is not None else o.get("downtime_hours"))
            return (flag, label, o.get("flow_median"), o.get("dp_median"), dn,
                    o.get("utilization_pct"), o.get("score"), o.get("flow_avg"))

        # Порядок колонок = порядок серий в HTML (_effSeries): B1 → B2 → Адаптация (ист.)
        # → предыдущие периоды скважины → R (текущий) → R★. PARITY: chapter_render.js.
        eff_cols = [c for c in ([
            (show_b1, _L("УзКорГаз (сводки)", report_lang), b1q_t, b1.get("dp_median"), b1down_t, b1.get("utilization_pct"), b1.get("score"), b1a_t),
            (show_b2, _L("B2 (Наблюдение)", report_lang), obs.get("flow_median"), obs.get("dp_median"), obs.get("downtime_hours"), obs.get("utilization_pct"), obs.get("score"), obs.get("flow_avg")),
            (has_hist and eff_on("series_adapt"), _L("Адаптация (ист.)", report_lang), hist.get("flow_median"), hist.get("dp_median"), hist_down, hist.get("utilization_pct"), hist.get("score"), hist.get("flow_avg")),
        ] + [
            _eff_col(True, _tex_escape(_title_en(pp.get("label") or _L("Период", report_lang),
                                               report_lang)), pp.get("metrics") or {})
            for pp in (snap.get("prevPeriods") or [])
        ] + [
            (show_r, r_label, ad.get("flow_median"), ad.get("dp_median"), ad.get("downtime_hours"), ad.get("utilization_pct"), ad.get("score"), ad.get("flow_avg")),
            (eff_on("series_rstar"), _L("R$^\\star$ (Оптимум)", report_lang), opt.get("flow_median"), opt.get("dp_median"), opt.get("downtime_hours"), opt.get("utilization_pct"), opt.get("score"), opt.get("flow_avg")),
        ]) if c[0]]
        eff_show_table = eff_on("summary_table") and bool(eff_cols)
        eff_table_latex = ""
        if eff_show_table:
            # Показатели: (label, индекс в кортеже eff_col, знаков после запятой).
            _metric_defs = [
                (_L(r"Дебит $Q$ (медиана), тыс.м$^3$/сут", report_lang), 2, 2),
                (_L(r"Дебит $Q$ (среднее), тыс.м$^3$/сут", report_lang), 7, 2),
                (_L(r"Перепад $\Delta P$, кгс/см$^2$", report_lang), 3, 2),
                (_L(r"Нерабочее время, ч", report_lang), 4, 1),
                (_L(r"КИВ (рабочее время), \%", report_lang), 5, 1),
            ]
            def _mcell(c, idx, dec):
                return _fmt_num(c[idx], dec)

            if is_period:
                # ТЗ: транспонировано — строки = периоды, столбцы = показатели.
                # Таблица растёт ВНИЗ при добавлении периодов; ширина фиксирована.
                # PARITY с HTML (_buildAdaptationEffectivenessHtml, ветка isPeriod).
                # Заголовки — 2-строчные (\shortstack), чтобы длинные метки не вылезали
                # за узкие X-колонки (в multicolumn нет переноса).
                cols = [
                    (_L(r"\shortstack{$Q$ медиана\\тыс.м$^3$/сут}", report_lang), 2, 2),
                    (_L(r"\shortstack{$Q$ среднее\\тыс.м$^3$/сут}", report_lang), 7, 2),
                    (_L(r"\shortstack{$\Delta P$\\кгс/см$^2$}", report_lang), 3, 2),
                    (_L(r"\shortstack{Нерабочее\\время, ч}", report_lang), 4, 1),
                    (_L(r"\shortstack{КИВ, \%}", report_lang), 5, 1),
                ]
                tl = [r"{\footnotesize"]
                tl.append(r"\begin{tabularx}{\textwidth}"
                          r"{|>{\RaggedRight\arraybackslash}p{2.6cm}|"
                          + "".join([r">{\RaggedLeft\arraybackslash}X|"] * len(cols)) + "}")
                tl.append(r"\hline")
                tl.append(r"\rowcolor[HTML]{f3f4f6}")
                tl.append(r"\multicolumn{1}{|c|}{\textbf{%s}} & " % _L("Период", report_lang) + " & ".join(
                    r"\multicolumn{1}{c|}{\textbf{%s}}" % m[0] for m in cols) + r" \\")
                tl.append(r"\hline")
                for c in eff_cols:
                    tl.append(r"\textbf{%s} & " % c[1]
                              + " & ".join(_mcell(c, idx, dec) for (_l, idx, dec) in cols) + r" \\")
                    tl.append(r"\hline")
                tl.append(r"\end{tabularx}}")
                eff_table_latex = "\n".join(tl)
            else:
                # Адаптация — прежняя раскладка (столбцы = периоды).
                tl = [r"{\footnotesize"]
                tl.append(r"\begin{tabularx}{\textwidth}{|X|" + "|".join(["c"] * len(eff_cols)) + "|}")
                tl.append(r"\hline")
                tl.append(r"\textbf{%s} & " % _L("Показатель", report_lang)
                          + " & ".join(r"\textbf{%s}" % c[1] for c in eff_cols) + r" \\")
                tl.append(r"\hline")
                for mlabel, idx, dec in _metric_defs:
                    tl.append(mlabel + " & " + " & ".join(_fmt_num(c[idx], dec) for c in eff_cols) + r" \\")
                    tl.append(r"\hline")
                tl.append(r"\end{tabularx}}")
                eff_table_latex = "\n".join(tl)

        has_eff = bool(oq is not None or opt.get("score") is not None)
        base.update({
            "eff_lines_b2":                  lines_b2,
            "eff_lines_b1":                  lines_b1,
            "eff_show_b2":                   show_b2,
            "eff_show_b1":                   show_b1,
            "eff_intro":                     eff_on("intro"),
            "eff_captions":                  eff_on("captions"),
            "eff_show_table":                eff_show_table,
            "eff_table_latex":               eff_table_latex,
            "effectiveness_verdict":         _tex_escape(verdict) if verdict else "",
            "effectiveness_verdict_parts":   [{"lead": _tex_escape(vp["lead"]), "body": _tex_escape(vp["body"])} for vp in verdict_parts],
            "effectiveness_expert_title":    _tex_escape(_eff_v["title"]),
            "effectiveness_expert_text":     _tex_escape(_eff_expert_text),
            "effectiveness_expert_extra":    _tex_escape(_eff_expert_extra) if _eff_expert_extra else "",
            "effectiveness_expert_custom":   _tex_escape(_eff_expert_custom) if _eff_expert_custom else "",
            "effectiveness_expert_note":     _tex_escape(
                EFF_EXTERNAL_NOTE_EN if report_lang == "en" else EFF_EXTERNAL_NOTE)
                if _eff_ext_on else "",
            "effectiveness_supply_note":     _tex_escape(_eff_supply_text) if _eff_supply_on else "",
            "effectiveness_recommendations": _tex_escape(recommend) if recommend else "",
            "has_effectiveness":             has_eff,
            # has_data — признак «уже отформатирован» для _maybe_format_adapt_block
            # в роутере (иначе блок переформатируется без data_snapshot → пусто).
            "has_data":                      has_eff,
        })
        return base

    if kind == "reagent_irv_summary":
        # ═══ ПОЛНЫЙ рендер reagent_irv_summary (парность с HTML) ═══
        scores_raw = snap.get("scores") or []
        irv_results = snap.get("irv_results") or []
        br = snap.get("best_reagent") or {}
        period = snap.get("period") or {}
        choke_mm = snap.get("choke_mm")
        total_inj = snap.get("injections_total") or len(irv_results)
        merged_inj = snap.get("merged_injections") or len(irv_results)

        # ─── Таблица scores (11 колонок) ───
        scores_rows = []
        qty_by_reagent = {}  # суммарный расход по реагентам
        cnt_by_reagent = {}  # счётчик ИРВ
        total_qty = 0.0
        for it in irv_results:
            name = it.get("reagent") or ""
            if name:
                cnt_by_reagent[name] = cnt_by_reagent.get(name, 0) + 1
                q = it.get("qty")
                if q is not None:
                    qty_by_reagent[name] = qty_by_reagent.get(name, 0) + float(q)
                    total_qty += float(q)
        some_qty = total_qty > 0

        if isinstance(scores_raw, list):
            for s in sorted(scores_raw, key=lambda x: -(x.get("score") or 0)):
                name = s.get("reagent") or s.get("name") or "—"
                qty = qty_by_reagent.get(name)
                deg = s.get("degradation_slope")
                deg_fmt = (
                    f"{'+' if deg >= 0 else ''}{deg:.3f}/ИРВ"
                    if deg is not None else "—"
                )
                flags = s.get("flags") or []
                scores_rows.append({
                    # «комбинированный» — служебное имя от нашего кода, переводимо
                    "name":            _tex_escape(_L(str(name), report_lang)),
                    "irv_count":       cnt_by_reagent.get(name) or s.get("irv_count") or 0,
                    "valid_irv_count": s.get("valid_irv_count") or "—",
                    "qty_fmt":         _fmt_num(qty, 1) if qty else "—",
                    "q_per_unit_fmt":  _fmt_num(s.get("median_q_per_unit"), 3),
                    "dp_gain_fmt":     _fmt_num(s.get("median_dp_gain"), 2),
                    "effect_h_fmt":    _fmt_num(s.get("median_effect_hours"), 1),
                    "dp_area_fmt":     _fmt_num(s.get("median_dp_area"), 2),
                    "above_bl_fmt":    _fmt_num(s.get("median_above_baseline"), 0),  # % времени ≥ local baseline
                    "score_fmt":       _fmt_num(s.get("score"), 2),
                    "level_name":      _tex_escape(_L(str(s.get("level_name") or "—"), report_lang)),
                    "degradation_fmt": _tex_escape(deg_fmt),
                    "flags":           ", ".join(_tex_escape(str(f)) for f in flags) if flags else "",
                    # НОВОЕ: раздельные категории реакции и эффективности
                    "reaction_cat":      _tex_escape(_L(_reaction_label(s.get("reaction_category")), report_lang)),
                    "effectiveness_cat": _tex_escape(_L(str(s.get("effectiveness_category") or ""), report_lang)),
                })

        # ─── ТОП-2: 2-е место по Score (парность с HTML) ───
        # Источник: best_reagents[1] (новые снапшоты) или отсортированный scores[1]
        # (scores уже сортируется по убыв. Score → работает и на старых блоках).
        _sorted_scores = (sorted(scores_raw, key=lambda x: -(x.get("score") or 0))
                          if isinstance(scores_raw, list) else [])
        _best_reagents = snap.get("best_reagents") or []
        sr = (_best_reagents[1] if len(_best_reagents) > 1
              else (_sorted_scores[1] if len(_sorted_scores) > 1 else None))

        # НОВОЕ: раздельные топы по Реакции и Эффективности
        top_by_reaction = snap.get("top_by_reaction") or []
        top_by_effectiveness = snap.get("top_by_effectiveness") or []
        # Fallback: вычисляем из scores_raw, если в снапшоте нет топов
        if not top_by_effectiveness and isinstance(scores_raw, list):
            _with_eff = [s for s in scores_raw if s.get("effectiveness_score") is not None]
            if _with_eff:
                top_by_effectiveness = sorted(
                    _with_eff, key=lambda x: x.get("effectiveness_score") or 0, reverse=True
                )[:2]
        if not top_by_reaction and isinstance(scores_raw, list):
            _with_react = [s for s in scores_raw if s.get("reaction_score") is not None]
            if _with_react:
                top_by_reaction = sorted(
                    _with_react, key=lambda x: x.get("reaction_score") or 0, reverse=True
                )[:2]

        # ─── Детальная таблица ИРВ (11 колонок × N строк) ───
        irv_detail_rows = []
        for it in irv_results:
            m = it.get("metrics") or {}
            ext = it.get("extended") or {}
            t = (it.get("event_time") or "")[:16].replace("T", " ")
            inv = m.get("invalid_reason")
            irv_score = ext.get("score")
            irv_score_fmt = str(round(irv_score)) if irv_score is not None else "—"
            mc = it.get("merged_count") or 1
            qty_val = it.get("qty")
            qty_str = str(qty_val) if qty_val is not None else "—"
            if mc > 1:
                qty_str += f" ({mc})"
            # Флаг стабильного удержания
            is_stable = ext.get("is_stable_hold", False)
            stable_badge = r" \textcolor{green!55!black}{\textbf{🟢}}" if is_stable else ""
            irv_detail_rows.append({
                "event_time":   _tex_escape(t),
                "reagent":      _tex_escape(str(it.get("reagent") or "—")),
                "qty":          _tex_escape(qty_str),
                "duration_h":   _fmt_num(it.get("duration_hours"), 1),
                "q_per_unit":   _fmt_num(m.get("q_per_unit"), 2),
                "dp_gain":      _fmt_num(m.get("dp_gain"), 2),
                "effect_h":     _fmt_num(m.get("effect_duration_hours"), 1),
                "kiv_pct":      _fmt_num(m.get("utilisation_pct"), 1),
                "q_cumulative": _fmt_num(m.get("q_cumulative"), 2),
                "score":        irv_score_fmt + stable_badge,
                "status":       _tex_escape(inv) if inv else r"\textcolor{green!55!black}{$\checkmark$}",
            })

        # ─── Период и темп ───
        pf = period.get("from") or p.get("date_from") or ""
        pt = period.get("to") or p.get("date_to") or ""
        period_days = 0
        if pf and pt:
            try:
                from datetime import datetime as _dt
                d1 = _dt.fromisoformat(str(pf)[:19].replace("Z", ""))
                d2 = _dt.fromisoformat(str(pt)[:19].replace("Z", ""))
                period_days = max(1, (d2 - d1).days)
            except:
                period_days = 10  # fallback
        rate_per_day = total_inj / period_days if period_days > 0 else 0

        # ─── Нарратив «Описание словами» (7 пунктов) ───
        narrative = []
        # 1) Вбросов за период
        RN = _rn(report_lang)
        txt = RN["made"].format(d=period_days, n=total_inj)
        if merged_inj != total_inj:
            txt += RN["merged"].format(m=merged_inj)
        txt += "."
        narrative.append(_tex_escape(txt))
        # 2) Типов реагентов
        if scores_rows:
            narrative.append(_tex_escape(RN["types"].format(n=len(scores_rows))))
        # 3-4) Топ-2 по частоте
        by_cnt = sorted(scores_rows, key=lambda x: -x["irv_count"]) if scores_rows else []
        sum_cnt = sum(r["irv_count"] for r in by_cnt) or 1
        if by_cnt:
            top1 = by_cnt[0]
            pct1 = int(top1["irv_count"] / sum_cnt * 100)
            narrative.append(_tex_escape(RN["top1"].format(
                name=_L(str(top1["name"]), report_lang), n=top1["irv_count"], pct=pct1)))
            if len(by_cnt) > 1 and by_cnt[1]["irv_count"] > 0:
                top2 = by_cnt[1]
                pct2 = int(top2["irv_count"] / sum_cnt * 100)
                narrative.append(_tex_escape(RN["top2"].format(
                    name=_L(str(top2["name"]), report_lang), n=top2["irv_count"], pct=pct2)))
        # 5) Суммарный расход
        if some_qty and br:
            br_name = _L(str(br.get("reagent") or ""), report_lang)
            br_qty = qty_by_reagent.get(br_name, 0)
            narrative.append(_tex_escape(RN["total_qty"].format(
                q=f"{total_qty:.1f}", name=br_name, qn=f"{br_qty:.1f}")))
        # 6) Темп
        if rate_per_day > 0:
            narrative.append(_tex_escape(RN["rate"].format(
                r=f"{rate_per_day:.2f}", w=f"{rate_per_day*7:.1f}")))
        # 7) Лидеры по Эффективности и Реакции (НОВОЕ: раздельные топы)
        if top_by_effectiveness:
            e1 = top_by_effectiveness[0]
            eff_score = e1.get("effectiveness_score")
            eff_cat = e1.get("effectiveness_category") or ""
            narrative.append(_tex_escape(RN["eff1"].format(
                name=_L(str(e1.get("reagent") or ""), report_lang),
                score=round(eff_score) if eff_score is not None else "—",
                cat=_L(eff_cat, report_lang))))
            if len(top_by_effectiveness) > 1:
                e2 = top_by_effectiveness[1]
                eff_score2 = e2.get("effectiveness_score")
                narrative.append(_tex_escape(RN["eff2"].format(
                    name=_L(str(e2.get("reagent") or ""), report_lang),
                    score=round(eff_score2) if eff_score2 is not None else "—")))
        if top_by_reaction:
            r1 = top_by_reaction[0]
            react_score = r1.get("reaction_score")
            # Категория реакции — по скорости отклика (см. _reaction_label).
            react_cat = _reaction_label(r1.get("reaction_category"))
            narrative.append(_tex_escape(RN["react1"].format(
                name=_L(str(r1.get("reagent") or ""), report_lang),
                score=round(react_score) if react_score is not None else "—",
                cat=_L(react_cat, report_lang))))
        # Fallback для старых снапшотов (без новых топов)
        if not top_by_effectiveness and isinstance(br, dict) and br.get("reagent"):
            sc = br.get("score")
            sc_str = f"{sc*100:.0f}" if sc is not None else "—"
            lvl = br.get("level_name") or ""
            # fallback для старых снапшотов — та же фраза, но со Score
            narrative.append(_tex_escape(RN["eff1"].format(
                name=br.get("reagent"), score=sc_str, cat=_L(lvl, report_lang))))

        # ─── Плитки (НОВОЕ: раздельные топы по Эффективности и Реакции) ───
        # Эффективность
        if top_by_effectiveness:
            eff1 = top_by_effectiveness[0]
            eff1_name = _tex_escape(_L(str(eff1.get("reagent") or "—"), report_lang))
            eff1_score = eff1.get("effectiveness_score")
            eff1_score_fmt = f"{round(eff1_score)}\\%" if eff1_score is not None else "—"
            eff1_cat = _tex_escape(_L(str(eff1.get("effectiveness_category") or "—"), report_lang))
            eff2_name, eff2_score_fmt = "", ""
            if len(top_by_effectiveness) > 1:
                eff2 = top_by_effectiveness[1]
                eff2_name = _tex_escape(_L(str(eff2.get("reagent") or ""), report_lang))
                eff2_score = eff2.get("effectiveness_score")
                eff2_score_fmt = f"{round(eff2_score)}\\%" if eff2_score is not None else ""
        else:
            eff1_name, eff1_score_fmt, eff1_cat = "—", "—", "—"
            eff2_name, eff2_score_fmt = "", ""

        # Реакция
        if top_by_reaction:
            react1 = top_by_reaction[0]
            react1_name = _tex_escape(_L(str(react1.get("reagent") or "—"), report_lang))
            react1_score = react1.get("reaction_score")
            react1_score_fmt = f"{round(react1_score)}\\%" if react1_score is not None else "—"
            react1_cat = _tex_escape(_reaction_label(react1.get("reaction_category")) or "—")
            react2_name, react2_score_fmt = "", ""
            if len(top_by_reaction) > 1:
                react2 = top_by_reaction[1]
                react2_name = _tex_escape(_L(str(react2.get("reagent") or ""), report_lang))
                react2_score = react2.get("reaction_score")
                react2_score_fmt = f"{round(react2_score)}\\%" if react2_score is not None else ""
        else:
            react1_name, react1_score_fmt, react1_cat = "—", "—", "—"
            react2_name, react2_score_fmt = "", ""

        # Fallback для старых снапшотов
        if isinstance(br, dict):
            best_name = _tex_escape(str(br.get("reagent") or "—"))
            best_score = br.get("score")
            best_score_fmt = f"{best_score * 100:.0f}" if best_score is not None else "—"
            best_level = _tex_escape(str(br.get("level_name") or "—"))
            best_q_per_unit = _fmt_num(br.get("median_q_per_unit"), 2)
            best_effect_h = _fmt_num(br.get("median_effect_hours"), 1)
        else:
            best_name = _tex_escape(str(br or "—"))
            best_score_fmt = "—"
            best_level = "—"
            best_q_per_unit = "—"
            best_effect_h = "—"

        # ─── 2-е место (ТОП-2) — старый формат для совместимости ───
        if isinstance(sr, dict):
            second_name = _tex_escape(str(sr.get("reagent") or "—"))
            _sr_score = sr.get("score")
            second_score_fmt = f"{_sr_score * 100:.0f}" if _sr_score is not None else "—"
            second_level = _tex_escape(str(sr.get("level_name") or "—"))
            second_name_disp = f"2. {second_name}"
            second_sub = f"Score: {second_score_fmt} · {second_level}"
        else:
            second_name_disp = ""
            second_sub = ""

        # ─── Анализ периодичности вбросов (2.7) — зеркало chapter_render.js ───
        PL = _PERIODICITY_L.get(report_lang, _PERIODICITY_L["ru"])
        from datetime import datetime as _dt_p

        def _parse_evt(s):
            try:
                return _dt_p.fromisoformat(str(s)[:19].replace("Z", ""))
            except Exception:
                return None

        def _fmt_h(h):
            # Единицы — через каталог, чтобы EN-версия не оставалась русской.
            return (f"{h / 24:.2f} {_L('сут', report_lang)}" if h >= 24
                    else f"{h:.1f} {_L('ч', report_lang)}")

        parsed = []
        for it in irv_results:
            t = _parse_evt(it.get("event_time"))
            if t is not None and it.get("event_time"):
                parsed.append((t, it))
        parsed.sort(key=lambda x: x[0])
        ptimes = [pt for pt, _ in parsed]
        pitems = [it for _, it in parsed]

        periodicity = None
        if len(ptimes) >= 2:
            iv = [(ptimes[i] - ptimes[i - 1]).total_seconds() / 3600.0
                  for i in range(1, len(ptimes))]
            n_iv = len(iv)
            mean = sum(iv) / n_iv
            srt = sorted(iv)
            median = srt[(n_iv - 1) // 2] if n_iv % 2 else (srt[n_iv // 2 - 1] + srt[n_iv // 2]) / 2
            sd = (sum((x - mean) ** 2 for x in iv) / n_iv) ** 0.5
            cv = sd / mean if mean > 0 else 0.0
            regime = (PL["regular"] if cv < 0.3
                      else PL["moderate"] if cv < 0.6
                      else PL["irregular"])
            prows = []
            for i in range(len(pitems) - 1):
                t0 = (pitems[i].get("event_time") or "")[:16].replace("T", " ")
                t1 = (pitems[i + 1].get("event_time") or "")[:16].replace("T", " ")
                h = (ptimes[i + 1] - ptimes[i]).total_seconds() / 3600.0
                _ns = (pitems[i + 1].get("extended") or {}).get("score")
                prows.append({
                    "n":            i + 1,
                    "t0":           _tex_escape(t0),
                    "t1":           _tex_escape(t1),
                    "reagent_pair": _tex_escape(
                        f"{pitems[i].get('reagent') or '—'} → {pitems[i + 1].get('reagent') or '—'}"),
                    "h_fmt":        _tex_escape(_fmt_h(h)),
                    # Score→ ИРВ после интервала (парность с HTML колонкой «Score→»)
                    "score_next":   str(round(_ns)) if _ns is not None else "—",
                })

            # Корреляция «интервал ↔ Score следующего ИРВ» + анализ (зеркало HTML)
            iv_score_pairs = []
            for i in range(len(pitems) - 1):
                h = (ptimes[i + 1] - ptimes[i]).total_seconds() / 3600.0
                _ns = (pitems[i + 1].get("extended") or {}).get("score")
                if _ns is not None:
                    iv_score_pairs.append((h, float(_ns)))
            corr_str = "—"
            opt_interval_str = "—"
            analysis_lines = []
            if len(iv_score_pairs) >= 3:
                mH = sum(p[0] for p in iv_score_pairs) / len(iv_score_pairs)
                mS = sum(p[1] for p in iv_score_pairs) / len(iv_score_pairs)
                cov = sum((p[0] - mH) * (p[1] - mS) for p in iv_score_pairs)
                varH = sum((p[0] - mH) ** 2 for p in iv_score_pairs)
                varS = sum((p[1] - mS) ** 2 for p in iv_score_pairs)
                denom = (varH * varS) ** 0.5
                corr = cov / denom if denom > 0 else 0.0
                corr_str = f"{corr:.2f}"
                sc_sorted = sorted(p[1] for p in iv_score_pairs)
                _m = len(sc_sorted)
                sc_median = (sc_sorted[(_m - 1) // 2] if _m % 2
                             else (sc_sorted[_m // 2 - 1] + sc_sorted[_m // 2]) / 2)
                good = [p[0] for p in iv_score_pairs if p[1] >= sc_median]
                if good:
                    opt_interval_str = f"{_fmt_h(min(good))} – {_fmt_h(max(good))}"
                h_sorted = sorted(p[0] for p in iv_score_pairs)
                q1 = h_sorted[int(len(h_sorted) * 0.33)]
                q2 = h_sorted[int(len(h_sorted) * 0.67)]

                def _avg_sc(arr):
                    return round(sum(p[1] for p in arr) / len(arr)) if arr else None
                grp_short = [p for p in iv_score_pairs if p[0] <= q1]
                grp_mid = [p for p in iv_score_pairs if q1 < p[0] <= q2]
                grp_long = [p for p in iv_score_pairs if p[0] > q2]

                def _cat(v):
                    return PL["cat_good"] if v >= 70 else PL["cat_mid"] if v >= 45 else PL["cat_low"]
                # Диапазоны словами (без math-mode → безопасно для xelatex)
                groups = [g for g in (
                    {"name": PL["grp_short"], "range": PL["range_up_to"].format(v=_fmt_h(q1)),
                     "sc": _avg_sc(grp_short), "n": len(grp_short)},
                    {"name": PL["grp_mid"], "range": PL["range_between"].format(a=_fmt_h(q1), b=_fmt_h(q2)),
                     "sc": _avg_sc(grp_mid), "n": len(grp_mid)},
                    {"name": PL["grp_long"], "range": PL["range_more"].format(v=_fmt_h(q2)),
                     "sc": _avg_sc(grp_long), "n": len(grp_long)},
                ) if g["sc"] is not None and g["n"] >= 2]
                if len(groups) >= 2:
                    best_g = max(groups, key=lambda g: g["sc"])
                    worst_g = min(groups, key=lambda g: g["sc"])
                    corr_desc = (PL["corr_weak"] if abs(corr) < 0.15
                                 else PL["corr_pos"] if corr > 0
                                 else PL["corr_neg"])

                    def _grp_line(g):
                        return (r"\textbf{" + _tex_escape(g["name"] + PL["grp_suffix"]) + "} "
                                + _tex_escape(PL["score_line"].format(
                                    rng=g["range"], sc=g["sc"], cat=_cat(g["sc"]), n=g["n"])))
                    analysis_lines = [
                        _tex_escape(f"{corr_desc} (r={corr_str})."),
                        _grp_line(best_g),
                        _grp_line(worst_g),
                        r"\textbf{" + PL["recommend"] + "} " + _tex_escape(
                            PL["recommend_body"].format(rng=best_g["range"])),
                    ]

            periodicity = {
                "n":          n_iv,
                "n_inj":      len(ptimes),
                "mean_fmt":   _tex_escape(_fmt_h(mean)),
                "median_fmt": _tex_escape(_fmt_h(median)),
                "min_fmt":    _tex_escape(_fmt_h(srt[0])),
                "max_fmt":    _tex_escape(_fmt_h(srt[-1])),
                "sd_fmt":     _tex_escape(_fmt_h(sd)),
                "cv_fmt":     f"{cv:.2f}",
                "regime":     _tex_escape(regime),
                "corr_str":   _tex_escape(corr_str),
                "opt_interval": _tex_escape(opt_interval_str),
                "analysis":   analysis_lines,
                "rows":       prows,
            }

        base.update({
            # Плитки
            "injections_total":  total_inj,
            "merged_injections": merged_inj,
            "irv_count":         snap.get("irv_count") or len(irv_results),
            # НОВОЕ: раздельные топы по Эффективности и Реакции
            "eff1_name":         eff1_name,
            "eff1_score":        eff1_score_fmt,
            "eff1_cat":          eff1_cat,
            "eff2_name":         eff2_name,
            "eff2_score":        eff2_score_fmt,
            "react1_name":       react1_name,
            "react1_score":      react1_score_fmt,
            "react1_cat":        react1_cat,
            "react2_name":       react2_name,
            "react2_score":      react2_score_fmt,
            "has_new_tops":      bool(top_by_effectiveness or top_by_reaction),
            # Fallback (старый формат)
            "best_reagent":      best_name,
            "best_score_fmt":    best_score_fmt,
            "best_level":        best_level,
            "best_q_per_unit":   best_q_per_unit,
            "best_effect_h":     best_effect_h,
            # ТОП-2: 2-е место внутри плитки (парность с HTML-картой)
            "second_name_disp":  second_name_disp,
            "second_sub":        second_sub,
            "has_second":        bool(sr),
            "choke_mm":          _fmt_num(choke_mm, 1) if choke_mm else "—",
            "total_qty":         _fmt_num(total_qty, 1) if some_qty else "—",
            "rate_per_day":      _fmt_num(rate_per_day, 2) if rate_per_day > 0 else "—",
            "reagent_types":     len(scores_rows),
            # Нарратив
            "narrative":         narrative,
            # Таблица scores (11 колонок)
            "scores":            scores_rows,
            # Детальная таблица ИРВ
            "irv_details":       irv_detail_rows,
            # Анализ периодичности вбросов (2.7)
            "periodicity":       periodicity,
            "has_data":          bool(scores_rows or irv_results or total_inj),
        })
        return base

    # adaptation_period_analysis (полная сводка с 15+ полями)
    adapt = snap.get("adaptation") or {}
    # ЕДИНЫЙ ИСТОЧНИК ЧИСЕЛ: всё, что печатается по текущему периоду
    # (плитки, таблица статистики, сравнительная таблица), считается по ряду
    # chart_data — тому самому, что нарисован на графиках и по которому
    # построен спектр. Готовые поля снапшота (flow_median/dp_median/…)
    # посчитаны по другому ряду и расходились с графиком: скв.98 за май
    # 8.92 в таблице против 8.10 на графике.
    _ss = _series_stats(adapt.get("chart_data"))
    if _ss.get("flow_median") is not None:
        adapt = dict(adapt)
        adapt.update({k: v for k, v in {
            "flow_median": _ss["flow_median"], "flow_avg": _ss["flow_avg"],
            "dp_median":   _ss["dp_median"],   "dp_avg":   _ss["dp_avg"],
            "p_tube_median": _ss["p_tube_median"], "p_tube_avg": _ss["p_tube_avg"],
            "p_line_median": _ss["p_line_median"], "p_line_avg": _ss["p_line_avg"],
            "q_min": _ss["flow_min"], "q_max": _ss["flow_max"],
        }.items() if v is not None})
    obs = snap.get("observation") or {}
    b1 = snap.get("b1") or {}
    cmp_ = snap.get("comparison") or {}
    opt = snap.get("optimal") or {}
    seg = snap.get("segment_analysis") or {}

    # Сегментный анализ берётся ТОЛЬКО из снапшота (если есть).
    # Автоматическое обогащение отключено — пользователь должен добавить
    # блок segment_analysis вручную через wizard, если нужен.

    # ─── Intro (введение с датчиками) ───
    # Если intro есть в снапшоте — используем. Иначе формируем из дат + датчиков SMOD.
    intro = adapt.get("intro") or {}
    intro_text = intro.get("intro_text_tex") or intro.get("intro_text") or ""
    # Старая формулировка заморожена в снапшотах уже сохранённых блоков
    # (adaptation.intro.intro_text). Генератор пишет новую, но пересохранять
    # сотни снапшотов ради одной фразы нельзя — подменяем на рендере.
    intro_text = _rewrite_intro_phrase(intro_text)
    if report_lang == "en":
        intro_text = _intro_to_en(intro_text)


    if not intro_text and db is not None:
        # Формируем intro динамически из снапшота + БД
        try:
            from datetime import datetime as _dt
            well_id = b.get("well_id")
            date_from = adapt.get("date_from") or p.get("date_from") or ""
            date_to = adapt.get("date_to") or p.get("date_to") or ""

            # Форматируем даты
            try:
                df_dt = _dt.fromisoformat(str(date_from)[:19].replace("Z", ""))
                date_from_fmt = df_dt.strftime("%d.%m.%Y")
            except:
                date_from_fmt = str(date_from)[:10]
            try:
                dt_dt = _dt.fromisoformat(str(date_to)[:19].replace("Z", ""))
                date_to_fmt = dt_dt.strftime("%d.%m.%Y")
            except:
                date_to_fmt = str(date_to)[:10]

            # Получаем номер скважины
            well_number = "—"
            if well_id:
                row = db.execute(text("SELECT number FROM wells WHERE id = :wid"), {"wid": well_id}).fetchone()
                if row:
                    well_number = str(row[0])

            # Получаем датчики SMOD
            sensors_info = []
            sensor_serials = []
            sensor_model = None
            if well_id and date_from and date_to:
                rows = db.execute(text("""
                    SELECT e.serial_number, e.name
                    FROM equipment_installation ei
                    JOIN equipment e ON e.id = ei.equipment_id
                    WHERE ei.well_id = :wid
                      AND ei.installed_at <= :dt_to
                      AND (ei.removed_at IS NULL OR ei.removed_at >= :dt_from)
                      AND e.name ILIKE '%SMOD%'
                    ORDER BY ei.installed_at ASC
                """), {"wid": well_id, "dt_from": date_from, "dt_to": date_to}).fetchall()
                for serial, name in rows:
                    sensor_serials.append(serial)
                    if not sensor_model and name:
                        sensor_model = name

            # Формируем текст введения по ТЗ
            if sensor_serials:
                serials_str = ", ".join(sensor_serials)
                model_str = sensor_model or "SMOD"
                intro_text = (
                    # Формулировка задана заказчиком (2026-07-29).
                    f"В период с {date_from_fmt} по {date_to_fmt} в рамках оптимизации "
                    f"работы скважины проводилось дозирование ТПАВ с выбранной "
                    f"периодичностью. "
                    f"Параметры работы скважины фиксировались в режиме реального времени "
                    f"датчиками {model_str} (серийные номера: {serials_str}). "
                    f"Частота опроса — 1 измерение в минуту."
                )
            else:
                intro_text = (
                    # Формулировка задана заказчиком (2026-07-29).
                    f"В период с {date_from_fmt} по {date_to_fmt} в рамках оптимизации "
                    f"работы скважины проводилось дозирование ТПАВ с выбранной "
                    f"периодичностью."
                )
        except Exception:
            log.exception("adaptation block intro generation failed for block %s", b.get("block_id"))

    # Флаги новых секций (parts) — PARITY с chapter_render.js.
    # setup_description / sensor_table — по умолчанию ВКЛ; flow_methodology — ВЫКЛ.
    _pp = p.get("parts") or {}
    base.update({
        "intro_text":       _tex_escape(str(intro_text)[:2000]),
        "has_intro":        bool(intro_text),
        # sensors — список словарей, уже экранированы в _format_stage_for_latex
        "sensors":          intro.get("sensors") or [],
        "show_setup_description": _pp.get("setup_description") is not False,
        "show_sensor_table":      _pp.get("sensor_table") is not False,
        "show_flow_methodology":  _pp.get("flow_methodology") is not False,
    })

    # ─── Adaptation (R) метрики ───
    base.update({
        "adapt_flow_median_fmt":   _fmt_num(adapt.get("flow_median"),     2),
        "adapt_flow_avg_fmt":      _fmt_num(adapt.get("flow_avg"),        2),
        "adapt_dp_median_fmt":     _fmt_num(adapt.get("dp_median"),       2),
        "adapt_dp_avg_fmt":        _fmt_num(adapt.get("dp_avg"),          2),
        "adapt_p_tube_fmt":        _fmt_num(adapt.get("p_tube_median"),   2),
        "adapt_p_line_fmt":        _fmt_num(adapt.get("p_line_median"),   2),
        "adapt_utilization_fmt":   _fmt_num(adapt.get("utilization_pct"), 1),
        "adapt_working_hours_fmt": _fmt_num(adapt.get("working_hours"),   1),
        "adapt_duration_days":     adapt.get("duration_days") or 0,
        "adapt_purge_count":       adapt.get("purge_count") or 0,
        "adapt_reagent_count":     adapt.get("reagent_count") or 0,
    })

    # ─── Продувки: 2 таблицы — ПОЛНЫЕ (анализ) + ПРОЧИЕ (неполные) ───
    # Счёт продувок скважины = только полные (3 фазы). Неполные подсвечиваем отдельно.
    _complete_rows, _other_rows = [], []
    _sum_v = _sum_b = 0.0
    for _c in (adapt.get("purge_cycles") or []):
        if _c.get("complete"):
            _sum_v += float(_c.get("venting_min") or 0)
            _sum_b += float(_c.get("buildup_min") or 0)
            _complete_rows.append({
                "n":        len(_complete_rows) + 1,
                "start":    _tex_escape((_c.get("start") or "—").replace("T", " ")),
                "venting":  _fmt_num(_c.get("venting_min"), 1),
                "buildup":  _fmt_num(_c.get("buildup_min"), 1),
                "total":    _fmt_num(_c.get("total_min"), 1),
                "p_start":  _fmt_num(_c.get("p_start"), 1),
                "p_bottom": _fmt_num(_c.get("p_bottom"), 1),
                "p_end":    _fmt_num(_c.get("p_end"), 1),
                # источник строки приходит из снапшота по-русски — переводим на выводе
                "source":   _tex_escape(_L(_c.get("source") or "событие", report_lang)),
            })
        else:
            # Неполная продувка → «Прочие события»: тип «продувка», примечание = описание
            # из БД (пусто → «—»; НЕ выдумываем «нет фазы»/«недостаток»).
            _other_rows.append({
                "_sk":     _c.get("start") or "",
                "start":   _tex_escape((_c.get("start") or "—").replace("T", " ")),
                "type":    _tex_escape(_L(_c.get("type_label") or "продувка", report_lang)),
                "venting": _fmt_num(_c.get("venting_min"), 1),
                "note":    _tex_escape(_note_en(_c.get("descr") or "—", report_lang)),
            })
    # Прочие события (НЕ вброс, НЕ замер давления, НЕ полный цикл продувки):
    # лубрикатор / штуцер / тех-обслуживание / оборудование — тип и описание из БД.
    for _oe in (adapt.get("other_events") or []):
        _other_rows.append({
            "_sk":     _oe.get("start") or "",
            "start":   _tex_escape((_oe.get("start") or "—").replace("T", " ")),
            "type":    _tex_escape(_L(_oe.get("type_label") or _oe.get("type") or "прочее", report_lang)),
            "venting": "—",
            "note":    _tex_escape(_note_en(_oe.get("descr") or "—", report_lang)),
        })
    # Хронологический порядок (журнал), затем сквозная нумерация.
    _other_rows.sort(key=lambda _r: _r["_sk"])
    for _i, _r in enumerate(_other_rows):
        _r["n"] = _i + 1
    base.update({
        "purge_analysis_rows":  _complete_rows,
        "purge_other_rows":     _other_rows,
        "purge_venting_sum_fmt": _fmt_num(_sum_v, 1),
        "purge_buildup_sum_fmt": _fmt_num(_sum_b, 1),
        "purge_total_sum_fmt":   _fmt_num(_sum_v + _sum_b, 1),
        "purge_complete_count":  len(_complete_rows),
        "purge_other_count":     len(_other_rows),
        "show_purge_analysis":   _pp.get("purge_analysis") is not False,
        "has_purge_analysis":    bool(_complete_rows),
        "has_purge_other":       bool(_other_rows),
        "has_any_purge":         bool(_complete_rows or _other_rows),
    })

    # ─── Аналитический вывод по продувкам (ТЗ п.6, только «Отчёт за период») ───
    # Средние по полным циклам + доля простоя продувок + влияние на КИВ + потери газа.
    _pc = len(_complete_rows)
    _purge_dt_h = (_sum_v + _sum_b) / 60.0            # простой из-за продувок, ч
    _tot_dt_h = adapt.get("downtime_hours") or 0.0    # общий простой скважины, ч
    _dur_h = (adapt.get("duration_days") or 0) * 24.0
    if not _dur_h:
        _dur_h = (adapt.get("working_hours") or 0.0) + _tot_dt_h
    _flow_med = adapt.get("flow_median")
    _kiv_loss_pp = (_purge_dt_h / _dur_h * 100.0) if _dur_h else None          # п.п. КИВ
    _purge_share = (_purge_dt_h / _tot_dt_h * 100.0) if _tot_dt_h else None    # % простоя
    _prod_loss = (float(_flow_med) * _purge_dt_h / 24.0) if _flow_med else None  # недобор, тыс.м³
    _gas_vent = adapt.get("purge_loss_total")         # стравлено в атмосферу, тыс.м³
    base.update({
        "purge_concl":            bool(_pc),
        "purge_avg_venting_fmt":  _fmt_num(_sum_v / _pc, 1) if _pc else "—",
        "purge_avg_buildup_fmt":  _fmt_num(_sum_b / _pc, 1) if _pc else "—",
        "purge_avg_cycle_fmt":    _fmt_num((_sum_v + _sum_b) / _pc, 1) if _pc else "—",
        "purge_downtime_h_fmt":   _fmt_num(_purge_dt_h, 1),
        "purge_share_fmt":        _fmt_num(_purge_share, 1) if _purge_share is not None else "—",
        "purge_kiv_loss_fmt":     _fmt_num(_kiv_loss_pp, 1) if _kiv_loss_pp is not None else "—",
        "purge_prod_loss_fmt":    _fmt_num(_prod_loss, 1) if _prod_loss is not None else "—",
        "purge_gas_vent_fmt":     _fmt_num(_gas_vent, 1) if _gas_vent is not None else "—",
    })

    # ─── Богатая таблица сравнения B1·B2·R·R★ + дельты (3.2) ───
    # Парность с chapter_render.js / wz5RenderCompare — единая логика.
    _b1_qmed = b1.get("q_total_median") or b1.get("q_working_median") or b1.get("flow_median")
    _b1_qavg = b1.get("q_total_avg") or b1.get("q_working_avg") or b1.get("flow_avg")
    _b1_shut = (b1.get("shutdown_min_total") / 60.0) if b1.get("shutdown_min_total") is not None else b1.get("downtime_hours")
    _cmp_defs = [
        ("section", "Дебит"),
        ("Q медиана", "тыс.м³/сут", _b1_qmed, obs.get("flow_median"), adapt.get("flow_median"), opt.get("flow_median")),
        ("Q среднее", "тыс.м³/сут", _b1_qavg, obs.get("flow_avg"), adapt.get("flow_avg"), opt.get("flow_avg")),
        ("Q максимум", "тыс.м³/сут", None, obs.get("q_max"), adapt.get("q_max"), opt.get("q_max")),
        ("Q накопл.", "тыс.м³", None, obs.get("flow_cumulative"), adapt.get("flow_cumulative"), opt.get("flow_cumulative")),
        ("section", "Давления и ΔP"),
        ("ΔP медиана", "кгс/см²", b1.get("dp_median"), obs.get("dp_median"), adapt.get("dp_median"), opt.get("dp_median")),
        ("ΔP среднее", "кгс/см²", b1.get("dp_avg"), obs.get("dp_avg"), adapt.get("dp_avg"), opt.get("dp_avg")),
        ("P трубное мед.", "кгс/см²", b1.get("p_wellhead_median") or b1.get("p_tube_median"), obs.get("p_tube_median"), adapt.get("p_tube_median"), opt.get("p_tube_median")),
        ("P линейное мед.", "кгс/см²", b1.get("p_flowline_median") or b1.get("p_line_median"), obs.get("p_line_median"), adapt.get("p_line_median"), opt.get("p_line_median")),
        ("section", "Режим работы"),
        ("КИВ", "%", None, obs.get("utilization_pct"), adapt.get("utilization_pct"), opt.get("utilization_pct")),
        ("Простой", "ч", _b1_shut, obs.get("downtime_hours"), adapt.get("downtime_hours"), opt.get("downtime_hours")),
        ("Вбросов реагента", "шт", None, obs.get("reagent_count"), adapt.get("reagent_count"), opt.get("reagent_count")),
        ("Продувок", "шт", None, obs.get("purge_count"), adapt.get("purge_count"), opt.get("purge_count")),
        ("Длительность", "сут", b1.get("days_count"), obs.get("duration_days"), adapt.get("duration_days"), opt.get("duration_days")),
    ]
    # ΔP: РОСТ = улучшение (вспенивание/вынос воды) → НЕ в lower_better (ТЗ, глобально).
    _lower_better = {"Простой", "Продувок"}
    def _cnum(v):
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    _cls_color = {"flat": "gray", "pos": "green!55!black", "neg": "red!70!black"}
    def _dcell(cur, base, label):
        cur, base = _cnum(cur), _cnum(base)
        if cur is None or base is None or base == 0:
            return {"text": "---", "cls": "flat", "color": "gray"}
        diff = cur - base
        pct = diff / abs(base) * 100.0
        better = (diff < 0) if label in _lower_better else (diff > 0)
        cls = "flat" if abs(pct) < 5 else ("pos" if better else "neg")
        s = "+" if diff >= 0 else ""
        return {"text": rf"{s}{diff:.2f} ({s}{pct:.1f}\%)", "cls": cls, "color": _cls_color[cls]}
    # Выбор колонок (только глава «Период», kind == 'period_full_analysis'):
    # params.parts.cmp_* — какие этапы и дельты показывать. Дельта скрывается, если
    # выключена любая из её баз. Адаптация — все колонки (ключей нет → дефолт ВКЛ),
    # раскладка прежняя. PARITY: _buildAdaptationPeriodAnalysisHtml (chapter_render.js).
    _cmp_on = lambda k: _pp.get(k) is not False  # noqa: E731
    _cmp_col_defs = [
        ("cmp_b1",      _L(r"\textbf{\shortstack{УзКорГаз\\(сводки)}}", report_lang), "R{1.5cm}", "b1"),
        ("cmp_b2",      _L(r"\textbf{Набл.}", report_lang),                "R{1.3cm}", "b2"),
        ("cmp_r",       _L(r"\textbf{Адапт.}", report_lang),               "R{1.3cm}", "r"),
        ("cmp_rstar",   _L(r"\textbf{Оптим.}", report_lang),
         r">{\columncolor[HTML]{fef9e7}}R{1.3cm}", "rs"),
        ("cmp_d_r_b2",  _L(r"\textbf{\shortstack{$\Delta$ Адапт.\\/ Набл.}}", report_lang),    "X", "d_r_b2"),
        ("cmp_d_r_b1",  _L(r"\textbf{\shortstack{$\Delta$ Адапт.\\/ УзКорГаз}}", report_lang), "X", "d_r_b1"),
        ("cmp_d_rs_b2", _L(r"\textbf{\shortstack{$\Delta$ Оптим.\\/ Набл.}}", report_lang),    "X", "d_rs_b2"),
    ]
    _cmp_period_name = _L("Период", report_lang)
    # Доп. база «Этап Адаптация» (глава «Периоды»): snap.histAdaptation, snapshot-only.
    _cmp_hist = (snap.get("histAdaptation") or {}) if is_period else {}
    _has_cmp_hist = _cmp_hist.get("flow_median") is not None
    if is_period:
        # Глава «Периоды»: колонка «Адапт.» здесь — ТЕКУЩИЙ отчётный период
        # (legacy-ключ 'adaptation' снапшота), а базы сравнения — этап Наблюдения
        # и данные заказчика. Подписи — по смыслу: «<Месяц Год>» текущего периода
        # и «Этап Наблюдение». PARITY: chapter_render.js (та же ветка isPeriod).
        _ptitle = str(snap.get("periodTitle") or "").strip()
        if _ptitle.lower().startswith("отчёт "):
            _ptitle = _ptitle[6:].strip()
        # Метка периода («Июнь 2026») приходит из БД по-русски: словарём
        # целиком не переводится — заменяем название месяца внутри строки.
        _ptitle = _title_en(_ptitle, report_lang)
        _cmp_period_name = _tex_escape(_ptitle) if _ptitle else _L("Период", report_lang)
        _pwords = ([_tex_escape(w) for w in _ptitle.split()]
                   or [_tex_escape(_L("Период", report_lang))])
        _phdr = (r"\textbf{\shortstack{%s}}" % r"\\".join(_pwords)
                 if len(_pwords) > 1 else r"\textbf{%s}" % _pwords[0])
        _cmp_col_defs = (
            [("cmp_b1",      r"\textbf{\shortstack{УзКорГаз\\(сводки)}}",       "R{1.5cm}", "b1"),
             ("cmp_b2",      _L(r"\textbf{\shortstack{Этап\\Наблюдение}}", report_lang),         "R{1.8cm}", "b2")]
            + ([("cmp_hist", _L(r"\textbf{\shortstack{Этап\\Адаптация}}", report_lang),          "R{1.8cm}", "hist")]
               if _has_cmp_hist else [])
            + [("cmp_r",     _phdr,                                             "R{1.6cm}", "r"),
               ("cmp_rstar", _L(r"\textbf{Оптим.}", report_lang),
                r">{\columncolor[HTML]{fef9e7}}R{1.3cm}", "rs"),
               ("cmp_d_r_b2", _L(r"\textbf{\shortstack{$\Delta$ Период\\/ Набл.}}", report_lang),    "X", "d_r_b2")]
            + ([("cmp_d_r_hist", _L(r"\textbf{\shortstack{$\Delta$ Период\\/ Адапт.}}", report_lang), "X", "d_r_hist")]
               if _has_cmp_hist else [])
            + [("cmp_d_r_b1",  _L(r"\textbf{\shortstack{$\Delta$ Период\\/ УзКорГаз}}", report_lang),  "X", "d_r_b1"),
               ("cmp_d_rs_b2", _L(r"\textbf{\shortstack{$\Delta$ Оптим.\\/ Набл.}}", report_lang),     "X", "d_rs_b2")]
        )
    # Дельта требует обе свои базы включёнными.
    _cmp_delta_bases = {
        "cmp_d_r_b2":   ("cmp_r", "cmp_b2"),
        "cmp_d_r_b1":   ("cmp_r", "cmp_b1"),
        "cmp_d_r_hist": ("cmp_r", "cmp_hist"),
        "cmp_d_rs_b2":  ("cmp_rstar", "cmp_b2"),
    }
    # Значения «Этап Адаптация» по метрикам (ключи = label строк). PARITY: JS hv.
    _hist_by_lbl = {
        "Q медиана": _cmp_hist.get("flow_median"), "Q среднее": _cmp_hist.get("flow_avg"),
        "Q максимум": _cmp_hist.get("q_max"), "Q накопл.": _cmp_hist.get("flow_cumulative"),
        "ΔP медиана": _cmp_hist.get("dp_median"), "ΔP среднее": _cmp_hist.get("dp_avg"),
        "P трубное мед.": _cmp_hist.get("p_tube_median"),
        "P линейное мед.": _cmp_hist.get("p_line_median"),
        "КИВ": _cmp_hist.get("utilization_pct"), "Простой": _cmp_hist.get("downtime_hours"),
        "Вбросов реагента": _cmp_hist.get("reagent_count"),
        "Продувок": _cmp_hist.get("purge_count"),
        "Длительность": _cmp_hist.get("duration_days"),
    } if _has_cmp_hist else {}
    _cmp_cols = [c for c in _cmp_col_defs
                 if _cmp_on(c[0])
                 and all(_cmp_on(b) for b in _cmp_delta_bases.get(c[0], ()))]

    _cmp_rich = []
    for d in _cmp_defs:
        if d[0] == "section":
            _cmp_rich.append({"section": _tex_escape(_L(d[1], report_lang))})
            continue
        _lbl, _unit, _b1v, _b2v, _rv, _rsv = d
        _histv = _hist_by_lbl.get(_lbl)
        _vals = {
            "b1": _fmt_num(_b1v, 2), "b2": _fmt_num(_b2v, 2),
            "r": _fmt_num(_rv, 2), "rs": _fmt_num(_rsv, 2),
            "hist": _fmt_num(_histv, 2),
            "d_r_b2": _dcell(_rv, _b2v, _lbl),
            "d_r_b1": _dcell(_rv, _b1v, _lbl),
            "d_r_hist": _dcell(_rv, _histv, _lbl),
            "d_rs_b2": _dcell(_rsv, _b2v, _lbl),
        }
        # cells — только выбранные колонки (ветка периода в .tex); b1/b2/r/rs/d_* —
        # прежние поля для ветки Адаптации (не трогаем).
        _cells = []
        for _key, _hdr, _spec, _field in _cmp_cols:
            _v = _vals[_field]
            _cells.append(_v if isinstance(_v, str)
                          else r"\textcolor{%s}{%s}" % (_v["color"], _v["text"]))
        _cmp_rich.append(dict(_vals, label=_tex_escape(_L(_lbl, report_lang)),
                              unit=_tex_escape(_L(_unit, report_lang)), cells=_cells))

    # Спека колонок: 1-я колонка — показатель; дельты — гибкие X. Если ни одной X
    # (все дельты выключены), X делаем 1-й колонкой — tabularx требует хотя бы одну.
    _has_x = any(c[2] == "X" for c in _cmp_cols)
    _cmp_first = r"P{3.3cm}" if _has_x else r">{\RaggedRight\arraybackslash}X"
    _cmp_specs = [(r">{\RaggedLeft\arraybackslash}X" if c[2] == "X" else c[2])
                  for c in _cmp_cols]
    # Галочка «Таблица сравнения» (parts.comparison_table) — PARITY с HTML: раньше PDF
    # печатал таблицу всегда, игнорируя переключатель. Чиним ТОЛЬКО для периода;
    # в Адаптации поведение прежнее (всегда показывать) — глава заморожена.
    # Признак периода — is_period (params.chapter), а НЕ kind: _format_period_block
    # зовёт этот форматтер с kind='adaptation_period_analysis' (period-вид
    # восстанавливается только в base['kind'] для .tex-диспетчера).
    base.update({
        "cmp_rich": _cmp_rich,
        "has_cmp_rich": ((_cmp_on("comparison_table") and bool(_cmp_cols))
                         if is_period else True),
        # Шапка переводится здесь, на выводе: ключи колонок (c[0]) и логика
        # включения остаются русскими/неизменными.
        "cmp_headers": [_L(c[1], report_lang) for c in _cmp_cols],
        "cmp_colspec": "|" + _cmp_first + "|" + "|".join(_cmp_specs) + "|",
        "cmp_ncols": len(_cmp_cols) + 1,
        "cmp_period_name": _cmp_period_name,
        "cmp_has_hist": _has_cmp_hist,
    })

    # ─── Стат-таблица (1.4): из chart_data, ПАРНОСТЬ с chapter_render.js ───
    # Активные точки: q>0 (отсев простоя/ложных нулей — инвариант проекта).
    _active_pts = []
    for p in (adapt.get("chart_data") or []):
        q = p.get("q")
        try:
            if q is not None and float(q) > 0:
                _active_pts.append(p)
        except (TypeError, ValueError):
            continue
    def _stat_row(label, key):
        xs = []
        for p in _active_pts:
            v = p.get(key)
            if v is None or isinstance(v, bool):
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if fv == fv:  # not NaN
                xs.append(fv)
        if not xs:
            return None
        n = len(xs)
        mean = sum(xs) / n
        srt = sorted(xs)
        median = srt[n // 2] if n % 2 else (srt[n // 2 - 1] + srt[n // 2]) / 2.0
        sd = (sum((x - mean) ** 2 for x in xs) / n) ** 0.5
        return {
            "label": _tex_escape(label),
            "mean": _fmt_num(mean, 2), "median": _fmt_num(median, 2),
            "min": _fmt_num(srt[0], 2), "max": _fmt_num(srt[-1], 2),
            "sd": _fmt_num(sd, 2),
        }
    # Среднее и медиану берём из adapt (приведён к ряду графиков выше) — те же
    # значения показывают плитки «Сводные показатели» и сравнительная таблица.
    # Раньше таблица считала их сама по активным точкам (q>0) и расходилась с
    # плитками (18.28 против 18.13 на скв.128 за июнь) — в одном документе было
    # два разных «средних дебита». Мин/макс/σ остаются расчётными: их больше
    # нигде нет, противоречить нечему.
    def _stat_row_snap(label, key, mean_v, median_v, min_v=None, max_v=None):
        r = _stat_row(label, key)
        if not r:
            return None
        if mean_v is not None:
            r["mean"] = _fmt_num(mean_v, 2)
        if median_v is not None:
            r["median"] = _fmt_num(median_v, 2)
        if min_v is not None:
            r["min"] = _fmt_num(min_v, 2)
        if max_v is not None:
            r["max"] = _fmt_num(max_v, 2)
        return r

    _stat_rows = [r for r in [
        _stat_row_snap(_L("Дебит Q, тыс.м³/сут", report_lang), "q",
                       adapt.get("flow_avg"), adapt.get("flow_median"),
                       adapt.get("q_min"), adapt.get("q_max")),
        _stat_row_snap(_L("P трубное, кгс/см²", report_lang), "p_tube",
                       adapt.get("p_tube_avg"), adapt.get("p_tube_median")),
        _stat_row_snap(_L("P линейное, кгс/см²", report_lang), "p_line",
                       adapt.get("p_line_avg"), adapt.get("p_line_median")),
        _stat_row_snap(_L("Перепад ΔP, кгс/см²", report_lang), "dp",
                       adapt.get("dp_avg"), adapt.get("dp_median")),
    ] if r]
    # Нарратив этапа адаптации (продолжался N сут / давления / тренды / анализ
    # трендов) — ПАРНОСТЬ с HTML (chapter_render.js: adapt.narrative). Раньше в
    # PDF не выводился. Рисуется сразу после таблицы статпоказателей.
    _period_narr = str(adapt.get("narrative") or "")
    base.update({
        "period_narrative":        _narrative_to_latex(_period_narr) if _period_narr else "",
    })
    base.update({
        "stat_rows":               _stat_rows,
        "has_stat_table":          bool(_stat_rows),
        "stat_purge_count":        adapt.get("purge_count") if adapt.get("purge_count") is not None else None,
        "stat_working_hours_fmt":  _fmt_num(adapt.get("working_hours"), 1),
        "stat_utilization_fmt":    _fmt_num(adapt.get("utilization_pct"), 1),
        "stat_downtime_hours_fmt": _fmt_num(adapt.get("downtime_hours"), 1),
        "stat_downtime_periods":   len(adapt.get("downtime_periods_list") or []),
        # Режимные показатели — отдельными строками таблицы (решение заказчика):
        # продувки, простои, RBD, вбросы, интервал между вбросами.
        "stat_reagent_count":      adapt.get("reagent_count"),
        "stat_reagent_interval_fmt": _fmt_num(adapt.get("reagent_interval_avg_h"), 1),
    })

    # ─── Observation (B2) метрики ───
    base.update({
        "obs_flow_median_fmt":     _fmt_num(obs.get("flow_median"),       2),
        "obs_flow_avg_fmt":        _fmt_num(obs.get("flow_avg"),          2),
        "obs_dp_median_fmt":       _fmt_num(obs.get("dp_median"),         2),
        "obs_p_tube_fmt":          _fmt_num(obs.get("p_tube_median"),     2),
        "obs_p_line_fmt":          _fmt_num(obs.get("p_line_median"),     2),
        "obs_utilization_fmt":     _fmt_num(obs.get("utilization_pct"),   1),
        "obs_duration_days":       obs.get("duration_days") or 0,
        "obs_purge_count":         obs.get("purge_count") or 0,
        "obs_reagent_count":       obs.get("reagent_count") or 0,
        "has_observation":         bool(obs.get("flow_median") or obs.get("p_tube_median")),
    })

    # ─── B1 (Базовый период заказчика) метрики ───
    # B1 может иметь другую структуру ключей (q_total_median vs flow_median)
    b1_flow = b1.get("flow_median") or b1.get("q_total_median")
    b1_flow_avg = b1.get("flow_avg") or b1.get("q_total_avg")
    b1_p_tube = b1.get("p_tube_median") or b1.get("p_wellhead_median")
    b1_p_line = b1.get("p_line_median") or b1.get("p_flowline_median")
    base.update({
        "b1_flow_median_fmt":      _fmt_num(b1_flow,                      2),
        "b1_flow_avg_fmt":         _fmt_num(b1_flow_avg,                  2),
        "b1_dp_median_fmt":        _fmt_num(b1.get("dp_median"),          2),
        "b1_p_tube_fmt":           _fmt_num(b1_p_tube,                    2),
        "b1_p_line_fmt":           _fmt_num(b1_p_line,                    2),
        "b1_duration_days":        b1.get("duration_days") or b1.get("days_count") or 0,
        "has_b1":                  bool(b1_flow or b1_p_tube),
    })

    # ─── Comparison (Δ) метрики ───
    base.update({
        "delta_flow_median_fmt":   _fmt_signed(cmp_.get("delta_flow_median"),   2),
        "delta_flow_median_pct":   _fmt_signed(cmp_.get("delta_flow_median_pct"), 1, suffix=r"\%"),
        "delta_flow_avg_fmt":      _fmt_signed(cmp_.get("delta_flow_avg"),      2),
        "delta_flow_avg_pct":      _fmt_signed(cmp_.get("delta_flow_avg_pct"),  1, suffix=r"\%"),
        "delta_dp_fmt":            _fmt_signed(cmp_.get("delta_dp"),            2),
        "delta_dp_pct":            _fmt_signed(cmp_.get("delta_dp_pct"),        1, suffix=r"\%"),
        "delta_p_tube_fmt":        _fmt_signed(cmp_.get("delta_p_tube"),        2),
        "delta_p_tube_pct":        _fmt_signed(cmp_.get("delta_p_tube_pct"),    1, suffix=r"\%"),
        "delta_p_line_fmt":        _fmt_signed(cmp_.get("delta_p_line"),        2),
        "delta_p_line_pct":        _fmt_signed(cmp_.get("delta_p_line_pct"),    1, suffix=r"\%"),
        "delta_utilization_fmt":   _fmt_signed(cmp_.get("delta_utilization_pct"), 1, suffix=r"\%"),
        "delta_purge_count":       cmp_.get("delta_purge_count") or 0,
        "delta_reagent_count":     cmp_.get("delta_reagent_count") or 0,
    })

    # ─── Trends (Q, ΔP, P труб, P лин) ───
    q_trend = adapt.get("q_trend") or {}
    dp_trend = adapt.get("dp_trend") or {}
    p_tube_trend = adapt.get("p_tube_trend") or {}
    p_line_trend = adapt.get("p_line_trend") or {}
    base.update({
        "q_trend_dir":         q_trend.get("direction") or "—",
        "q_trend_slope_fmt":   _fmt_signed(q_trend.get("slope_per_day"), 3),
        "q_trend_sig":         "да" if q_trend.get("mk_significant") else "нет",
        "dp_trend_dir":        dp_trend.get("direction") or "—",
        "dp_trend_slope_fmt":  _fmt_signed(dp_trend.get("slope_per_day"), 4),
        "p_tube_trend_dir":    p_tube_trend.get("direction") or "—",
        "p_tube_trend_slope_fmt": _fmt_signed(p_tube_trend.get("slope_per_day"), 3),
        "p_line_trend_dir":    p_line_trend.get("direction") or "—",
        "p_line_trend_slope_fmt": _fmt_signed(p_line_trend.get("slope_per_day"), 3),
        "has_trends":          bool(q_trend or dp_trend or p_tube_trend or p_line_trend),
    })

    # ─── Optimal (R★) окно ───
    base.update({
        "opt_date_from":       _tex_escape(str(opt.get("date_from") or "—")[:10]),
        "opt_date_to":         _tex_escape(str(opt.get("date_to") or "—")[:10]),
        "opt_flow_median_fmt": _fmt_num(opt.get("flow_median"), 2),
        "opt_flow_avg_fmt":    _fmt_num(opt.get("flow_avg"),    2),
        "opt_dp_median_fmt":   _fmt_num(opt.get("dp_median"),   2),
        "opt_p_tube_fmt":      _fmt_num(opt.get("p_tube_median"), 2),
        "opt_p_line_fmt":      _fmt_num(opt.get("p_line_median"), 2),
        "opt_utilization_fmt": _fmt_num(opt.get("utilization_pct"), 1),
        "opt_duration_days":   opt.get("duration_days") or 0,
        "opt_score_fmt":       _fmt_num(opt.get("score"),       1),
        "opt_duration_label":  _tex_escape(_dur_en(str(opt.get("duration_label") or ""), report_lang)),
        "has_optimal":         bool(opt.get("flow_median") or opt.get("score")),
    })

    # ─── Выводы: оценка эффективности (R★ vs B2 / B1) ───
    def _effectiveness():
        oq = opt.get("flow_median"); bq = obs.get("flow_median")
        odp = opt.get("dp_median");  bdp = obs.get("dp_median")
        ou = opt.get("utilization_pct"); bu = obs.get("utilization_pct")
        _PCT = r"\%"
        lines = []
        dq = None
        if oq is not None and bq is not None:
            dq = oq - bq
            dqp = (dq / bq * 100.0) if bq else None
            _dqp_fmt = _fmt_signed(dqp, 1, suffix=_PCT) if dqp is not None else ""
            pct = (rf" ({_dqp_fmt})") if dqp is not None else ""
            lines.append(rf"Дебит $Q$ (медиана): наблюдение (B2) {_fmt_num(bq,2)} $\rightarrow$ оптимум (R$^\star$) {_fmt_num(oq,2)} — отклонение {_fmt_signed(dq,2)}~тыс.м$^3$/сут{pct}.")
        if odp is not None and bdp is not None:
            lines.append(rf"Перепад $\Delta$P: B2 {_fmt_num(bdp,2)} $\rightarrow$ R$^\star$ {_fmt_num(odp,2)} — отклонение {_fmt_signed(odp-bdp,2)}~кгс/см$^2$.")
        if ou is not None and bu is not None:
            lines.append(rf"Рабочее время (КИВ): B2 {_fmt_num(bu,1)}\% $\rightarrow$ R$^\star$ {_fmt_num(ou,1)}\% — отклонение {_fmt_signed(ou-bu,1)}~п.п.")
        if oq is not None and b1_flow is not None:
            lines.append(rf"Сравнение со сводками УзКорГаз (B1): $Q$ {_fmt_num(b1_flow,2)} $\rightarrow$ {_fmt_num(oq,2)} — отклонение {_fmt_signed(oq-b1_flow,2)}~тыс.м$^3$/сут.")
        verdict = ""
        if dq is not None:
            if dq >= eff_dq_good:
                verdict = rf"При оптимальном режиме увеличение суточной добычи составит {_fmt_num(dq,2)}~тыс.м$^3$/сут — технологический эффект значительный, рекомендуется продолжить работы."
            elif dq >= eff_dq_min:
                verdict = rf"При оптимальном режиме увеличение суточной добычи составит {_fmt_num(dq,2)}~тыс.м$^3$/сут — технологический эффект есть, однако экономически нецелесообразно."
            elif dq > -eff_dq_min:
                verdict = rf"Технологический эффект незначительный: изменение суточной добычи {_fmt_signed(dq,2)}~тыс.м$^3$/сут."
            else:
                verdict = rf"Снижение показателей: суточная добыча изменилась на {_fmt_signed(dq,2)}~тыс.м$^3$/сут."
        return lines, verdict

    _eff_lines, _eff_verdict = _effectiveness()
    # Ручные «Рекомендации» — свободный текст пользователя из params.recommendation
    # (редактируется на странице Шага 5, persist через PUT /blocks/{id}).
    _eff_recommend = str(p.get("recommendation") or "").strip()
    base.update({
        "effectiveness_lines":           _eff_lines,
        "effectiveness_verdict":         _eff_verdict,
        "effectiveness_recommendations": _tex_escape(_eff_recommend) if _eff_recommend else "",
        "has_effectiveness":             bool(_eff_lines),
    })

    # ─── Narrative ───
    narr = str(adapt.get("narrative") or "")
    base.update({
        "narrative":      _tex_escape(narr[:2000]) if narr else "",
        "has_narrative":  bool(narr.strip()),
    })

    # ─── Events (таблица событий) ───
    # Формат даты: период (ТЗ п.5) → «ДД-ММ-ГГГГ ЧЧ:ММ»; адаптация → ISO как было.
    def _ev_ts_fmt(raw):
        s = str(raw or "—")[:16]
        if is_period and "T" in s:
            d, _, t = s.partition("T")
            parts = d.split("-")
            if len(parts) == 3:
                return f"{parts[2]}-{parts[1]}-{parts[0]} {t}"
            return d + " " + t
        return s
    events_raw = adapt.get("events_for_chart") or []
    # Приложение 1 (период) — ВСЕ события из БД, включая все фазы продувки
    # (start/press/stop). Старые снапшоты без events_all → прежний отфильтрованный
    # список (снапшот-frozen, без досчётов). Адаптация — как было.
    # Счётчики плиток ниже считаются по events_raw: продувка = 1 цикл, не 3 фазы.
    events_tbl = (adapt.get("events_all") or events_raw) if is_period else events_raw
    events_fmt = []
    # Период: без обрезки (ТЗ «показать ВСЕ события», парность с HTML).
    # Адаптация: прежний лимит 50 — не трогаем.
    for ev in (events_tbl if is_period else events_tbl[:50]):
        ev_type = ev.get("type") or "—"
        # Логика типов и описаний:
        # - reagent → Тип: "Вброс реагента", Описание: название реагента
        # - other → Тип: "Прочее", Описание: description из события
        # - purge → Тип: "Продувка", Описание: фаза цикла (легаси без фазы → «—»)
        if ev_type == "purge":
            type_label = _L("Продувка", report_lang)
            descr = _L(PURGE_PHASE_RU.get(ev.get("phase") or "", "—"), report_lang)
        elif ev_type == "reagent":
            type_label = _L("Вброс реагента", report_lang)
            descr = ev.get("reagent") or "—"
        elif ev_type == "other":
            type_label = _L("Прочее", report_lang)
            descr = _note_en(ev.get("description") or ev.get("label") or "—", report_lang)
        else:
            type_label = ev_type
            descr = ev.get("label") or "—"
        events_fmt.append({
            "ts":          _tex_escape(_ev_ts_fmt(ev.get("t") or ev.get("ts"))),
            "type":        _tex_escape(str(type_label)),
            "label":       _tex_escape(str(descr)),  # без обрезки — парность с HTML
            "qty":         _fmt_num(ev.get("qty") or ev.get("amount"), 1) if ev.get("qty") or ev.get("amount") else "—",
            "p_tube":      _fmt_num(ev.get("p_tube"), 1) if ev.get("p_tube") is not None else "—",
            "p_line":      _fmt_num(ev.get("p_line"), 1) if ev.get("p_line") is not None else "—",
        })
    # Счётчики плиток — по events_raw (отфильтрован): продувка = 1 цикл, не 3 фазы.
    reagent_events = [e for e in events_raw if e.get("type") == "reagent"]
    purge_events = [e for e in events_raw if e.get("type") == "purge"]
    base.update({
        "events":           events_fmt,
        # Число строк В ТАБЛИЦЕ (период — полный журнал; адаптация — как было).
        "events_count":     len(events_tbl),
        "reagent_count_ev": len(reagent_events),
        "reagent_qty_sum":  _fmt_num(adapt.get("reagent_qty"), 1) if adapt.get("reagent_qty") else "—",
        "purge_count_ev":   len(purge_events),
        "other_count_ev":   len(events_raw) - len(reagent_events) - len(purge_events),
        "has_events":       bool(events_tbl),
    })

    # ─── Segment analysis (сегментный анализ) ───
    interp = seg.get("interpretation") or {}
    cp_marks = seg.get("cp_marks") or []
    descriptions = interp.get("descriptions") or []

    # Рендер графика сегментов Q (PNG)
    segment_chart_path = None
    if render_charts and seg.get("chart_data"):
        try:
            from backend.services.observation_chart_renderer import render_segment_analysis_chart
            from backend.services.daily_report_service import _ensure_dirs, TEMP_DIR
            _ensure_dirs()

            block_id = b.get("block_id") or "x"
            well_id_seg = b.get("well_id") or 0
            png_path = (TEMP_DIR / f"adapt_seg_{block_id}_w{well_id_seg}.png").resolve()

            # Передаём snapshot в формате, который ожидает render_segment_analysis_chart
            seg_snapshot = {
                "chart_data": seg.get("chart_data") or {},
                "segments_extended": seg.get("segments_extended") or seg.get("segments") or [],
                "cp_marks": seg.get("cp_marks") or [],
            }
            render_segment_analysis_chart(seg_snapshot, str(png_path))
            if png_path.exists():
                segment_chart_path = str(png_path)
        except Exception:
            log.exception("adaptation segment chart failed for block %s", b.get("block_id"))

    base.update({
        "segment_summary":     _tex_escape(str(interp.get("summary") or "")[:1500]),
        "segment_descriptions": [_tex_escape(str(d)[:200]) for d in descriptions[:12]],
        "segment_cp_count":    len(seg.get("changepoints") or seg.get("cp_marks") or []),
        "segment_cp_marks":    [{"tag": _tex_escape(cp.get("tag") or ""), "date": _tex_escape(str(cp.get("date") or "")[:16])} for cp in cp_marks[:10]],
        "has_segments":        bool(seg.get("changepoints") or seg.get("cp_marks") or interp),
        "segment_chart_path":  segment_chart_path,
    })

    # ─── Extended metrics (из segment_analysis или adapt) ───
    ext_met = seg.get("extended_metrics") or adapt.get("extended_metrics") or {}
    base["extended_metrics"] = _format_extended_metrics(ext_met, report_lang)

    base["has_data"] = bool(adapt or obs or cmp_)
    return base


def _build_observation_chapter_latex(db: Session, well_id: int) -> str:
    """g-fix-1: Загрузить observation-блоки (in_report=true) и собрать LaTeX-фрагмент.

    Renderer (F) — snapshot-only. Блоки загружаются через C3
    `load_and_validate_snapshot` (single gateway, RFC §10a).
    При отсутствии блоков возвращает пустую строку — Jinja2 placeholder
    раскрывается в пустоту, PDF компилируется без главы.

    Args:
        db: SQLAlchemy session
        well_id: id скважины

    Returns:
        LaTeX-фрагмент (str). Пустая строка если нет блоков с in_report=true
        или произошла ошибка загрузки (graceful, не падает).
    """
    from sqlalchemy import text as _sql_text
    from backend.services.observation_chapter_renderer import (
        render_observation_chapter_latex,
    )
    from backend.services.observation_snapshot_service import (
        load_and_validate_snapshot,
    )

    try:
        rows = db.execute(_sql_text("""
            SELECT id, title, params, comment FROM customer_report_block
            WHERE well_id = :wid
              AND params->>'source' = 'observation'
              AND in_report = true
            ORDER BY sort_order, created_at
        """), {"wid": well_id}).fetchall()
    except Exception as e:
        log.warning("[observation_chapter] failed to load blocks for well %s: %s",
                    well_id, e)
        return ""

    if not rows:
        return ""

    blocks_for_render: list[dict] = []
    for row in rows:
        block_id = row[0]
        title = row[1] or ""
        params = row[2] if isinstance(row[2], dict) else {}
        comment = row[3] or ""
        try:
            sanitized = load_and_validate_snapshot(db, block_id)
        except ValueError as e:
            log.warning("[observation_chapter] block %s skipped: %s", block_id, e)
            continue
        except Exception as e:
            log.warning("[observation_chapter] block %s validation error: %s",
                        block_id, e)
            continue

        blocks_for_render.append({
            "block_id": block_id,
            "kind": sanitized.expected_kind,
            "title": title,
            "snapshot": sanitized.snapshot,
            "block_status": sanitized.block_status,
            "sort_order": 0,  # уже отсортировано через SQL
            # Phase O1 — parts/notes/comment для гейтинга в renderer (PDF).
            "params": params,
            "comment": comment,
        })

    if not blocks_for_render:
        # g-fix-5: явный warning при аномалии — блоки в БД были (rows непустой),
        # но НИ ОДИН не прошёл валидацию. Это потенциальный silent production failure.
        if rows:
            log.warning(
                "[observation_chapter] well %s: %d observation-блок(ов) с in_report=true, "
                "но НИ ОДИН не прошёл C3-валидацию — глава будет пустой в PDF",
                well_id, len(rows),
            )
        return ""

    try:
        latex = render_observation_chapter_latex(
            blocks_for_render,
            skip_figures=False,  # PDF mode — нужны PNG
        )
    except Exception as e:
        # g-fix-5: render-ошибка не должна быть silent — это блокирующая
        # проблема для PDF главы. Логируем на уровне error.
        log.error(
            "[observation_chapter] well %s: render_observation_chapter_latex "
            "FAILED для %d блок(ов) — глава НЕ попадёт в PDF: %s",
            well_id, len(blocks_for_render), e,
        )
        return ""

    if not latex.strip():
        log.warning(
            "[observation_chapter] well %s: renderer вернул пустой LaTeX "
            "для %d блок(ов)", well_id, len(blocks_for_render),
        )
    return latex


def generate_adaptation_report_pdf(doc, db: Session) -> str:
    """Сгенерировать PDF отчёта об адаптации.

    doc.meta должен содержать:
      - well_id (int)
      - work_start_date (str, ISO, опционально)
      - obs_date_from/obs_date_to (опциональные переопределения)
      - adapt_date_from/adapt_date_to (опциональные переопределения)

    Возвращает относительный путь к PDF для doc.pdf_filename.
    """
    from backend.services.daily_report_service import (
        _ensure_dirs, _get_latex_env, _compile_latex, _tex_escape,
    )

    _ensure_dirs()

    meta = doc.meta or {}
    well_id = meta.get("well_id") or doc.well_id
    if not well_id:
        raise ValueError("В метаданных документа не указан well_id")

    # Сбор данных через существующую функцию
    data = collect_report_data(db, int(well_id))
    if not data.get("ok"):
        raise ValueError(f"Не удалось собрать данные: {data.get('error')}")

    # Форматирование для LaTeX
    observation = _add_formatted_fields(dict(data["observation"]))
    adaptation = _add_formatted_fields(dict(data["adaptation"]))
    comparison = _format_comparison(data["comparison"])

    # Дата начала работ (из meta)
    work_start = meta.get("work_start_date")
    if work_start:
        try:
            work_start = _fmt_date(date.fromisoformat(work_start))
        except (ValueError, TypeError):
            work_start = None

    # Well — экранируем текстовые поля
    well_ctx = dict(data["well"])
    well_ctx["name"] = _tex_escape(well_ctx.get("name") or "")
    well_ctx["horizon"] = _tex_escape(str(well_ctx.get("horizon") or "---"))
    well_ctx["choke_mm"] = _fmt_num(well_ctx.get("choke_mm"), 1)

    # Предупреждения
    warnings_list = [_tex_escape(w) for w in (data.get("warnings") or [])]

    now_kungrad = datetime.utcnow() + KUNGRAD_OFFSET

    # Toggle разделов PDF — берём из meta, незаполненные → True.
    _SEC_KEYS = ("well_info", "customer_data", "observation",
                 "adaptation", "charts_compare", "comparison")
    _meta_sections = (meta.get("sections") or {})
    include_sections = {k: bool(_meta_sections.get(k, True)) for k in _SEC_KEYS}

    # g-fix-1: observation chapter (главa «Наблюдение») — LaTeX-фрагмент
    # из observation-блоков (kind=observation_baseline/period/segment).
    # Renderer (F) — snapshot-only; читаем блоки через C3 sanitization gateway.
    observation_chapter_latex = _build_observation_chapter_latex(db, int(well_id))

    context = {
        "doc_number": _tex_escape(doc.doc_number or f"ID{doc.id}"),
        "generated_at": now_kungrad.strftime("%d.%m.%Y %H:%M"),
        "well": well_ctx,
        "work_start_date": work_start,
        "equipment_acts": [],  # Этап 4: заполнить из equipment_installation
        "observation": observation,
        "adaptation": adaptation,
        "comparison": comparison,
        "conclusions": [_tex_escape(c) for c in (data.get("conclusions") or [])],
        "warnings": warnings_list,
        "include_sections": include_sections,
        "observation_chapter_latex": observation_chapter_latex,
        # Новые главы — не заполняем здесь (legacy path); template гейтит по наличию.
        "works_blocks": [],
        "periods_list": [],
        "is_full_report": False,
        # Legacy path не знает о профиле сборки — всегда "full" (шаблон не получит undefined).
        "report_profile": "full",
        # Legacy path не знает о языке отчёта — всегда "ru".
        "report_lang": "ru",
    }

    env = _get_latex_env()
    template = env.get_template("adaptation_report.tex")
    latex_source = template.render(**context)

    base_name = f"adaptation_report_{doc.id}"
    pdf_path = _compile_latex(latex_source, base_name)

    # Чистка временных PNG графиков
    from pathlib import Path
    for stage in (observation, adaptation):
        for key in ("pressure_chart_path", "dp_chart_path", "flow_chart_path"):
            p = stage.get(key)
            if p:
                try:
                    Path(p).unlink(missing_ok=True)
                except Exception:
                    pass
    # PNG карты §1
    _map_path = well_ctx.get("map_chart_path") if isinstance(well_ctx, dict) else None
    if _map_path:
        try:
            Path(_map_path).unlink(missing_ok=True)
        except Exception:
            pass

    log.info("Adaptation report PDF generated: %s", pdf_path)
    return f"generated/pdf/{base_name}.pdf"
