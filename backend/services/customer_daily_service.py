"""Сервис для работы с суточными сводками заказчика (УзКорГаз).

Источник данных:
    Excel-файл «Суточная сводка <МЕСЯЦ ГОД>г.xlsx», парсится модулем
    `backend/utils/parsing_day_report_UZKOR.py`.

Хранилище:
    Таблица `well_daily` (PRIMARY KEY (date, ggu, well)).

Функциональность:
    * `parse_xlsx`            — парсинг файла → DataFrame.
    * `find_duplicates`       — определить, какие из (date, ggu, well) уже есть в БД.
    * `upsert_records`        — INSERT … ON CONFLICT DO UPDATE / DO NOTHING.
    * `load_for_well`         — выборка ряда по скважине за период.
    * `get_wells`             — список доступных скважин.
    * `get_dataset_meta`      — общая статистика хранилища.
    * `monthly_stats`         — помесячная агрегация по скважине.
    * `monthly_description`   — текстовое описание помесячной динамики.
    * `describe_well_period`  — описательная статистика за период.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.utils.parsing_day_report_UZKOR import (
    COLUMN_ORDER,
    parse_workbook,
)

log = logging.getLogger(__name__)


# ─────────────────── Lazy fallback: создание таблицы ───────────────────
# Идеально — применить alembic-миграцию a8b9c0d1e2f3. Но если по каким-то
# причинам её не запустили (или висит другая миграция в цепочке), создадим
# таблицу при первом обращении из кода. Безопасно: IF NOT EXISTS.

_TABLE_INITIALIZED: bool = False

_DDL = [
    """
    CREATE TABLE IF NOT EXISTS well_daily (
        date           DATE         NOT NULL,
        ggu            VARCHAR(16)  NOT NULL,
        well           VARCHAR(32)  NOT NULL,
        choke_mm       DOUBLE PRECISION,
        p_wellhead     DOUBLE PRECISION,
        p_annular      DOUBLE PRECISION,
        annular_packer BOOLEAN      NOT NULL DEFAULT FALSE,
        p_flowline     DOUBLE PRECISION,
        q_gas_total    DOUBLE PRECISION,
        q_gas_working  DOUBLE PRECISION,
        shutdown_min   DOUBLE PRECISION,
        p_static       DOUBLE PRECISION,
        source_sheet   VARCHAR(128),
        source_file    VARCHAR(255),
        loaded_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (date, ggu, well)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_well_daily_well_date ON well_daily(well, date)",
    "CREATE INDEX IF NOT EXISTS ix_well_daily_ggu_date  ON well_daily(ggu, date)",
    "CREATE INDEX IF NOT EXISTS ix_well_daily_date      ON well_daily(date)",
]


def ensure_table(db: Session) -> None:
    """Гарантировать наличие well_daily в БД (idempotent, IF NOT EXISTS).

    Вызывается перед любой операцией с таблицей. Кешируется глобально:
    первый запрос делает SQL, последующие — no-op.
    """
    global _TABLE_INITIALIZED
    if _TABLE_INITIALIZED:
        return
    try:
        for ddl in _DDL:
            db.execute(text(ddl))
        db.commit()
        _TABLE_INITIALIZED = True
    except Exception:
        db.rollback()
        log.exception("ensure_table failed (well_daily)")
        raise


# ─── customer_report_block — блоки анализа для отчёта об адаптации ───
# 3 типа: 'baseline' | 'period_analysis' | 'comparison'.
# Хранит params (для воспроизводимого live-расчёта) и data_snapshot
# (для воспроизведения исторического отчёта).

_BLOCKS_INITIALIZED: bool = False
_BLOCKS_DDL = [
    """
    CREATE TABLE IF NOT EXISTS customer_report_block (
        id            SERIAL PRIMARY KEY,
        well_id       INTEGER NOT NULL REFERENCES wells(id),
        kind          VARCHAR(32) NOT NULL,
        title         VARCHAR(200) NOT NULL,
        params        JSONB NOT NULL DEFAULT '{}'::jsonb,
        data_snapshot JSONB,
        comment       TEXT,
        in_report     BOOLEAN NOT NULL DEFAULT TRUE,
        sort_order    INTEGER NOT NULL DEFAULT 0,
        created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_crb_well_inreport_sort
        ON customer_report_block(well_id, in_report, sort_order)
    """,
]


def ensure_blocks_table(db: Session) -> None:
    """Гарантировать наличие customer_report_block (IF NOT EXISTS)."""
    global _BLOCKS_INITIALIZED
    if _BLOCKS_INITIALIZED:
        return
    try:
        for ddl in _BLOCKS_DDL:
            db.execute(text(ddl))
        db.commit()
        _BLOCKS_INITIALIZED = True
    except Exception:
        db.rollback()
        log.exception("ensure_blocks_table failed")
        raise


VALID_BLOCK_KINDS = {
    # Главы заказчика (исторические)
    "baseline", "period_analysis", "comparison",
    # Главы адаптации (Шаг 5 wizard'a): анализ периода адаптации с метриками
    # против B1/B2, сохранённое окно R★ или сводка эффективности реагентов.
    "adaptation_period_analysis",
    "optimal_window",
    "reagent_irv_summary",
    # Оценка эффективности (3.3): отдельный блок с диаграммами B1/B2/R/R★
    # (Q, ΔP, нерабочее время), дельтами и вердиктом. snapshot:
    # { adaptation, optimal, observation, b1 }.
    "adaptation_effectiveness",
    # Сравнение участков из шага 5 (тот же инструмент cmp, но контекст
    # «Адаптация»; попадает в главу адаптации в PDF). Шаг 3 пишет в 'comparison'.
    "adaptation_comparison",
    # Анализ периода НАБЛЮДЕНИЯ из шага 3 wizard'а (Q/ΔP/КИВ + графики
    # на наших данных UniTool). Попадает в главу «Наблюдение» PDF.
    # Создаётся кнопкой «➕ Сохранить как блок наблюдения». Отдельно от
    # customer_baseline (source='observation') — baseline это «утверждённые
    # значения для сравнения», блок — «отчётный материал главы».
    "observation_analysis",
    # Роза критериев — диагностика отклонения текущего периода от собственной
    # истории скважины на текущем штуцере. Попадает в главу «Анализ исходных
    # данных» (заказчик). См. customer_rose_service.
    "criteria_rose",
    # Роза НЕСТАБИЛЬНОСТИ — новая методика поиска кандидатов на обводнение.
    # 7 безразмерных осей (расстояние от идеала «стабильно»), якорная дата +
    # окна назад, L* (длина стабильного периода), индекс I. Отдельно от
    # criteria_rose (старую не трогаем). См. stability_rose_service.
    # snapshot формата _v=1 (compute_stability_rose).
    "stability_rose",
    # Общий текст-вступление главы 2 (раздел 1 главы).
    # Автосоздаётся при первом заходе на скважину с дефолтным текстом
    # «Анализ исходных работ скважины №N на основании данных УзКорГаз».
    # params: { text: "..." }. Без графиков и snapshot.
    "chapter_intro",
    # Сегментный анализ Q (PLAN A — Core Segment Analysis).
    # Разбиение Q-кривой на интервалы по точкам перелома, реальные линейные
    # тренды per-segment, классификация cp (confirmed/only_total/only_working),
    # короткие теги причин (P шл ↑, ΔP ↓, …), таблица с типами режимов,
    # развёрнутые описания, сравнение Q общ ↔ Q раб.
    # snapshot формата segment_v1 (см. segment_analysis_service.compute_segment_block).
    # PDF-интеграция запланирована в PLAN B (сейчас тихо пропускается).
    "segment_analysis",
    # Сравнение сегментов — overlay нескольких сегментов на одном графике,
    # таблица различий (diff_table), интерпретация сравнения.
    # snapshot формата segment_comparison_v1.
    "segment_comparison",
    # Сопоставление данных мониторинга LoRa и суточных сводок УзКорГаз.
    # Графики Q и ΔP, посуточная таблица расхождений, заключение.
    "sensor_customer_comparison",
    # Спектр распределения давления (стабильность скважины): гистограммы P_уст
    # и ΔP, метрики разброса/стабильности, опц. наложение сохранённых спектров
    # для сравнения этапов. Переиспользуемый блок (params.chapter). snapshot
    # формата pressure_spectrum_v1 (см. pressure_spectrum_service).
    "pressure_spectrum",
    # Зависимость двух параметров: scatter + линия регрессии (МНК) + R².
    # Переиспользуемый блок (params.chapter). snapshot param_correlation_v1.
    "param_correlation",
    # Глава «Отчёт за период» (Шаг 8 wizard'а, chapter='period'): самостоятельный
    # раздел за произвольный период, зеркало «Адаптации». period_full_analysis —
    # полный анализ периода (снапшот { adaptation, observation, optimal,
    # comparison, irv, b1 }, как adaptation_period_analysis); period_comparison —
    # сравнение участков (уточняется владельцем). См. _format_period_block.
    "period_full_analysis",
    "period_comparison",
    # Анализ стабильности в период работ (before/during/after).
    # snapshot формата works_analysis_v1 (см. works_stability_service).
    "works_analysis",
}


def _enrich_adaptation_intro(
    db: Session,
    block: dict[str, Any],
) -> dict[str, Any]:
    """Обогащение adaptation_period_analysis блока динамическим intro.

    Если snapshot.adaptation.intro.intro_text отсутствует, генерирует его из:
    - дат периода (snapshot.adaptation.date_from/date_to или params)
    - номера скважины (из БД)
    - датчиков SMOD (из equipment_installation)

    Модифицирует block in-place и возвращает его.
    """
    if block.get("kind") != "adaptation_period_analysis":
        return block

    snap = block.get("data_snapshot") or {}
    adapt = snap.get("adaptation") or {}
    intro = adapt.get("intro") or {}
    p = block.get("params") or {}

    # Если intro_text уже есть — ничего не делаем
    if intro.get("intro_text"):
        return block

    try:
        well_id = block.get("well_id")
        date_from = adapt.get("date_from") or p.get("date_from") or ""
        date_to = adapt.get("date_to") or p.get("date_to") or ""

        if not date_from or not date_to or not well_id:
            return block

        # Форматируем даты
        from datetime import datetime as _dt
        try:
            df = _dt.fromisoformat(str(date_from)[:10])
            date_from_fmt = df.strftime("%d.%m.%Y")
        except Exception:
            date_from_fmt = str(date_from)[:10]
        try:
            dt = _dt.fromisoformat(str(date_to)[:10])
            date_to_fmt = dt.strftime("%d.%m.%Y")
        except Exception:
            date_to_fmt = str(date_to)[:10]

        # Номер скважины
        row = db.execute(
            text("SELECT number FROM wells WHERE id = :wid"),
            {"wid": well_id},
        ).fetchone()
        well_number = row[0] if row else well_id

        # Датчики SMOD установленные в период
        sensors_rows = db.execute(text("""
            SELECT e.serial_number, e.name
            FROM equipment_installation ei
            JOIN equipment e ON e.id = ei.equipment_id
            WHERE ei.well_id = :wid
              AND ei.installed_at <= :dt_to
              AND (ei.removed_at IS NULL OR ei.removed_at >= :dt_from)
              AND e.name ILIKE '%SMOD%'
            ORDER BY e.serial_number
        """), {"wid": well_id, "dt_from": date_from, "dt_to": date_to}).fetchall()

        if sensors_rows:
            serials = [r[0] for r in sensors_rows if r[0]]
            names = [r[1] for r in sensors_rows if r[1]]
            model = names[0] if names else "SMOD"
            serials_str = ", ".join(serials) if serials else "—"

            # Формулировка задана заказчиком (правка 2026-07-29): вместо
            # «с целью адаптации технологии… работы по выбору реагента» —
            # прямое описание того, что фактически делалось на скважине.
            intro_text = (
                f"В период с {date_from_fmt} по {date_to_fmt} в рамках оптимизации "
                f"работы скважины проводилось дозирование ТПАВ с выбранной "
                f"периодичностью. "
                f"Параметры работы скважины фиксировались в режиме реального времени "
                f"датчиками {model} (серийные номера: {serials_str}). "
                f"Частота опроса — 1 измерение в минуту."
            )
        else:
            intro_text = (
                f"В период с {date_from_fmt} по {date_to_fmt} в рамках оптимизации "
                f"работы скважины проводилось дозирование ТПАВ с выбранной "
                f"периодичностью."
            )

        # Модифицируем snapshot in-place
        if "data_snapshot" not in block or block["data_snapshot"] is None:
            block["data_snapshot"] = {}
        if "adaptation" not in block["data_snapshot"]:
            block["data_snapshot"]["adaptation"] = {}
        if "intro" not in block["data_snapshot"]["adaptation"]:
            block["data_snapshot"]["adaptation"]["intro"] = {}
        block["data_snapshot"]["adaptation"]["intro"]["intro_text"] = intro_text

    except Exception:
        log.exception("_enrich_adaptation_intro failed for block %s", block.get("id"))

    return block


def _enrich_adaptation_segment_analysis(
    db: Session,
    block: dict[str, Any],
) -> dict[str, Any]:
    """Обогащение adaptation_period_analysis блока сегментным анализом.

    Если snapshot.segment_analysis отсутствует или пуст, вычисляет его через
    compute_segment_preview из observation_segment_service (данные ДАТЧИКОВ,
    как на странице «Наблюдение»).

    Модифицирует block in-place и возвращает его.
    """
    if block.get("kind") != "adaptation_period_analysis":
        return block

    snap = block.get("data_snapshot") or {}
    seg = snap.get("segment_analysis") or {}

    # Если сегментный анализ уже есть (cp_marks или segments) — пропускаем
    if seg.get("cp_marks") or seg.get("segments"):
        return block

    try:
        from backend.services.observation_segment_service import compute_segment_preview

        well_id = block.get("well_id")
        adapt = snap.get("adaptation") or {}
        p = block.get("params") or {}
        date_from = adapt.get("date_from") or p.get("date_from") or ""
        date_to = adapt.get("date_to") or p.get("date_to") or ""

        if not date_from or not date_to or not well_id:
            return block

        # Вычисляем сегментный анализ из данных датчиков (как на «Наблюдение»)
        seg_data = compute_segment_preview(
            db=db,
            well_id=well_id,
            d_from=str(date_from)[:10],
            d_to=str(date_to)[:10],
            aggregation="daily",
            sensitivity="medium",
            include_raw_chart=True,
        )

        if not seg_data:
            return block

        # Формируем данные в формате spec §4.9
        # obs_segment_v1 возвращает: segments, changepoints, shutdown_clusters, diagnostics, raw
        segments = seg_data.get("segments") or []
        changepoints = seg_data.get("changepoints") or []
        raw = seg_data.get("raw") or {}
        chart_payload = raw.get("chart_payload") or {}

        # Генерируем cp_marks из changepoints
        cp_marks = []
        for i, cp in enumerate(changepoints):
            cp_marks.append({
                "idx": cp.get("idx"),
                "tag": f"CP{i+1}",
                "date": cp.get("date") or "",
                "source": cp.get("source") or "total",
            })

        # Генерируем описания сегментов
        descriptions = []
        for s in segments:
            direction = s.get("direction") or "stable"
            direction_ru = {"stable": "стабильный", "up": "рост", "down": "снижение"}.get(direction, direction)
            q_mean = s.get("mean_q")
            start = s.get("start_date") or ""
            end = s.get("end_date") or ""
            slope = s.get("slope_q_per_day")
            if q_mean is not None:
                slope_str = f", тренд {slope:+.3f}/сут" if slope else ""
                descriptions.append(f"**{start}–{end}**: {direction_ru}, Q = {q_mean:.2f} тыс.м³/сут{slope_str}")
            else:
                descriptions.append(f"**{start}–{end}**: {direction_ru}")

        # Сводка
        n_seg = len(segments)
        n_cp = len(changepoints)
        summary = f"Выделено {n_seg} сегментов и {n_cp} точек изменения режима."

        segment_analysis = {
            "period": seg_data.get("period") or {"from": str(date_from)[:10], "to": str(date_to)[:10]},
            "date_from": str(date_from)[:10],
            "date_to": str(date_to)[:10],
            "n_points": len(chart_payload.get("dates") or []),
            "changepoints": changepoints,
            "cp_marks": cp_marks,
            "segments": segments,
            "chart_data": chart_payload,
            "interpretation": {
                "summary": summary,
                "descriptions": descriptions,
            },
        }

        # Модифицируем snapshot in-place
        if "data_snapshot" not in block or block["data_snapshot"] is None:
            block["data_snapshot"] = {}
        block["data_snapshot"]["segment_analysis"] = segment_analysis

    except Exception:
        log.exception("_enrich_adaptation_segment_analysis failed for block %s", block.get("id"))

    return block


def _enrich_segment_analysis_change_dp(block: dict[str, Any]) -> dict[str, Any]:
    """Динамическое вычисление change_dp_pct для сегментов, если оно отсутствует.

    Старые блоки segment_analysis хранят change_dp_pct=None (баг в вычислении).
    Эта функция заполняет недостающие значения на лету при загрузке блока.

    change_dp_pct = (curr.mean_dp - prev.mean_dp) / |prev.mean_dp| * 100
    """
    import math

    if block.get("kind") != "segment_analysis":
        return block

    snap = block.get("data_snapshot") or {}
    segments = snap.get("segments_extended") or []
    if not segments:
        return block

    # Проверяем, нужно ли вычислять (хотя бы один сегмент >0 без change_dp_pct)
    needs_compute = False
    for i, seg in enumerate(segments):
        if i == 0:
            continue
        if seg.get("change_dp_pct") is None and seg.get("mean_dp") is not None:
            needs_compute = True
            break

    if not needs_compute:
        return block

    # Вычисляем change_dp_pct для каждого сегмента
    for i, seg in enumerate(segments):
        if i == 0:
            # Первый сегмент — нет предыдущего
            continue

        if seg.get("change_dp_pct") is not None:
            # Уже вычислено
            continue

        prev_seg = segments[i - 1]
        curr_dp = seg.get("mean_dp")
        prev_dp = prev_seg.get("mean_dp")

        if (curr_dp is not None and prev_dp is not None
                and math.isfinite(curr_dp) and math.isfinite(prev_dp)
                and prev_dp != 0):
            seg["change_dp_pct"] = round(
                (curr_dp - prev_dp) / abs(prev_dp) * 100, 1
            )

    return block


def _load_well_events_map(db: Session, well_id: int) -> tuple[str | None, dict]:
    """(well_number, db_events) для скважины. Зависит ТОЛЬКО от скважины,
    поэтому вызывающий цикл кэширует результат (см. _enrich_events_from_db
    с параметром _cache) — иначе N+1 по числу блоков."""
    try:
        well_row = db.execute(text(
            "SELECT number FROM wells WHERE id = :wid"
        ), {"wid": well_id}).fetchone()
        if not well_row:
            return None, {}
        well_number = str(well_row[0])
    except Exception:
        return None, {}

    try:
        rows = db.execute(text("""
            SELECT
                TO_CHAR(event_time, 'YYYY-MM-DD"T"HH24:MI') as t,
                event_type, reagent, qty, description, p_tube, p_line
            FROM events
            WHERE well = :wno
              AND event_type IN ('purge', 'reagent', 'equip', 'other')
        """), {"wno": well_number}).fetchall()
    except Exception:
        return well_number, {}

    db_events: dict = {}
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
    return well_number, db_events


def _enrich_events_from_db(
    db: Session,
    block: dict,
    _cache: dict | None = None,
) -> dict:
    """Обогащает события в snapshot данными из таблицы events.

    Для событий которые не содержат p_tube, p_line, reagent, qty, description —
    подтягиваем их из БД по времени события.

    _cache: {well_id: (well_number, db_events)} — общий на цикл по блокам одной
    скважины (well_number/db_events зависят только от скважины). Убирает N+1.
    """
    snap = block.get("data_snapshot") or {}
    adapt = snap.get("adaptation") or {}
    events = adapt.get("events_for_chart")
    if not events:
        return block

    well_id = block.get("well_id")
    if not well_id:
        return block

    # well_number + db_events зависят только от скважины — берём из кэша цикла
    if _cache is not None and well_id in _cache:
        well_number, db_events = _cache[well_id]
    else:
        well_number, db_events = _load_well_events_map(db, well_id)
        if _cache is not None:
            _cache[well_id] = (well_number, db_events)
    if not well_number:
        return block

    try:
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
    except Exception:
        log.exception("_enrich_events_from_db failed for block %s", block.get("id"))

    return block


def _refresh_unitool_if_masks_changed(db: Session, block: dict[str, Any]) -> dict[str, Any]:
    """Обновляет unitool.daily если маски изменились после создания блока.

    Если блок содержит unitool.daily и маски были добавлены/верифицированы
    после created_at блока, перезагружает данные UniTool используя тот же
    flow-rate API (compute_full_flow + build_chart_payload) и агрегацию
    как на фронте.

    НЕ модифицирует БД — только возвращаемый объект.
    """
    snap = block.get("data_snapshot")
    if not snap or not isinstance(snap, dict):
        return block

    unitool = snap.get("unitool")
    if not unitool or not unitool.get("daily"):
        return block

    # Период из params или snapshot
    params = block.get("params") or {}
    d_from = params.get("date_from") or snap.get("date_from")
    d_to = params.get("date_to") or snap.get("date_to")
    if not d_from or not d_to:
        return block

    well_id = block.get("well_id")
    if not well_id:
        return block

    block_created = block.get("created_at")
    if not isinstance(block_created, datetime):
        return block

    # Проверяем есть ли маски новее блока
    try:
        from datetime import time, timedelta
        kungrad_offset = timedelta(hours=5)

        # Парсим даты (Кунградское время)
        if isinstance(d_from, str):
            d_from_dt = datetime.fromisoformat(d_from)
        else:
            d_from_dt = datetime.combine(d_from, time(0, 0))
        if isinstance(d_to, str):
            d_to_dt = datetime.fromisoformat(d_to)
        else:
            d_to_dt = datetime.combine(d_to, time(23, 59, 59))

        # Конвертируем в UTC для запроса масок (как делает API)
        utc_start = d_from_dt - kungrad_offset
        utc_end = d_to_dt - kungrad_offset

        # Ищем маски для периода которые новее блока
        mask_check = db.execute(
            text("""
                SELECT COUNT(*) as cnt FROM pressure_mask
                WHERE well_id = :wid
                  AND dt_end >= :start AND dt_start <= :end
                  AND is_active = true AND is_verified = true
                  AND (created_at > :block_time OR verified_at > :block_time)
            """),
            {
                "wid": well_id,
                "start": utc_start,
                "end": utc_end,
                "block_time": block_created,
            },
        ).fetchone()

        if not mask_check or mask_check.cnt == 0:
            return block  # Масок новее блока нет

        log.info(
            "[list_blocks] Refreshing unitool for block %s (well %s, %s..%s): "
            "%d masks newer than block",
            block.get("id"), well_id, d_from, d_to, mask_check.cnt,
        )

        # Используем тот же pipeline что и /api/flow-rate/calculate
        from backend.services.flow_rate.full_pipeline import (
            compute_full_flow,
            build_chart_payload,
        )

        result = compute_full_flow(
            well_id,
            utc_start.isoformat(),
            utc_end.isoformat(),
            smooth=True,
        )
        df = result.get("df")
        if df is None or df.empty:
            return block

        # Получаем данные в том же формате что API (chart payload)
        chart = build_chart_payload(df)
        timestamps = chart.get("timestamps", [])
        p_tube_hourly = chart.get("p_tube", [])
        p_line_hourly = chart.get("p_line", [])
        flow_rate_hourly = chart.get("flow_rate", [])

        if not timestamps:
            return block

        # Агрегируем по суткам — точно как на фронте в _buildPeriodSnapshot:
        # dayBuckets[dk] = { pt: [], pl: [], dp: [], q: [] }
        day_buckets: dict = {}
        for i, ts_str in enumerate(timestamps):
            dk = ts_str[:10]  # YYYY-MM-DD
            if dk not in day_buckets:
                day_buckets[dk] = {"pt": [], "pl": [], "dp": [], "q": []}
            pt = p_tube_hourly[i] if i < len(p_tube_hourly) else None
            pl = p_line_hourly[i] if i < len(p_line_hourly) else None
            q = flow_rate_hourly[i] if i < len(flow_rate_hourly) else None
            if pt is not None:
                day_buckets[dk]["pt"].append(pt)
            if pl is not None:
                day_buckets[dk]["pl"].append(pl)
            # dp = p_tube - p_line (как на фронте)
            if pt is not None and pl is not None:
                day_buckets[dk]["dp"].append(pt - pl)
            if q is not None:
                day_buckets[dk]["q"].append(q)

        def _avg(arr):
            return sum(arr) / len(arr) if arr else None

        day_keys = sorted(day_buckets.keys())
        fresh_daily = {
            "dates": day_keys,
            "p_tube": [
                round(_avg(day_buckets[k]["pt"]), 4) if day_buckets[k]["pt"] else None
                for k in day_keys
            ],
            "p_line": [
                round(_avg(day_buckets[k]["pl"]), 4) if day_buckets[k]["pl"] else None
                for k in day_keys
            ],
            "dp": [
                round(_avg(day_buckets[k]["dp"]), 4) if day_buckets[k]["dp"] else None
                for k in day_keys
            ],
            "q": [
                round(_avg(day_buckets[k]["q"]), 4) if day_buckets[k]["q"] else None
                for k in day_keys
            ],
        }

        # Обновляем snapshot (копия, не трогаем БД)
        import copy
        new_snap = copy.deepcopy(snap)
        new_snap["unitool"]["daily"] = fresh_daily
        new_snap["_unitool_refreshed"] = True  # флаг для отладки

        block = dict(block)  # копия
        block["data_snapshot"] = new_snap

    except Exception as exc:
        log.warning(
            "[list_blocks] Failed to refresh unitool for block %s: %s",
            block.get("id"), exc,
        )

    return block


def list_blocks(
    db: Session,
    well_id: int,
    chapter: str | None = None,
    kinds: list[str] | None = None,
    cycle_id: int | None = None,
) -> list[dict[str, Any]]:
    """Все блоки скважины, отсортированы по sort_order, потом по created_at.

    Фильтры (можно комбинировать):
    - chapter: фильтрует по params->>'chapter' == chapter
    - kinds: фильтрует по kind IN (список)
    - cycle_id: фильтрует по params->>'cycle_id' == cycle_id — цикл
      обслуживания (заход на скважину). Блоки без cycle_id не показываются:
      они относятся к скважине, у которой циклов ещё нет.

    Для adaptation_period_analysis блоков автоматически генерирует:
    - intro_text с датчиками SMOD (если его нет в snapshot)
    - segment_analysis (если его нет в snapshot)
    """
    # Строим запрос с фильтрами
    conditions = ["well_id = :wid"]
    params_dict: dict = {"wid": well_id}

    if chapter:
        conditions.append("params->>'chapter' = :chapter")
        params_dict["chapter"] = chapter

    if kinds:
        # Для безопасности используем параметризованный запрос с ANY
        conditions.append("kind = ANY(:kinds)")
        params_dict["kinds"] = kinds

    if cycle_id is not None:
        conditions.append("(params->>'cycle_id')::int = :cycle_id")
        params_dict["cycle_id"] = cycle_id

    where_clause = " AND ".join(conditions)
    query = f"""
        SELECT id, well_id, kind, title, params, data_snapshot, comment,
               in_report, sort_order, created_at, updated_at
        FROM customer_report_block
        WHERE {where_clause}
        ORDER BY sort_order, created_at
    """
    rows = db.execute(text(query), params_dict).mappings().fetchall()

    result = []
    _ev_cache: dict = {}  # {well_id: (well_number, db_events)} — убирает N+1 по блокам
    for r in rows:
        block = dict(r)
        # Обогащаем adaptation блоки динамическим intro и segment_analysis
        block = _enrich_adaptation_intro(db, block)
        block = _enrich_adaptation_segment_analysis(db, block)
        # segment_analysis: вычисляем change_dp_pct если его нет (баг в старых блоках)
        block = _enrich_segment_analysis_change_dp(block)
        # Обогащаем события данными из таблицы events (p_tube, p_line, reagent, qty, description)
        block = _enrich_events_from_db(db, block, _ev_cache)
        # sensor_customer_comparison: дополняем снапшот производными полями анализа
        # (analysis/trend_character/methodology/deviation_summary/conclusion), если
        # их нет — старые блоки тоже показывают весь анализ в отчёте (HTML и PDF).
        if block.get("kind") == "sensor_customer_comparison" and block.get("data_snapshot"):
            try:
                from backend.services.comparison_service import enrich_scc_snapshot
                enrich_scc_snapshot(block["data_snapshot"])
            except Exception:
                pass
        # period_analysis/baseline: обновляем unitool.daily если маски изменились
        # после создания блока (данные должны отражать актуальные маски)
        if block.get("kind") in ("period_analysis", "baseline"):
            block = _refresh_unitool_if_masks_changed(db, block)
        result.append(block)
    return result


def resolve_cycle_id(
    db: Session, well_id: int, date_from: Any = None,
) -> int | None:
    """
    Цикл обслуживания, которому принадлежит блок.

    Цикл открывается Наблюдением и владеет всем до следующего цикла — включая
    данные заказчика ЗА период до наблюдения. Поэтому самый ранний цикл
    скважины забирает и то, что было раньше него.

    date_from не задана (спектр и подобные блоки без периода) → последний цикл.
    Циклов у скважины нет → None: блок останется непривязанным, привяжется
    при создании цикла (POST /api/service-cycles/{id}/attach).
    """
    d = str(date_from)[:10] if date_from else None

    if d:
        row = db.execute(text("""
            SELECT id FROM well_service_cycle
            WHERE well_id = :wid AND date_from <= CAST(:d AS date)
            ORDER BY date_from DESC
            LIMIT 1
        """), {"wid": well_id, "d": d}).fetchone()
        if row:
            return int(row[0])
        # Раньше самого первого цикла — принадлежит ему же.
        row = db.execute(text("""
            SELECT id FROM well_service_cycle
            WHERE well_id = :wid
            ORDER BY date_from ASC
            LIMIT 1
        """), {"wid": well_id}).fetchone()
        return int(row[0]) if row else None

    row = db.execute(text("""
        SELECT id FROM well_service_cycle
        WHERE well_id = :wid
        ORDER BY date_from DESC
        LIMIT 1
    """), {"wid": well_id}).fetchone()
    return int(row[0]) if row else None


def create_block(
    db: Session, *,
    well_id: int, kind: str, title: str,
    params: dict[str, Any] | None = None,
    comment: str | None = None,
    in_report: bool = True,
    sort_order: int | None = None,
    data_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if kind not in VALID_BLOCK_KINDS:
        raise ValueError(f"Invalid block kind: {kind}")
    params = dict(params or {})

    # Защита от misuse: для observation_analysis принудительно устанавливаем
    # source и chapter независимо от переданных значений.
    if kind == "observation_analysis":
        params["source"] = "observation"
        params["chapter"] = "observation"
    elif kind == "works_analysis":
        params["chapter"] = "works"

    # Цикл обслуживания. Проставляем здесь — единственная точка создания блоков
    # для всех страниц и шагов мастера; иначе пришлось бы дублировать в 4+ местах.
    if params.get("cycle_id") is None:
        cid = resolve_cycle_id(db, well_id, params.get("date_from"))
        if cid is not None:
            params["cycle_id"] = cid

    if sort_order is None:
        row = db.execute(text("""
            SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order
            FROM customer_report_block WHERE well_id = :wid
        """), {"wid": well_id}).fetchone()
        sort_order = int(row[0])

    # Для baseline-блока сразу зафиксируем метрики в customer_baseline
    # (Q, ΔP, простой, давления) — единый источник истины для отчёта.
    # Связь через params['customer_baseline_id'].
    if kind == "baseline":
        try:
            from datetime import date as _date
            from backend.services import customer_baseline_service as bsvc
            df = params.get("date_from"); dt = params.get("date_to")
            if df and dt:
                bl = bsvc.save_baseline(
                    db, well_id=well_id,
                    name=title,
                    period_from=_date.fromisoformat(str(df)),
                    period_to=_date.fromisoformat(str(dt)),
                    source="customer",
                    notes=comment, is_pinned=in_report,
                )
                params["customer_baseline_id"] = bl["id"]
        except Exception as exc:
            log.warning("baseline metrics fixation failed: %s", exc)

    import json as _json
    new_id = db.execute(text("""
        INSERT INTO customer_report_block
            (well_id, kind, title, params, data_snapshot, comment, in_report, sort_order)
        VALUES
            (:wid, :kind, :title,
             CAST(:params AS JSONB),
             CAST(:data_snapshot AS JSONB),
             :comment, :in_report, :sort_order)
        RETURNING id
    """), {
        "wid": well_id, "kind": kind, "title": title,
        "params": _json.dumps(params, default=str),
        "data_snapshot": _json.dumps(data_snapshot, default=str) if data_snapshot is not None else None,
        "comment": comment, "in_report": in_report,
        "sort_order": sort_order,
    }).fetchone()[0]
    db.commit()
    return get_block(db, int(new_id))


def get_block(db: Session, block_id: int) -> dict[str, Any] | None:
    row = db.execute(text("""
        SELECT id, well_id, kind, title, params, data_snapshot, comment,
               in_report, sort_order, created_at, updated_at
        FROM customer_report_block WHERE id = :bid
    """), {"bid": block_id}).mappings().fetchone()
    return dict(row) if row else None


def update_block(
    db: Session, block_id: int, *,
    title: str | None = None,
    params: dict[str, Any] | None = None,
    comment: str | None = None,
    in_report: bool | None = None,
    sort_order: int | None = None,
    data_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    sets: list[str] = []
    p: dict[str, Any] = {"bid": block_id}
    import json as _json
    if title is not None:
        sets.append("title = :title"); p["title"] = title
    if params is not None:
        sets.append("params = CAST(:params AS JSONB)")
        p["params"] = _json.dumps(params, default=str)
    if comment is not None:
        sets.append("comment = :comment"); p["comment"] = comment
    if in_report is not None:
        sets.append("in_report = :in_report"); p["in_report"] = in_report
    if sort_order is not None:
        sets.append("sort_order = :sort_order"); p["sort_order"] = sort_order
    if data_snapshot is not None:
        sets.append("data_snapshot = CAST(:data_snapshot AS JSONB)")
        p["data_snapshot"] = _json.dumps(data_snapshot, default=str)
    if not sets:
        return get_block(db, block_id)
    sets.append("updated_at = CURRENT_TIMESTAMP")
    db.execute(
        text(f"UPDATE customer_report_block SET {', '.join(sets)} WHERE id = :bid"),
        p,
    )
    db.commit()
    return get_block(db, block_id)


def delete_block(db: Session, block_id: int) -> bool:
    block = get_block(db, block_id)
    if not block:
        return False
    # Для baseline-блока — удалить связанный customer_baseline
    if block.get("kind") == "baseline":
        bid = (block.get("params") or {}).get("customer_baseline_id")
        if bid:
            try:
                from backend.services import customer_baseline_service as bsvc
                bsvc.delete_baseline(db, int(bid))
            except Exception as exc:
                log.warning("delete linked customer_baseline failed: %s", exc)
    res = db.execute(
        text("DELETE FROM customer_report_block WHERE id = :bid"),
        {"bid": block_id},
    )
    db.commit()
    return res.rowcount > 0


def count_blocks_in_report(db: Session, well_id: int) -> int:
    """Сколько блоков с in_report=True у этой скважины — для индикатора."""
    row = db.execute(text("""
        SELECT COUNT(*) FROM customer_report_block
        WHERE well_id = :wid AND in_report = TRUE
    """), {"wid": well_id}).fetchone()
    return int(row[0] if row else 0)


def reorder_blocks(db: Session, block_ids: list[int]) -> dict[str, Any]:
    """Массовое обновление sort_order для блоков.

    Принимает список block_id в нужном порядке и присваивает им
    sort_order = 0, 1, 2, ... в соответствии с позицией в списке.

    Возвращает: {"ok": True, "updated": count}
    """
    if not block_ids:
        return {"ok": True, "updated": 0}

    # Одним UPDATE с CASE WHEN для эффективности
    cases = []
    params_dict: dict[str, Any] = {}
    for i, bid in enumerate(block_ids):
        cases.append(f"WHEN id = :bid_{i} THEN :order_{i}")
        params_dict[f"bid_{i}"] = bid
        params_dict[f"order_{i}"] = i

    case_sql = " ".join(cases)
    id_list = ", ".join(f":bid_{i}" for i in range(len(block_ids)))

    sql = f"""
        UPDATE customer_report_block
        SET sort_order = CASE {case_sql} ELSE sort_order END,
            updated_at = CURRENT_TIMESTAMP
        WHERE id IN ({id_list})
    """
    result = db.execute(text(sql), params_dict)
    db.commit()
    return {"ok": True, "updated": result.rowcount}


def enrich_blocks_with_masks(blocks: list[dict], well_id: int, db: Session) -> None:
    """Добавляет маски коррекции давления в data_snapshot.adaptation.masks.

    Для блоков period_full_analysis и adaptation_period_analysis, у которых
    есть chart_data, но нет масок, загружает маски из БД за период графика.
    Это гарантирует отображение масок в HTML-превью и PDF.
    """
    from datetime import timedelta

    # Kungrad timezone offset (+5h)
    TZ_OFFSET_HOURS = 5

    for b in blocks:
        kind = b.get("kind", "")
        if kind not in ("period_full_analysis", "adaptation_period_analysis"):
            continue

        snap = b.get("data_snapshot") or {}
        adapt = snap.get("adaptation") or {}
        chart_data = adapt.get("chart_data") or []
        masks = adapt.get("masks") or []

        # Если уже есть маски или нет данных для графика — пропускаем
        if masks or not chart_data:
            continue

        # Извлекаем диапазон дат из chart_data
        try:
            first_t = chart_data[0].get("t", "")
            last_t = chart_data[-1].get("t", "")
            if not first_t or not last_t:
                continue
            # Парсим даты (формат: 2026-04-18T00:00)
            dt_from = datetime.fromisoformat(first_t.replace("Z", ""))
            dt_to = datetime.fromisoformat(last_t.replace("Z", ""))
        except (ValueError, IndexError):
            continue

        # Загружаем маски из БД
        try:
            rows = db.execute(text("""
                SELECT id, problem_type, correction_method, dt_start, dt_end, reason
                FROM pressure_mask
                WHERE well_id = :wid
                  AND is_active = true
                  AND is_verified = true
                  AND dt_start <= :dt_to
                  AND dt_end >= :dt_from
                ORDER BY dt_start
            """), {"wid": well_id, "dt_from": dt_from, "dt_to": dt_to}).fetchall()

            # Формат для JS: dt_start/dt_end с timezone Kungrad (+5h)
            loaded_masks = []
            for r in rows:
                loaded_masks.append({
                    "dt_start": (r.dt_start + timedelta(hours=TZ_OFFSET_HOURS)).isoformat() if r.dt_start else None,
                    "dt_end": (r.dt_end + timedelta(hours=TZ_OFFSET_HOURS)).isoformat() if r.dt_end else None,
                    "problem_type": r.problem_type,
                    "correction_method": r.correction_method,
                    "comment": r.reason or "",
                })

            if loaded_masks:
                if "adaptation" not in snap:
                    snap["adaptation"] = {}
                snap["adaptation"]["masks"] = loaded_masks
                b["data_snapshot"] = snap
        except Exception as exc:
            log.warning("Failed to enrich block %s with masks: %s", b.get("id"), exc)


def get_blocks_for_report(
    db: Session, well_id: int, cycle_id: int | None = None,
) -> list[dict[str, Any]]:
    """Только активные блоки (in_report=True), отсортированы для PDF.

    Используется в adaptation_report → LaTeX-генерации (Этап 5).
    Возвращает: id, kind, title, params, data_snapshot, comment,
    sort_order, created_at.

    `data_snapshot` отдаётся, потому что сборщик отчёта рендерит блоки
    из снапшота (UI его уже наполнил), а не из live-расчёта по params.

    cycle_id — цикл обслуживания (заход на скважину). Задан → в отчёт идут
    только блоки этого цикла. None → все блоки скважины (как было раньше).
    """
    # Сортировка ТОЛЬКО по sort_order (определяется оператором drag-reorder'ом).
    # Глава = чистый конструктор — оператор сам решает порядок блоков.
    # Жёсткая сортировка по kind убрана (ТЗ §11 этап 2 финальной структуры главы).
    cycle_cond = ""
    q: dict = {"wid": well_id}
    if cycle_id is not None:
        cycle_cond = "AND (params->>'cycle_id')::int = :cycle_id"
        q["cycle_id"] = cycle_id

    rows = db.execute(text(f"""
        SELECT id, well_id, kind, title, params, data_snapshot, comment,
               sort_order, created_at
        FROM customer_report_block
        WHERE well_id = :wid AND in_report = TRUE
        {cycle_cond}
        ORDER BY sort_order, created_at
    """), q).mappings().fetchall()

    result = []
    _ev_cache: dict = {}  # {well_id: (well_number, db_events)} — убирает N+1 по блокам
    for r in rows:
        block = dict(r)
        # Обогащаем adaptation блоки (intro, segment_analysis) — как в list_blocks
        block = _enrich_adaptation_intro(db, block)
        block = _enrich_adaptation_segment_analysis(db, block)
        # segment_analysis: вычисляем change_dp_pct если его нет (баг в старых блоках)
        block = _enrich_segment_analysis_change_dp(block)
        block = _enrich_events_from_db(db, block, _ev_cache)
        result.append(block)

    # Обогащаем блоки масками коррекции давления (для PDF-графиков)
    enrich_blocks_with_masks(result, well_id, db)

    return result


# Английские подписи параметров (ЗЕРКАЛО PARAM_LABELS; ключи те же).
PARAM_LABELS_EN: dict[str, str] = {
    "p_wellhead":    "Wellhead, kgf/cm²",
    "p_annular":     "Annulus, kgf/cm²",
    "p_flowline":    "Flowline, kgf/cm²",
    "p_static":      "Static, kgf/cm²",
    "q_gas_total":   "Total flow rate, 10³ m³/day",
    "q_gas_working": "Operating flow rate, 10³ m³/day",
    "shutdown_min":  "Downtime, min/day",
    "choke_mm":      "Choke, mm",
}


def _month_label(label: str, lang: str = "ru") -> str:
    """«Январь 2026» → «January 2026». lang='ru' → строка без изменений."""
    if lang != "en" or not label:
        return label
    from backend.i18n.report_strings import MONTHS_EN
    out = label
    for ru, en in MONTHS_EN.items():
        if ru in out:
            return out.replace(ru, en)
    return out


def _param_labels(lang: str = "ru") -> dict[str, str]:
    """Подписи параметров на языке отчёта. lang='ru' → исходный словарь."""
    return PARAM_LABELS_EN if lang == "en" else PARAM_LABELS


PARAM_LABELS: dict[str, str] = {
    "p_wellhead":    "Устье, кгс/см²",
    "p_annular":     "Затрубное, кгс/см²",
    "p_flowline":    "Шлейф, кгс/см²",
    "p_static":      "Статическое, кгс/см²",
    "q_gas_total":   "Дебит общий, тыс.м³/сут",
    "q_gas_working": "Дебит рабочий, тыс.м³/сут",
    "shutdown_min":  "Простой, мин/сут",
    "choke_mm":      "Штуцер, мм",
}

NUMERIC_FIELDS = (
    "choke_mm", "p_wellhead", "p_annular", "p_flowline",
    "q_gas_total", "q_gas_working", "shutdown_min", "p_static",
)

RUS_MONTHS = {
    1: "Январь",  2: "Февраль", 3: "Март",    4: "Апрель",
    5: "Май",     6: "Июнь",    7: "Июль",    8: "Август",
    9: "Сентябрь",10: "Октябрь",11: "Ноябрь", 12: "Декабрь",
}


# ──────────────────────────── Парсинг и UPSERT ─────────────────────────


@dataclass
class IngestResult:
    rows: int
    wells: int
    ggus: int
    date_min: str | None
    date_max: str | None
    inserted: int
    updated: int
    skipped: int
    duplicates: list[dict[str, Any]]
    warnings: list[str]


def parse_xlsx(xlsx_path: Path) -> pd.DataFrame:
    """Распарсить .xlsx в DataFrame со схемой, совместимой с `well_daily`."""
    df = parse_workbook(Path(xlsx_path))
    if df.empty:
        return df
    # Унификация типов перед записью в Postgres
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["annular_packer"] = df["annular_packer"].fillna(False).astype(bool)
    for col in NUMERIC_FIELDS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["ggu"] = df["ggu"].astype(str).str.strip()
    df["well"] = df["well"].astype(str).str.strip()
    return df


def find_duplicates(db: Session, df: pd.DataFrame) -> list[dict[str, Any]]:
    """Вернуть список (date, ggu, well), которые уже есть в well_daily.

    Используется для UI-подтверждения перед перезаписью.
    """
    if df.empty:
        return []
    keys = list({(d, str(g), str(w)) for d, g, w in
                 zip(df["date"], df["ggu"], df["well"])})
    if not keys:
        return []

    # Группируем по date чтобы делать один запрос; ANY с массивами составных ключей
    dates = sorted({k[0] for k in keys})
    rows = db.execute(
        text("""
            SELECT date, ggu, well
            FROM well_daily
            WHERE date = ANY(:dates)
        """),
        {"dates": dates},
    ).fetchall()
    existing = {(r[0], r[1], r[2]) for r in rows}
    incoming = {(d, g, w) for d, g, w in keys}
    inter = existing & incoming
    return [{"date": d.isoformat(), "ggu": g, "well": w} for d, g, w in sorted(inter)]


def upsert_records(
    db: Session,
    df: pd.DataFrame,
    *,
    overwrite: bool,
    source_file: str | None = None,
) -> tuple[int, int, int]:
    """Batch UPSERT/INSERT-IGNORE строк well_daily.

    Возвращает (inserted, updated, skipped).

    overwrite=True  → ON CONFLICT DO UPDATE   (перезапись существующих).
    overwrite=False → ON CONFLICT DO NOTHING  (новые добавляются, дубликаты пропускаются).

    Использует один `executemany()` вместо цикла per-row INSERT ... RETURNING
    (иначе на файле ~4000 строк получаются десятки секунд round-trip).
    """
    if df.empty:
        return 0, 0, 0

    cols = [
        "date", "ggu", "well", "choke_mm", "p_wellhead", "p_annular",
        "annular_packer", "p_flowline", "q_gas_total", "q_gas_working",
        "shutdown_min", "p_static", "source_sheet",
    ]
    df = df[[c for c in cols if c in df.columns]].copy()
    df["source_file"] = source_file

    # Сколько из входных уже есть в БД — один запрос до INSERT.
    # Нужно чтобы корректно поделить batch-результат на inserted/updated/skipped
    # без построчного RETURNING.
    existing = set()
    keys = list({(d, str(g), str(w))
                 for d, g, w in zip(df["date"], df["ggu"], df["well"])})
    if keys:
        dates = sorted({k[0] for k in keys})
        rows = db.execute(text("""
            SELECT date, ggu, well FROM well_daily
            WHERE date = ANY(:dates)
        """), {"dates": dates}).fetchall()
        for r in rows:
            existing.add((r[0], r[1], r[2]))

    total = len(df)
    dup_count = sum(
        1 for d, g, w in zip(df["date"], df["ggu"], df["well"])
        if (d, str(g), str(w)) in existing
    )

    update_cols = [c for c in cols if c not in ("date", "ggu", "well")] + ["source_file", "loaded_at"]

    if overwrite:
        sets = ", ".join(
            f"{c} = EXCLUDED.{c}" if c != "loaded_at" else "loaded_at = CURRENT_TIMESTAMP"
            for c in update_cols
        )
        on_conflict = f"DO UPDATE SET {sets}"
    else:
        on_conflict = "DO NOTHING"

    insert_cols = cols + ["source_file"]
    placeholders = ", ".join(f":{c}" for c in insert_cols)
    sql = text(f"""
        INSERT INTO well_daily ({", ".join(insert_cols)})
        VALUES ({placeholders})
        ON CONFLICT (date, ggu, well) {on_conflict}
    """)

    # NaN/Inf → None для совместимости с psycopg
    records = df.to_dict(orient="records")
    for rec in records:
        for k, v in rec.items():
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                rec[k] = None

    try:
        db.execute(sql, records)
        db.commit()
    except Exception:
        db.rollback()
        log.exception("Ошибка batch UPSERT well_daily (rows=%d)", total)
        raise

    if overwrite:
        inserted = total - dup_count
        updated = dup_count
        skipped = 0
    else:
        inserted = total - dup_count
        updated = 0
        skipped = dup_count
    return inserted, updated, skipped


def ingest_xlsx(
    db: Session,
    xlsx_path: Path,
    *,
    overwrite_duplicates: bool,
    source_file: str | None = None,
) -> IngestResult:
    """Полный цикл: парсинг → определение дубликатов → upsert."""
    df = parse_xlsx(xlsx_path)
    if df.empty:
        return IngestResult(
            rows=0, wells=0, ggus=0,
            date_min=None, date_max=None,
            inserted=0, updated=0, skipped=0,
            duplicates=[], warnings=["Парсер не извлёк ни одной строки."],
        )

    dups = find_duplicates(db, df)
    inserted, updated, skipped = upsert_records(
        db, df, overwrite=overwrite_duplicates, source_file=source_file,
    )

    return IngestResult(
        rows=len(df),
        wells=int(df["well"].nunique()),
        ggus=int(df["ggu"].nunique()),
        date_min=str(df["date"].min()),
        date_max=str(df["date"].max()),
        inserted=inserted,
        updated=updated,
        skipped=skipped,
        duplicates=dups,
        warnings=[],
    )


# ─── Helper: 3 описательных блока из snapshot для LaTeX ────────────────
# Зеркалит JS-функцию `_buildOverlapDescription` со страницы. Возвращает
# структуру [{title, color, lines: [{label, value}]}, ...] для рендера в
# отчёте. Использует поля snapshot которые УЖЕ есть (создаются фронтом
# в _buildPeriodSnapshot).

def _fmt_n(v: Any, d: int = 2) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return "—"
        return f"{f:.{d}f}"
    except (TypeError, ValueError):
        return "—"


def _trend_arrow(slope: float | None) -> str:
    if slope is None:
        return "→"
    if slope > 0.05:
        return "↑"
    if slope < -0.05:
        return "↓"
    return "→"


def build_overlap_blocks(snapshot: dict[str, Any], lang: str = "ru") -> list[dict[str, Any]]:
    _w_avg = "mean" if lang == "en" else "среднее"
    _w_med = "median" if lang == "en" else "медиана"
    _w_tot = "total" if lang == "en" else "всего"
    _w_wh = "wellhead" if lang == "en" else "устье"
    _w_fl = "flowline" if lang == "en" else "шлейф"
    _w_days_dt = "days with downtime" if lang == "en" else "дней с простоем"
    _u_q = "10\u00b3 m\u00b3/day" if lang == "en" else "\u0442\u044b\u0441.\u043c\u00b3/\u0441\u0443\u0442"
    _u_dp = "kgf/cm\u00b2" if lang == "en" else "\u043a\u0433\u0441/\u0441\u043c\u00b2"
    _u_days = "days" if lang == "en" else "\u0441\u0443\u0442"
    _u_min = "min" if lang == "en" else "\u043c\u0438\u043d"
    _u_h = "h" if lang == "en" else "\u0447"
    """3 текстовых блока «Анализ UzKorGaz / UniTool / Совместный период».

    Возвращает [{title, color, lines: [{label, value}]}, ...].
    Если данных нет (snapshot пуст или нет полей) — возвращает [].
    Источник: поля snapshot — те же что использует JS `_buildOverlapDescription`.
    """
    if not snapshot:
        return []
    blocks: list[dict[str, Any]] = []

    # ─── Блок 1: Анализ UzKorGaz ───
    cust_lines: list[dict[str, str]] = []
    if snapshot.get("date_min") or snapshot.get("date_max"):
        cust_lines.append({
            "label": ("Period" if lang == "en" else "Период"),
            "value": f"{snapshot.get('date_min') or '—'} — "
                     f"{snapshot.get('date_max') or '—'} "
                     f"({snapshot.get('days') or 0} {_u_days})",
        })
    if snapshot.get("q_total_avg") is not None or snapshot.get("q_total_median") is not None:
        cust_lines.append({
            "label": ("Total Q" if lang == "en" else "Q общий"),
            "value": (f"{_w_avg} {_fmt_n(snapshot.get('q_total_avg'))}, "
                      f"{_w_med} {_fmt_n(snapshot.get('q_total_median'))} {_u_q}"),
        })
    if snapshot.get("q_working_avg") is not None or snapshot.get("q_working_median") is not None:
        cust_lines.append({
            "label": ("Operating Q" if lang == "en" else "Q рабочий"),
            "value": (f"{_w_avg} {_fmt_n(snapshot.get('q_working_avg'))}, "
                      f"{_w_med} {_fmt_n(snapshot.get('q_working_median'))} {_u_q}"),
        })
    if snapshot.get("dp_avg") is not None or snapshot.get("dp_median") is not None:
        cust_lines.append({
            "label": "ΔP",
            "value": (f"{_w_avg} {_fmt_n(snapshot.get('dp_avg'))}, "
                      f"{_w_med} {_fmt_n(snapshot.get('dp_median'))} {_u_dp}"),
        })
    if snapshot.get("p_wellhead_median") is not None or snapshot.get("p_flowline_median") is not None:
        cust_lines.append({
            "label": ("Pressures (median)" if lang == "en" else "Давления (медиана)"),
            "value": (f"{_w_wh} {_fmt_n(snapshot.get('p_wellhead_median'))}, "
                      f"{_w_fl} {_fmt_n(snapshot.get('p_flowline_median'))} {_u_dp}"),
        })
    sd_min = snapshot.get("shutdown_min_total")
    if sd_min is not None:
        sd_h = (float(sd_min) / 60) if isinstance(sd_min, (int, float)) else 0
        cust_lines.append({
            "label": ("Downtime" if lang == "en" else "Простой"),
            "value": (f"{_w_tot} {_fmt_n(sd_min, 0)} {_u_min} ({sd_h:.1f} {_u_h}), "
                      f"{_w_days_dt} — {snapshot.get('shutdown_days_count') or 0}"),
        })
    q_trend = snapshot.get("q_trend") or {}
    if q_trend.get("slope_per_day") is not None:
        cust_lines.append({
            "label": ("Q trend" if lang == "en" else "Тренд Q"),
            "value": (f"{_trend_arrow(q_trend.get('slope_per_day'))} "
                      f"{_fmt_n(q_trend.get('slope_per_day'), 3)} {_u_q} (за весь период)"),
        })
    if cust_lines:
        blocks.append({
            "title": ("UzKorGaz data analysis (well_daily)" if lang == "en" else "Анализ данных UzKorGaz (well_daily)"),
            "color": "cust",
            "lines": cust_lines,
        })

    # ─── Блок 2: Анализ UniTool (если был наложен) ───
    unitool = snapshot.get("unitool") or None
    if unitool:
        our_lines: list[dict[str, str]] = []
        if unitool.get("equip_dt"):
            v = f"{str(unitool['equip_dt'])[:10]}"
            if unitool.get("dropped_pre_equip"):
                v += f" (отброшено {unitool['dropped_pre_equip']} точек до установки)"
            our_lines.append({"label": ("Sensor installation" if lang == "en" else "Установка датчика"), "value": v})
        our_lines.append({
            "label": ("Measurement period" if lang == "en" else "Период измерений"),
            "value": (f"{unitool.get('first_date') or '—'} — "
                      f"{unitool.get('last_date') or '—'} "
                      f"({unitool.get('days') or 0} {_u_days})"),
        })
        dmap = unitool.get("describe_map") or {}
        q_our = dmap.get("Дебит общий, {_u_q}") or {}
        dp_our = dmap.get("ΔP, {_u_dp}") or {}
        pt_our = dmap.get("Устье, {_u_dp}") or {}
        pl_our = dmap.get("Шлейф, {_u_dp}") or {}
        if unitool.get("has_flow"):
            our_lines.append({
                "label": f"Q (расчёт по штуцеру {unitool.get('choke_mm') or '—'} мм)",
                "value": (f"{_w_avg} {_fmt_n(q_our.get('mean'))}, "
                          f"{_w_med} {_fmt_n(q_our.get('median'))} {_u_q}"),
            })
        else:
            our_lines.append({
                "label": "Q",
                "value": "не рассчитан — нет данных по штуцеру в well_construction",
            })
        if dp_our.get("mean") is not None or dp_our.get("median") is not None:
            our_lines.append({
                "label": "ΔP",
                "value": (f"{_w_avg} {_fmt_n(dp_our.get('mean'))}, "
                          f"{_w_med} {_fmt_n(dp_our.get('median'))} {_u_dp}"),
            })
        if pt_our.get("median") is not None or pl_our.get("median") is not None:
            our_lines.append({
                "label": ("Pressures (median)" if lang == "en" else "Давления (медиана)"),
                "value": (f"{_w_wh} {_fmt_n(pt_our.get('median'))}, "
                          f"{_w_fl} {_fmt_n(pl_our.get('median'))} {_u_dp}"),
            })
        blocks.append({
            "title": "Анализ данных UniTool (LoRa-датчики)",
            "color": "our",
            "lines": our_lines,
        })

        # ─── Блок 3: Совместный период ───
        c_first = snapshot.get("date_min")
        c_last = snapshot.get("date_max")
        o_first = unitool.get("first_date")
        o_last = unitool.get("last_date")
        if c_first and c_last and o_first and o_last:
            inter_start = max(c_first, o_first)
            inter_end = min(c_last, o_last)
            if inter_start <= inter_end:
                try:
                    from datetime import date as _date
                    d1 = _date.fromisoformat(str(inter_start)[:10])
                    d2 = _date.fromisoformat(str(inter_end)[:10])
                    days = (d2 - d1).days + 1
                except Exception:
                    days = 0
                cust_days = int(snapshot.get("days") or 0)
                our_days = int(unitool.get("days") or 0)
                ratio = (abs(cust_days - our_days) / max(cust_days, our_days) * 100
                         if (cust_days and our_days) else 0)
                compat_note = (
                    "Периоды сопоставимы (≤ 10% разницы) — "
                    "сравнение в основной таблице корректно."
                    if ratio <= 10 else
                    "Периоды несопоставимы (> 10% разницы) — "
                    "корректное сравнение только в таблице «Строгое сравнение» ниже."
                )
                blocks.append({
                    "title": "Совместный период UzKorGaz ∩ UniTool",
                    "color": "overlap",
                    "lines": [
                        {"label": "Совместных суток",
                         "value": f"{days} ({inter_start} — {inter_end})"},
                        {"label": "Полные периоды",
                         "value": (f"UzKorGaz {cust_days} сут, UniTool "
                                   f"{our_days} сут (разница {ratio:.1f}\\%)")},  # \\% для LaTeX
                        {"label": "Сопоставимость", "value": compat_note},
                    ],
                })
            else:
                blocks.append({
                    "title": "Совместный период UzKorGaz ∩ UniTool",
                    "color": "overlap",
                    "lines": [{
                        "label": "Внимание",
                        "value": "Совместный период отсутствует — "
                                 "UzKorGaz и UniTool не пересекаются по времени.",
                    }],
                })
    return blocks


# ──────────────────────────── Чтение из БД ─────────────────────────────


def get_dataset_meta(db: Session) -> dict[str, Any]:
    row = db.execute(text("""
        SELECT COUNT(*)                    AS rows,
               COUNT(DISTINCT well)        AS wells,
               COUNT(DISTINCT ggu)         AS ggus,
               MIN(date)                   AS date_min,
               MAX(date)                   AS date_max,
               MAX(loaded_at)              AS last_loaded
        FROM well_daily
    """)).fetchone()
    if not row or not row[0]:
        return {"rows": 0, "wells": 0, "ggus": 0,
                "date_min": None, "date_max": None, "last_loaded": None}
    return {
        "rows": int(row[0] or 0),
        "wells": int(row[1] or 0),
        "ggus": int(row[2] or 0),
        "date_min": row[3].isoformat() if row[3] else None,
        "date_max": row[4].isoformat() if row[4] else None,
        "last_loaded": row[5].isoformat(timespec="seconds") if row[5] else None,
    }


def get_wells(db: Session) -> list[dict[str, Any]]:
    """Список скважин в well_daily с диапазоном дат для каждой."""
    rows = db.execute(text("""
        SELECT well,
               MAX(ggu)            AS ggu,
               COUNT(*)            AS days,
               MIN(date)           AS date_min,
               MAX(date)           AS date_max
        FROM well_daily
        GROUP BY well
        ORDER BY
            (well ~ '^\\d+(\\.\\d+)?$') DESC,
            CASE WHEN well ~ '^\\d+$' THEN CAST(well AS INTEGER) ELSE NULL END,
            well
    """)).fetchall()
    return [
        {
            "well": r[0],
            "ggu": r[1],
            "days": int(r[2]),
            "date_min": r[3].isoformat() if r[3] else None,
            "date_max": r[4].isoformat() if r[4] else None,
        }
        for r in rows
    ]


def load_for_well(
    db: Session,
    well: str,
    d_from: date | None = None,
    d_to: date | None = None,
) -> pd.DataFrame:
    """Получить ряд по одной скважине (отсортирован по дате)."""
    sql = """
        SELECT date, ggu, well, choke_mm, p_wellhead, p_annular,
               annular_packer, p_flowline, q_gas_total, q_gas_working,
               shutdown_min, p_static, source_sheet, source_file, loaded_at
        FROM well_daily
        WHERE well = :well
    """
    params: dict[str, Any] = {"well": str(well)}
    if d_from:
        sql += " AND date >= :d_from"
        params["d_from"] = d_from
    if d_to:
        sql += " AND date <= :d_to"
        params["d_to"] = d_to
    sql += " ORDER BY date"

    rows = db.execute(text(sql), params).mappings().fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    if "annular_packer" in df.columns:
        df["annular_packer"] = df["annular_packer"].astype(bool)
    return df


def well_availability(db: Session, well: str) -> dict[str, Any]:
    """Доступность данных по скважине во ВСЁМ хранилище well_daily.

    Возвращает {has_data, ggu, days, date_min, date_max, gaps_count}.
    Используется для подсказки пользователю — какой период доступен,
    прежде чем он выберет окно анализа.
    """
    row = db.execute(text("""
        SELECT MAX(ggu)        AS ggu,
               COUNT(*)        AS days,
               MIN(date)       AS date_min,
               MAX(date)       AS date_max
        FROM well_daily
        WHERE well = :well
    """), {"well": str(well)}).fetchone()

    if not row or not row[1]:
        return {
            "has_data": False, "well": str(well),
            "ggu": None, "days": 0, "date_min": None, "date_max": None,
            "gaps_count": 0, "expected_days": 0,
        }
    days = int(row[1] or 0)
    d_min = row[2]
    d_max = row[3]
    expected = (d_max - d_min).days + 1 if (d_min and d_max) else 0
    return {
        "has_data": True,
        "well": str(well),
        "ggu": row[0],
        "days": days,
        "date_min": d_min.isoformat() if d_min else None,
        "date_max": d_max.isoformat() if d_max else None,
        "expected_days": expected,
        "gaps_count": max(0, expected - days),
    }


def find_well(db: Session, well_number: str) -> dict[str, Any] | None:
    """Найти скважину в `wells` по строковому номеру из well_daily.

    Возвращает {id, number, name} или None.

    Алгоритм (строгий, без ILIKE '%N%' — иначе '128' ложно совпадёт с '1280'):
      1) Если well_number — целое: WHERE number = :n (самый надёжный ключ).
      2) Точное совпадение по name: 'Скв <N>' / 'Скв.<N>' / 'Скважина <N>' / '<N>'.
      3) Ничего не возвращаем (пусть UI скажет «не найдено» и не даст overlay).

    При нескольких совпадениях №1 — берём МЕНЬШИЙ id (обычно это более старая
    запись, не тест). Этот же критерий — детерминированный, не зависит от
    порядка вставки.
    """
    s = str(well_number).strip()
    if not s:
        return None

    # 1) По номеру (точное совпадение integer)
    try:
        n = int(float(s.replace(",", ".")))
        row = db.execute(text("""
            SELECT id, number, name FROM wells
            WHERE number = :n
            ORDER BY id
            LIMIT 1
        """), {"n": n}).fetchone()
        if row:
            return {"id": int(row[0]), "number": row[1], "name": row[2]}
    except (ValueError, TypeError):
        pass

    # 2) Точное совпадение по имени
    row = db.execute(text("""
        SELECT id, number, name FROM wells
        WHERE name IN (:s, :skv, :skv2, :skv3, :skvazh)
        ORDER BY id
        LIMIT 1
    """), {
        "s":       s,
        "skv":     f"Скв {s}",
        "skv2":    f"Скв. {s}",
        "skv3":    f"Скв.{s}",
        "skvazh":  f"Скважина {s}",
    }).fetchone()
    if row:
        return {"id": int(row[0]), "number": row[1], "name": row[2]}

    return None


def find_well_id_by_number(db: Session, well_number: str) -> int | None:
    """Back-compat обёртка: только id."""
    w = find_well(db, well_number)
    return w["id"] if w else None


# ───── Наши давления через pressure_raw + verified masks ─────
#
# Конвейер тот же, что в daily_report_service._load_masked_hourly:
#   pressure_raw → clean_pressure → load_active_masks(verified_only=True)
#                → apply_masks → false-zeros filter → resample.
#
# Различие: ресэмпл по СУТКАМ (1d), не по часам, и сразу считаем
# три ряда — p_tube, p_line, dp_working (ΔP с фильтром рабочих часов).


def _live_flow_daily(
    db: Session,
    well_id: int,
    d_from: date,
    d_to: date,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Живой pipeline-расчёт для диапазона дат — ОДИН для всех мест.

    Pipeline ТОЧНО как в /api/flow-rate/calculate (страница скважины):
        get_pressure_data → clean_pressure → load_active_masks + apply_masks
            → df.index += 5h (UTC→Kungrad) → smooth_pressure
            → calculate_flow_rate → calculate_purge_loss
            → calculate_cumulative → aggregate_to_daily

    Returns
    -------
    (daily_rows, meta)
        daily_rows: список {result_date, avg_p_tube, avg_p_line, avg_dp,
                            avg_flow_rate, cumulative_flow, downtime_minutes, ...}
        meta: {choke_mm, choke_source, mask_count, sensor_first_date}
    """
    from datetime import datetime as _dt, time as _time, timedelta as _td

    meta: dict[str, Any] = {
        "choke_mm": None, "choke_source": None,
        "mask_count": 0, "sensor_first_date": None,
    }
    try:
        from backend.services.flow_rate.data_access import (
            get_pressure_data, get_choke_mm,
        )
        from backend.services.flow_rate.cleaning import (
            clean_pressure, smooth_pressure,
        )
        from backend.services.flow_rate.calculator import (
            calculate_flow_rate, calculate_cumulative, calculate_purge_loss,
        )
        from backend.services.flow_rate.config import FlowRateConfig
        from backend.services.flow_rate.scenario_service import aggregate_to_daily
        from backend.services.pressure_mask_service import (
            load_active_masks, apply_masks as _apply_masks,
        )
    except Exception as exc:
        log.warning("[_live_flow_daily] flow_rate/masks unavailable: %s", exc)
        return [], meta

    # Дата первого измерения — ограничивает нижнюю границу
    row = db.execute(text("""
        SELECT MIN(measured_at)::date
        FROM pressure_raw
        WHERE well_id = :wid
          AND (p_tube IS NOT NULL OR p_line IS NOT NULL)
    """), {"wid": well_id}).fetchone()
    sensor_first_date = row[0] if row and row[0] else None
    meta["sensor_first_date"] = (
        sensor_first_date.isoformat() if sensor_first_date else None
    )
    if sensor_first_date is None:
        return [], meta

    # Эффективный период в Kungrad-local
    d_from_eff = d_from
    if d_from_eff is None or d_from_eff < sensor_first_date:
        d_from_eff = sensor_first_date
    d_to_eff = d_to or date.today()
    if d_to_eff < d_from_eff:
        return [], meta

    KUNGRAD_OFFSET = _td(hours=5)
    utc_start = _dt.combine(d_from_eff, _time(0, 0)) - KUNGRAD_OFFSET
    utc_end = _dt.combine(d_to_eff, _time(23, 59, 59)) - KUNGRAD_OFFSET

    # 1) Сырьё
    df_raw = get_pressure_data(well_id, utc_start.isoformat(), utc_end.isoformat())
    if df_raw is None or df_raw.empty:
        return [], meta

    # 2) Чистка
    df = clean_pressure(df_raw)
    if df.empty:
        return [], meta

    # 3) Маски (все active — как /api/flow-rate/calculate, без verified_only=True)
    try:
        masks = load_active_masks(well_id, utc_start, utc_end)
        if masks:
            df, mc = _apply_masks(df, masks)
            meta["mask_count"] = int(mc)
    except Exception as exc:
        log.warning("[_live_flow_daily] mask apply error: %s", exc)

    # 4) UTC → Kungrad
    df.index = df.index + KUNGRAD_OFFSET

    # 5) Сглаживание
    try:
        df = smooth_pressure(df)
    except Exception as exc:
        log.warning("[_live_flow_daily] smooth error: %s", exc)

    # 6) Штуцер. Приоритет:
    #    (1) get_choke_mm() — единая точка для всей системы (well, daily_report,
    #        adaptation_report, наш конвейер). Чинено в data_access.py.
    #    (2) Мода choke_mm из well_daily (сводка заказчика) за период —
    #        используется только если в well_construction штуцер вообще
    #        отсутствует (например, скважина не паспортизована).
    try:
        choke_mm = get_choke_mm(well_id)
    except Exception:
        choke_mm = None
    meta["choke_source"] = "well_construction" if choke_mm else None

    w_row = db.execute(
        text("SELECT number FROM wells WHERE id = :wid"), {"wid": well_id},
    ).fetchone()
    well_number = w_row[0] if w_row else None

    if (not choke_mm or choke_mm <= 0) and well_number is not None:
        r = db.execute(text("""
            SELECT choke_mm FROM well_daily
            WHERE well = :well AND choke_mm IS NOT NULL AND choke_mm > 0
              AND date >= :d_from AND date <= :d_to
            GROUP BY choke_mm
            ORDER BY COUNT(*) DESC, MAX(date) DESC
            LIMIT 1
        """), {
            "well": str(well_number),
            "d_from": d_from_eff, "d_to": d_to_eff,
        }).fetchone()
        if r and r[0]:
            choke_mm = float(r[0])
            meta["choke_source"] = "well_daily (сводка заказчика)"

    meta["choke_mm"] = float(choke_mm) if choke_mm else None

    # 7) Дебит → накопленный → суточная агрегация (тот же aggregate_to_daily)
    if choke_mm and choke_mm > 0:
        df_flow = calculate_flow_rate(df, float(choke_mm), FlowRateConfig())
        if df_flow.empty or "flow_rate" not in df_flow.columns:
            return [], meta
        try:
            df_flow = calculate_purge_loss(df_flow)
        except Exception as exc:
            log.warning("[_live_flow_daily] purge_loss error: %s", exc)
        df_flow = calculate_cumulative(df_flow)
        daily_rows = aggregate_to_daily(df_flow)
        return daily_rows, meta

    # 8) Без штуцера — только давления (суточная группировка по Kungrad-date)
    tmp = df.copy()
    tmp["_d"] = tmp.index.date
    grouped = (
        tmp.groupby("_d")
           .agg(p_tube=("p_tube", "mean"),
                p_line=("p_line", "mean"))
           .reset_index()
    )
    rows = []
    for _, r in grouped.iterrows():
        pt = float(r["p_tube"]) if pd.notna(r["p_tube"]) else None
        pl = float(r["p_line"]) if pd.notna(r["p_line"]) else None
        dp = (pt - pl) if (pt is not None and pl is not None) else None
        rows.append({
            "result_date": r["_d"],
            "avg_p_tube": pt, "avg_p_line": pl, "avg_dp": dp,
            "avg_flow_rate": None, "cumulative_flow": None,
            "downtime_minutes": None,
        })
    return rows, meta


def _load_masked_daily_pressure(
    well_id: int,
    d_from: date,
    d_to: date,
) -> pd.DataFrame:
    """Суточные средние давлений с применёнными verified-масками.

    Returns
    -------
    DataFrame с колонками:
        d        : date
        p_tube   : суточное среднее p_tube (после масок и NULLIF(0))
        p_line   : суточное среднее p_line
        dp       : суточное среднее ΔP — только из «рабочих часов»
                   (p_tube > p_line, 0.1 < ΔP < 30)
    Пустой DataFrame, если по скважине нет данных в pressure_raw.
    """
    from datetime import datetime as _dt, time as _time, timedelta as _td

    # Период по UTC-границам суток (pressure_raw хранит timestamps как
    # «Кунградское время в naive datetime», но get_pressure_data
    # принимает ISO-строки и фильтрует по measured_at — так же,
    # как делает daily_report_service).
    utc_start = _dt.combine(d_from, _time.min)
    utc_end = _dt.combine(d_to, _time.max)

    try:
        from backend.services.flow_rate.data_access import get_pressure_data
        from backend.services.flow_rate.cleaning import clean_pressure
        from backend.services.pressure_mask_service import (
            load_active_masks, apply_masks as _apply_masks,
        )
    except Exception as exc:
        log.warning("[masked_daily] модули flow_rate/pressure_mask недоступны: %s", exc)
        return pd.DataFrame()

    df_raw = get_pressure_data(well_id, utc_start.isoformat(), utc_end.isoformat())
    if df_raw is None or df_raw.empty:
        return pd.DataFrame()

    df = clean_pressure(df_raw)
    if df.empty:
        return pd.DataFrame()

    try:
        masks = load_active_masks(well_id, utc_start, utc_end, verified_only=True)
        if masks:
            df, _ = _apply_masks(df, masks)
    except Exception as exc:
        log.warning("[masked_daily] mask apply error: %s", exc)

    # NB: false zeros уже отфильтрованы в clean_pressure (до масок).
    # НЕ фильтруем повторно — маски типа zero_all ставят настоящие нули,
    # которые должны остаться в данных (парность с compute_full_flow).

    # ΔP считаем построчно с фильтром рабочих часов.
    valid = (
        df["p_tube"].notna() & df["p_line"].notna() &
        (df["p_tube"] > df["p_line"]) &
        ((df["p_tube"] - df["p_line"]) > 0.1) &
        ((df["p_tube"] - df["p_line"]) < 30)
    )
    df["dp_working"] = (df["p_tube"] - df["p_line"]).where(valid)

    # Группируем по календарной дате (в той TZ, в которой лежит index).
    daily = (
        df.assign(_d=df.index.date)
          .groupby("_d", as_index=True)
          .agg(p_tube=("p_tube", "mean"),
               p_line=("p_line", "mean"),
               dp=("dp_working", "mean"))
          .reset_index()
          .rename(columns={"_d": "d"})
    )
    daily = daily.sort_values("d").reset_index(drop=True)
    return daily


def our_daily_data(
    db: Session,
    well_id: int,
    d_from: date | None = None,
    d_to: date | None = None,
) -> dict[str, Any]:
    """Наши суточные данные для overlay. Использует _live_flow_daily ─
    единый pipeline (как /api/flow-rate/calculate)."""
    # Инфо о скважине
    w_row = db.execute(
        text("SELECT id, number, name FROM wells WHERE id = :wid"),
        {"wid": well_id},
    ).fetchone()
    well_info = (
        {"id": int(w_row[0]), "number": w_row[1], "name": w_row[2]}
        if w_row else None
    )

    daily_rows, meta = _live_flow_daily(db, well_id, d_from, d_to)

    dates  = [r["result_date"].isoformat() for r in daily_rows]
    p_tube = [_fmt_float(r.get("avg_p_tube")) for r in daily_rows]
    p_line = [_fmt_float(r.get("avg_p_line")) for r in daily_rows]
    dp     = [_fmt_float(r.get("avg_dp")) for r in daily_rows]
    q_avg  = [_fmt_float(r.get("avg_flow_rate")) for r in daily_rows]
    q_cum  = [_fmt_float(r.get("cumulative_flow")) for r in daily_rows]
    dntm   = [_fmt_float(r.get("downtime_minutes")) for r in daily_rows]

    return {
        "well_id": well_id,
        "well": well_info,
        "scenario_id": None,
        "scenario_ids": [],
        "sensor_first_date": meta.get("sensor_first_date"),
        "choke_mm": meta.get("choke_mm"),
        "choke_source": meta.get("choke_source"),
        "mask_count": meta.get("mask_count", 0),
        "pressure": {
            "dates":  dates,
            "p_tube": p_tube,
            "p_line": p_line,
            "dp":     dp,
        },
        "flow": {
            "dates":           dates,
            "avg_flow_rate":   q_avg,
            "cumulative_flow": q_cum,
            "downtime":        dntm,
        },
        "has_pressure": any(v is not None for v in p_tube),
        "has_flow": any(v is not None for v in q_avg),
    }


def _empty_our_data(db: Session, well_id: int) -> dict[str, Any]:
    w_row = db.execute(
        text("SELECT id, number, name FROM wells WHERE id = :wid"),
        {"wid": well_id},
    ).fetchone()
    return {
        "well_id": well_id,
        "well": (
            {"id": int(w_row[0]), "number": w_row[1], "name": w_row[2]}
            if w_row else None
        ),
        "scenario_id": None, "scenario_ids": [],
        "sensor_first_date": None, "choke_mm": None, "mask_count": 0,
        "pressure": {"dates": [], "p_tube": [], "p_line": [], "dp": []},
        "flow": {"dates": [], "avg_flow_rate": [], "cumulative_flow": [], "downtime": []},
        "has_pressure": False, "has_flow": False,
    }


# ─────────────── Универсальный time series (для compare) ───────────────

# source: 'customer' (well_daily),
#         'our_pressure' (pressure_hourly → суточные средние),
#         'our_flow' (flow_result → суточный avg_flow_rate)
# metric: 'dp' | 'q_total' | 'q_working' | 'p_wellhead' | 'p_flowline'


SOURCE_LABELS = {
    "customer":     "Заказчик (суточная сводка)",
    "our_pressure": "Наши датчики (live: pressure_raw + маски + агрегация по суткам)",
    "our_flow":     "Наш расчёт (live flow_rate — как /well)",
}
METRIC_LABELS = {
    "dp":         "ΔP = P_устье − P_шлейф, кгс/см²",
    "q_total":    "Q общий, тыс.м³/сут",
    "q_working":  "Q рабочий, тыс.м³/сут",
    "p_wellhead": "P устье, кгс/см²",
    "p_flowline": "P шлейф, кгс/см²",
}


def time_series(
    db: Session,
    *,
    source: str,
    well: str,
    metric: str,
    d_from: date,
    d_to: date,
) -> dict[str, Any]:
    """Единая точка для графика «период → значения» из любого источника.

    Возвращает:
        {
          ok, error?,
          source, metric, label,
          well: {id, number, name} | None,
          dates: [...iso...],
          values: [...float|None...],
        }
    """
    if source not in SOURCE_LABELS:
        return {"ok": False, "error": f"Неизвестный источник: {source}"}
    if metric not in METRIC_LABELS:
        return {"ok": False, "error": f"Неизвестная метрика: {metric}"}

    # ── Источник: заказчик (well_daily) ──────────────────────
    if source == "customer":
        expr_map = {
            "dp":         "p_wellhead - p_flowline",
            "q_total":    "q_gas_total",
            "q_working":  "q_gas_working",
            "p_wellhead": "p_wellhead",
            "p_flowline": "p_flowline",
        }
        sql = text(f"""
            SELECT date, ({expr_map[metric]}) AS v
            FROM well_daily
            WHERE well = :well
              AND date BETWEEN :d_from AND :d_to
            ORDER BY date
        """)
        rows = db.execute(sql, {
            "well": str(well), "d_from": d_from, "d_to": d_to,
        }).fetchall()
        return {
            "ok": True, "source": source, "metric": metric,
            "label": f"{SOURCE_LABELS[source]} — скв. № {well}",
            "well": None,
            "dates":  [r[0].isoformat() for r in rows],
            "values": [_fmt_float(r[1]) for r in rows],
        }

    # Остальные источники используют wells.id
    w = find_well(db, well)
    if not w:
        return {
            "ok": False,
            "error": f"Скв. № {well} не найдена в таблице wells",
            "source": source, "metric": metric,
        }

    # ── Источник: наши давления — ТОТ ЖЕ live-pipeline ──
    if source == "our_pressure":
        if metric not in ("dp", "p_wellhead", "p_flowline"):
            return {
                "ok": False,
                "error": f"Для источника our_pressure метрика {metric} не поддерживается",
            }

        daily_rows, meta = _live_flow_daily(db, w["id"], d_from, d_to)
        if not daily_rows:
            return {
                "ok": True, "source": source, "metric": metric,
                "label": f"{SOURCE_LABELS[source]} — {w['name'] or ('Скв ' + str(w['number']))}",
                "well": w, "dates": [], "values": [],
            }

        if metric == "dp":
            col = "avg_dp"
        elif metric == "p_wellhead":
            col = "avg_p_tube"
        else:
            col = "avg_p_line"

        return {
            "ok": True, "source": source, "metric": metric,
            "label": f"{SOURCE_LABELS[source]} — {w['name'] or ('Скв ' + str(w['number']))}",
            "well": w,
            "dates":  [r["result_date"].isoformat() for r in daily_rows],
            "values": [_fmt_float(r.get(col)) for r in daily_rows],
        }

    # ── Источник: наш расчёт дебита — ТОТ ЖЕ live-pipeline ──
    if source == "our_flow":
        if metric == "q_total":
            col = "avg_flow_rate"
        elif metric == "dp":
            col = "avg_dp"
        elif metric == "q_working":
            # Q рабочий = avg_flow_rate * (1440 - downtime) / 1440
            col = "__derived_q_working__"
        else:
            return {
                "ok": False,
                "error": f"Для источника our_flow метрика {metric} не поддерживается",
            }

        daily_rows, meta = _live_flow_daily(db, w["id"], d_from, d_to)
        if not daily_rows:
            return {
                "ok": False,
                "error": (
                    f"Нет данных для расчёта (скв. {w['name'] or w['number']}, "
                    f"штуцер: {meta.get('choke_source') or 'не найден'})."
                ),
                "source": source, "metric": metric, "well": w,
                "dates": [], "values": [],
            }

        dates = [r["result_date"].isoformat() for r in daily_rows]
        if col == "__derived_q_working__":
            values: list[Any] = []
            for r in daily_rows:
                q = r.get("avg_flow_rate")
                dm = r.get("downtime_minutes") or 0
                if q is None:
                    values.append(None)
                else:
                    values.append(_fmt_float(q * (1440.0 - dm) / 1440.0))
        else:
            values = [_fmt_float(r.get(col)) for r in daily_rows]

        return {
            "ok": True, "source": source, "metric": metric,
            "label": (
                f"{SOURCE_LABELS[source]} — "
                f"{w['name'] or ('Скв ' + str(w['number']))} "
                f"(live, choke={meta.get('choke_mm')}мм)"
            ),
            "well": w,
            "choke_mm": meta.get("choke_mm"),
            "choke_source": meta.get("choke_source"),
            "mask_count": meta.get("mask_count"),
            "dates": dates,
            "values": values,
        }

    return {"ok": False, "error": "unreachable"}


def coverage(
    db: Session,
    well: str,
    d_from: date,
    d_to: date,
) -> dict[str, Any]:
    """Какие даты периода уже есть в БД для скважины (для UI/индикации)."""
    rows = db.execute(text("""
        SELECT date FROM well_daily
        WHERE well = :well AND date BETWEEN :d_from AND :d_to
        ORDER BY date
    """), {"well": str(well), "d_from": d_from, "d_to": d_to}).fetchall()
    present = {r[0] for r in rows}
    expected_days = (d_to - d_from).days + 1
    from datetime import timedelta as _td
    all_dates = [d_from + _td(days=i) for i in range(expected_days)]
    missing = [d.isoformat() for d in all_dates if d not in present]
    return {
        "expected_days": expected_days,
        "present_days": len(present),
        "missing_dates": missing[:50],
        "missing_total": expected_days - len(present),
    }


# ──────────────────────────── Аналитика ────────────────────────────────


def _fmt_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def df_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Преобразовать DataFrame в JSON-сериализуемый список (NaN → None, date → ISO)."""
    if df.empty:
        return []
    out = []
    for r in df.to_dict(orient="records"):
        clean: dict[str, Any] = {}
        for k, v in r.items():
            if isinstance(v, (pd.Timestamp, datetime)):
                clean[k] = v.date().isoformat() if isinstance(v, pd.Timestamp) else v.isoformat()
            elif isinstance(v, date):
                clean[k] = v.isoformat()
            elif isinstance(v, float):
                clean[k] = None if (math.isnan(v) or math.isinf(v)) else v
            elif isinstance(v, np.integer):
                clean[k] = int(v)
            elif isinstance(v, np.floating):
                f = float(v)
                clean[k] = None if (math.isnan(f) or math.isinf(f)) else f
            elif isinstance(v, np.bool_):
                clean[k] = bool(v)
            else:
                clean[k] = v
        out.append(clean)
    return out


def describe_well_period(df: pd.DataFrame, lang: str = "ru") -> list[dict[str, Any]]:
    """Описательная статистика по числовым параметрам за период."""
    if df.empty:
        return []
    _labels = _param_labels(lang)
    cols = [c for c in PARAM_LABELS.keys() if c in df.columns]
    if not cols:
        return []
    desc = df[cols].describe().T
    desc = desc.rename(columns={
        "count": "N", "mean": "mean", "std": "std",
        "min": "min", "25%": "q25", "50%": "median",
        "75%": "q75", "max": "max",
    })
    out = []
    for k, row in desc.iterrows():
        out.append({
            "param": k,
            "label": _labels.get(k, k),
            "n":      int(row.get("N", 0)),
            "mean":   _fmt_float(row.get("mean")),
            "std":    _fmt_float(row.get("std")),
            "min":    _fmt_float(row.get("min")),
            "q25":    _fmt_float(row.get("q25")),
            "median": _fmt_float(row.get("median")),
            "q75":    _fmt_float(row.get("q75")),
            "max":    _fmt_float(row.get("max")),
        })
    return out


def _linreg_slope(x: np.ndarray, y: np.ndarray) -> float | None:
    mask = np.isfinite(x) & np.isfinite(y)
    if mask.sum() < 2:
        return None
    try:
        slope, _ = np.polyfit(x[mask], y[mask], 1)
        f = float(slope)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return None


def monthly_stats(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Помесячные агрегаты для одной скважины (среднее, медиана, тренд)."""
    if df.empty:
        return []
    d = df.copy()
    d["_month"] = d["date"].dt.to_period("M")
    d["_dp"] = d["p_wellhead"] - d["p_flowline"]

    out = []
    for m_period, grp in d.groupby("_month", sort=True):
        x_days = (grp["date"] - grp["date"].min()).dt.total_seconds().to_numpy() / 86400.0
        q_total = grp["q_gas_total"].to_numpy(dtype=float)
        q_work  = grp["q_gas_working"].to_numpy(dtype=float)
        dp      = grp["_dp"].to_numpy(dtype=float)

        out.append({
            "month": m_period.strftime("%Y-%m"),
            "month_label": f"{RUS_MONTHS[m_period.month]} {m_period.year}",
            "days": int(grp["date"].nunique()),
            "mean_q_total":     _fmt_float(np.nanmean(q_total)) if np.isfinite(q_total).any() else None,
            "median_q_total":   _fmt_float(np.nanmedian(q_total)) if np.isfinite(q_total).any() else None,
            "mean_q_working":   _fmt_float(np.nanmean(q_work)) if np.isfinite(q_work).any() else None,
            "median_q_working": _fmt_float(np.nanmedian(q_work)) if np.isfinite(q_work).any() else None,
            "mean_dp":          _fmt_float(np.nanmean(dp)) if np.isfinite(dp).any() else None,
            "median_dp":        _fmt_float(np.nanmedian(dp)) if np.isfinite(dp).any() else None,
            "trend_q_total":    _linreg_slope(x_days, q_total),
            "trend_q_working":  _linreg_slope(x_days, q_work),
            "trend_dp":         _linreg_slope(x_days, dp),
            "mean_p_wellhead":  _fmt_float(np.nanmean(grp["p_wellhead"].to_numpy(dtype=float))),
            "mean_shutdown":    _fmt_float(np.nanmean(grp["shutdown_min"].to_numpy(dtype=float))),
            "date_min": grp["date"].min().date().isoformat(),
            "date_max": grp["date"].max().date().isoformat(),
        })
    return out


# Предложения помесячного описания. Переводятся целиком, подстановки по именам.
_MD = {
    "ru": {
        "head": "За месяц в выборке {days} суток",
        "head_work": ", около {h} часов рабочего времени",
        "q_total": "Общий дебит: среднее {avg}, медиана {med} тыс.м³/сут.",
        "q_work": "Рабочий дебит: среднее {avg}, медиана {med} тыс.м³/сут.",
        "dp": "Перепад давления: среднее {avg}, медиана {med} кгс/см².",
        "p_wh": "Среднее устьевое давление: {v} кгс/см².",
        "sd": "Простой: в среднем {v} мин/сут{tail}.",
        "sd_tail": ", всего около {h} часов за месяц",
        "tr_none": "Тренд по дебиту определить нельзя — мало данных.",
        "tr_flat": "Тренд по общему дебиту плоский ({v} тыс.м³/сут в день).",
        "tr_up": "По общему дебиту наблюдается рост ({v} тыс.м³/сут в день).",
        "tr_down": "По общему дебиту наблюдается снижение ({v} тыс.м³/сут в день).",
        "cmp_head": "Изменение к предыдущему месяцу: ",
        "first": "Первый месяц в выборке — базовый ориентир для сравнения.",
        "n_q_total": "общий дебит", "n_q_work": "рабочий дебит",
        "n_dp": "перепад давления", "n_sd": "простой",
        "u_q": " тыс.м³/сут", "u_dp": " кгс/см²", "u_sd": " мин/сут",
    },
    "en": {
        "head": "The sample for the month contains {days} days",
        "head_work": ", about {h} hours of operating time",
        "q_total": "Total flow rate: mean {avg}, median {med} 10³ m³/day.",
        "q_work": "Operating flow rate: mean {avg}, median {med} 10³ m³/day.",
        "dp": "Differential pressure: mean {avg}, median {med} kgf/cm².",
        "p_wh": "Average wellhead pressure: {v} kgf/cm².",
        "sd": "Downtime: {v} min/day on average{tail}.",
        "sd_tail": ", about {h} hours in total for the month",
        "tr_none": "The flow rate trend cannot be determined — insufficient data.",
        "tr_flat": "The total flow rate trend is flat ({v} 10³ m³/day per day).",
        "tr_up": "The total flow rate shows growth ({v} 10³ m³/day per day).",
        "tr_down": "The total flow rate shows a decline ({v} 10³ m³/day per day).",
        "cmp_head": "Change from the previous month: ",
        "first": "The first month in the sample is the baseline for comparison.",
        "n_q_total": "total flow rate", "n_q_work": "operating flow rate",
        "n_dp": "differential pressure", "n_sd": "downtime",
        "u_q": " 10³ m³/day", "u_dp": " kgf/cm²", "u_sd": " min/day",
    },
}


def monthly_description(months: list[dict[str, Any]],
                        lang: str = "ru") -> list[dict[str, str]]:
    """Развёрнутое описание помесячной динамики.

    Для каждого месяца текстом выводим: число суток в выборке, оценочное
    рабочее время (минут/часов с учётом среднего простоя), средние и
    медианные Q общ./раб., ΔP, P уст., тренд Q, простой (мин/сут и всего
    часов), а также абсолютное и относительное изменение ключевых
    показателей к предыдущему месяцу.
    """
    if not months:
        return []
    T = _MD.get(lang if lang in _MD else "ru")

    def _cmp(curr: float | None, prev: float | None, unit: str, name: str) -> str | None:
        if curr is None or prev is None:
            return None
        diff = curr - prev
        if prev:
            pct = diff / prev * 100.0
            return f"{name} {diff:+.1f}{unit} ({pct:+.1f}\\%)"  # \\% для LaTeX
        return f"{name} {diff:+.1f}{unit}"

    def _trend_txt(slope: float | None, unit_per_day: str) -> str:
        if slope is None:
            return "тренд: данных мало"
        if abs(slope) < 0.05:
            return f"стабильная динамика (линейный тренд {slope:+.2f}{unit_per_day})"
        if slope > 0:
            return f"тенденция к росту (линейный тренд {slope:+.2f}{unit_per_day})"
        return f"тенденция к снижению (линейный тренд {slope:+.2f}{unit_per_day})"

    out = []
    prev = None
    for r in months:
        days = int(r.get("days") or 0)
        mean_sd = r.get("mean_shutdown")  # мин/сут
        # Оценка рабочего времени: (1440 − среднее простоя) × дней / 60 → часы
        if mean_sd is not None and days > 0:
            work_min_per_day = max(0.0, 1440.0 - float(mean_sd))
            work_hours_total = work_min_per_day * days / 60.0
            sd_hours_total = float(mean_sd) * days / 60.0
        else:
            work_hours_total = None
            sd_hours_total = None

        parts: list[str] = []
        # Вступительная фраза: «За месяц в выборке 28 суток, около 578 часов
        # рабочего времени.»
        head = T["head"].format(days=days)
        if work_hours_total is not None:
            head += T["head_work"].format(h=f"{work_hours_total:.0f}")
        parts.append(head + ".")

        # Дебиты — общий и рабочий
        if r.get("mean_q_total") is not None and r.get("median_q_total") is not None:
            parts.append(T["q_total"].format(
                avg=f"{r['mean_q_total']:.1f}", med=f"{r['median_q_total']:.1f}"))
        if r.get("mean_q_working") is not None and r.get("median_q_working") is not None:
            parts.append(T["q_work"].format(
                avg=f"{r['mean_q_working']:.1f}", med=f"{r['median_q_working']:.1f}"))

        # Перепад давления
        if r.get("mean_dp") is not None and r.get("median_dp") is not None:
            parts.append(T["dp"].format(
                avg=f"{r['mean_dp']:.2f}", med=f"{r['median_dp']:.2f}"))

        # Устьевое давление (среднее)
        if r.get("mean_p_wellhead") is not None:
            parts.append(T["p_wh"].format(v=f"{r['mean_p_wellhead']:.1f}"))

        # Простой
        if mean_sd is not None:
            sd_hr_txt = (T["sd_tail"].format(h=f"{sd_hours_total:.1f}")
                         if sd_hours_total is not None and sd_hours_total > 0 else "")
            parts.append(T["sd"].format(v=f"{float(mean_sd):.0f}", tail=sd_hr_txt))

        # Тренд общего дебита
        slope = r.get("trend_q_total")
        if slope is None:
            parts.append(T["tr_none"])
        elif abs(slope) < 0.05:
            parts.append(T["tr_flat"].format(v=f"{slope:+.2f}"))
        elif slope > 0:
            parts.append(T["tr_up"].format(v=f"{slope:+.2f}"))
        else:
            parts.append(T["tr_down"].format(v=f"{slope:+.2f}"))

        # Сравнение с предыдущим месяцем
        if prev is not None:
            cmp_parts = []
            for nm, key, unit in (
                (T["n_q_total"], "mean_q_total",   T["u_q"]),
                (T["n_q_work"],  "mean_q_working", T["u_q"]),
                (T["n_dp"],      "mean_dp",        T["u_dp"]),
                (T["n_sd"],      "mean_shutdown",  T["u_sd"]),
            ):
                s = _cmp(r.get(key), prev.get(key), unit, nm)
                if s:
                    cmp_parts.append(s)
            if cmp_parts:
                parts.append(T["cmp_head"] + "; ".join(cmp_parts) + ".")
        else:
            parts.append(T["first"])

        out.append({"label": _month_label(r["month_label"], lang),
                    "text": " ".join(parts)})
        prev = r
    return out


# Предложения сводки периода. Переводятся ЦЕЛИКОМ (в английском другой порядок
# слов), подстановки — по именам. lang="ru" отдаёт исходные строки без изменений.
_PS = {
    "ru": {
        "intro": ("Рассматриваемый период включает {days} суток наблюдений по данным "
                  "суточных сводок СП ООО «Uz-Kor Gas Chemical». Анализ охватывает "
                  "устьевое, затрубное, шлейфовое и статическое давление, общий и "
                  "рабочий дебиты газа, перепад давления и продолжительность простоев."),
        "q_both": ("Средний общий дебит газа за период составил {avg} тыс. м³/сут "
                   "при медианном значении {med} тыс. м³/сут."),
        "q_avg":  "Средний общий дебит газа за период составил {avg} тыс. м³/сут.",
        "qw_both": ("Средний рабочий дебит составил {avg} тыс. м³/сут, "
                    "медианный — {med} тыс. м³/сут."),
        "qw_avg": "Средний рабочий дебит составил {avg} тыс. м³/сут.",
        "dp_both": ("Средний перепад давления составил {avg} кгс/см², "
                    "медианный — {med} кгс/см²."),
        "dp_med": "Медианный перепад давления составил {med} кгс/см².",
        "sd_some": ("Суммарная продолжительность простоев составила {min} мин "
                    "(около {h} ч), простои зафиксированы в течение {days} суток."),
        "sd_none": "Простоев за период не зафиксировано.",
        "tr_flat": ("В целом за рассматриваемый период рабочий дебит характеризуется "
                    "стабильной динамикой без выраженного направленного изменения."),
        "tr_up":   ("В целом за рассматриваемый период рабочий дебит демонстрирует "
                    "тенденцию к росту."),
        "tr_down": ("В целом за рассматриваемый период рабочий дебит демонстрирует "
                    "тенденцию к снижению."),
        "best_worst": ("Наиболее высокий среднемесячный общий дебит отмечен "
                       "в {best_m} — {best_v} тыс. м³/сут, наиболее низкий — "
                       "в {worst_m} — {worst_v} тыс. м³/сут."),
    },
    "en": {
        "intro": ("The period under review covers {days} days of observations based on "
                  "the daily reports of JV Uz-Kor Gas Chemical LLC. The analysis covers "
                  "wellhead, annulus, flowline and static pressure, total and operating "
                  "gas flow rates, differential pressure and downtime duration."),
        "q_both": ("The average total gas flow rate over the period was {avg} 10³ m³/day "
                   "with a median value of {med} 10³ m³/day."),
        "q_avg":  "The average total gas flow rate over the period was {avg} 10³ m³/day.",
        "qw_both": ("The average operating flow rate was {avg} 10³ m³/day, "
                    "the median — {med} 10³ m³/day."),
        "qw_avg": "The average operating flow rate was {avg} 10³ m³/day.",
        "dp_both": ("The average differential pressure was {avg} kgf/cm², "
                    "the median — {med} kgf/cm²."),
        "dp_med": "The median differential pressure was {med} kgf/cm².",
        "sd_some": ("Total downtime amounted to {min} min (about {h} h); downtime was "
                    "recorded over {days} days."),
        "sd_none": "No downtime was recorded during the period.",
        "tr_flat": ("Overall, over the period under review the operating flow rate shows "
                    "stable dynamics without a pronounced directional change."),
        "tr_up":   ("Overall, over the period under review the operating flow rate shows "
                    "an upward trend."),
        "tr_down": ("Overall, over the period under review the operating flow rate shows "
                    "a downward trend."),
        "best_worst": ("The highest monthly average total flow rate was recorded in "
                       "{best_m} — {best_v} 10³ m³/day, the lowest — in {worst_m} — "
                       "{worst_v} 10³ m³/day."),
    },
}


def period_summary_text(
    analysis: dict[str, Any], months: list[dict[str, Any]] | None = None,
    lang: str = "ru",
) -> str:
    """Развёрнутая сводка по периоду для PDF-отчёта (раздел 2.N).

    Структура (3 абзаца):
    1. Вступление: N суток, источник данных, перечень параметров.
    2. Дебиты и перепад давления: средние и медианные значения.
    3. Простои, тренд Q, лучший/худший месяц.
    """
    days = analysis.get("days_count") or 0
    T = _PS.get(lang if lang in _PS else "ru")

    # ── Абзац 1: Вступление ──
    para1 = T["intro"].format(days=days)

    # ── Абзац 2: Дебиты и ΔP ──
    para2_parts: list[str] = []
    q_avg = analysis.get("q_total_avg")
    q_med = analysis.get("q_total_median")
    if q_avg is not None and q_med is not None:
        para2_parts.append(T["q_both"].format(avg=f"{q_avg:.1f}", med=f"{q_med:.1f}"))
    elif q_avg is not None:
        para2_parts.append(T["q_avg"].format(avg=f"{q_avg:.1f}"))

    qw_avg = analysis.get("q_working_avg")
    qw_med = analysis.get("q_working_median")
    if qw_avg is not None and qw_med is not None:
        para2_parts.append(T["qw_both"].format(avg=f"{qw_avg:.1f}", med=f"{qw_med:.1f}"))
    elif qw_avg is not None:
        para2_parts.append(T["qw_avg"].format(avg=f"{qw_avg:.1f}"))

    dp_avg = analysis.get("dp_avg")
    dp_med = analysis.get("dp_median")
    if dp_avg is not None and dp_med is not None:
        para2_parts.append(T["dp_both"].format(avg=f"{dp_avg:.2f}", med=f"{dp_med:.2f}"))
    elif dp_med is not None:
        para2_parts.append(T["dp_med"].format(med=f"{dp_med:.2f}"))

    para2 = " ".join(para2_parts) if para2_parts else ""

    # ── Абзац 3: Простои, тренд, лучший/худший месяц ──
    para3_parts: list[str] = []

    # Простои
    sd_total = analysis.get("shutdown_min_total")
    sd_days = analysis.get("shutdown_days_count") or 0
    if sd_total is not None:
        sd_total = float(sd_total)
        if sd_total > 0:
            para3_parts.append(T["sd_some"].format(
                **{"min": f"{sd_total:.0f}", "h": f"{sd_total / 60:.1f}", "days": sd_days}))
        else:
            para3_parts.append(T["sd_none"])

    # Тренд Q
    qt = analysis.get("q_trend") or {}
    slope = qt.get("slope_per_day")
    if slope is not None:
        if abs(slope) < 0.05:
            para3_parts.append(T["tr_flat"])
        elif slope > 0:
            para3_parts.append(T["tr_up"])
        else:
            para3_parts.append(T["tr_down"])

    # Лучший/худший месяц
    if months and len(months) >= 2:
        with_q = [m for m in months if m.get("mean_q_total") is not None]
        if len(with_q) >= 2:
            best = max(with_q, key=lambda m: m["mean_q_total"])
            worst = min(with_q, key=lambda m: m["mean_q_total"])
            if best is not worst:
                para3_parts.append(T["best_worst"].format(
                    best_m=_month_label(best["month_label"], lang),
                    best_v=f"{best['mean_q_total']:.1f}",
                    worst_m=_month_label(worst["month_label"], lang),
                    worst_v=f"{worst['mean_q_total']:.1f}"))

    para3 = " ".join(para3_parts) if para3_parts else ""

    # Собираем абзацы через двойной перевод строки (для LaTeX/HTML)
    paragraphs = [p for p in [para1, para2, para3] if p]
    return "\n\n".join(paragraphs)


def chapter_intro_text(well_number: str | int, lang: str = "ru") -> str:
    """Вступительный текст к разделу «Анализ исходных данных» (раздел 2).

    Генерируется автоматически, если пользователь не создал свой chapter_intro.
    lang='ru' (умолчание) — текст прежний, байт в байт.
    """
    if lang == "en":
        return (
            f"This section presents the analysis of well No.{well_number} performance "
            f"based on the daily reports of JV Uz-Kor Gas Chemical LLC. The dynamics of "
            f"the main operating indicators, the characteristic operating ranges of the "
            f"well, their rates of change and regime stability were assessed. The results "
            f"are used to record the initial operating parameters of the well and for the "
            f"subsequent comparative analysis."
        )
    return (
        f"В разделе представлен анализ работы скважины №{well_number} по данным "
        f"суточных сводок СП ООО «Uz-Kor Gas Chemical». Проведена оценка динамики "
        f"основных эксплуатационных показателей, характерных диапазонов работы "
        f"скважины, темпов их изменения и устойчивости режима. Полученные результаты "
        f"используются для фиксации исходных параметров работы скважины и "
        f"последующего сравнительного анализа."
    )


def well_chart_payload(df: pd.DataFrame) -> dict[str, Any]:
    """Готовый payload для построения Plotly-графиков на фронтенде."""
    if df.empty:
        return {
            "dates": [], "p_wellhead": [], "p_annular": [], "p_flowline": [],
            "p_static": [], "q_gas_total": [], "q_gas_working": [],
            "shutdown_min": [], "dp": [],
        }
    dates = [d.date().isoformat() if isinstance(d, pd.Timestamp) else str(d)
             for d in df["date"]]

    def _col(name: str) -> list[float | None]:
        if name not in df.columns:
            return [None] * len(df)
        return [_fmt_float(v) for v in df[name].to_list()]

    dp = (df["p_wellhead"] - df["p_flowline"]) if (
        "p_wellhead" in df.columns and "p_flowline" in df.columns
    ) else pd.Series([None] * len(df))
    return {
        "dates":         dates,
        "p_wellhead":    _col("p_wellhead"),
        "p_annular":     _col("p_annular"),
        "p_flowline":    _col("p_flowline"),
        "p_static":      _col("p_static"),
        "q_gas_total":   _col("q_gas_total"),
        "q_gas_working": _col("q_gas_working"),
        "shutdown_min":  _col("shutdown_min"),
        "dp":            [_fmt_float(v) for v in dp.to_list()],
    }


# ─────────────────────────── Chapter-preview ───────────────────────────
#
# Возвращает структурированное JSON-описание блоков главы для правой
# панели «live-превью» (НЕ LaTeX/PDF, только данные).
#
# Контракт выхода:
#   {
#     "ok": True,
#     "well_id": int,
#     "blocks": [
#       {
#         "block_id": int,
#         "kind": str,
#         "title": str,
#         "sort_order": int,
#         "in_report": bool,
#         "is_corrupted": bool,       — True если data_snapshot отсутствует
#                                       или не прошёл минимальную валидацию
#         "warnings": [str, ...],     — непустой только при is_corrupted=True
#         "summary": {                — краткое текстовое описание для правой
#                                       панели (не данные для рендера графика)
#           "date_from": str | None,
#           "date_to": str | None,
#           "n_points": int | None,
#           "n_segments": int | None, — для kind=segment_analysis
#           "score": float | None,    — для kind=criteria_rose
#           "text": str | None,       — для kind=chapter_intro
#         }
#       }, ...
#     ],
#     "total": int,
#     "in_report_count": int,
#     "corrupted_count": int,
#   }
#
# ГАРАНТИЯ: эта функция не делает INSERT/UPDATE/DELETE — только SELECT.
# Проверяется тестом test_no_db_writes_from_preview.

_SNAPSHOT_REQUIRED_KEY = "_v"  # любой корректный snapshot должен иметь _v


def _validate_snapshot(snap: Any) -> tuple[bool, list[str]]:
    """Проверяет минимальную корректность data_snapshot.

    Возвращает (is_ok: bool, warnings: list[str]).
    Не бросает исключений — некорректный snapshot = corrupted, не ошибка.
    """
    if snap is None:
        return False, ["data_snapshot отсутствует — блок не заполнен данными"]
    if not isinstance(snap, dict):
        return False, ["data_snapshot не является объектом (ожидается dict)"]
    if _SNAPSHOT_REQUIRED_KEY not in snap:
        return False, [
            f"data_snapshot не содержит ключ '{_SNAPSHOT_REQUIRED_KEY}' — "
            "структура несовместима с текущей версией"
        ]
    return True, []


def _extract_block_summary(kind: str, params: Any, snap: Any) -> dict[str, Any]:
    """Извлекает краткое текстовое summary из params / snap для правой панели.

    Не бросает исключений.
    """
    summary: dict[str, Any] = {
        "date_from": None,
        "date_to": None,
        "n_points": None,
        "n_segments": None,
        "score": None,
        "text": None,
    }
    # params может быть dict или None
    p = params if isinstance(params, dict) else {}
    s = snap if isinstance(snap, dict) else {}

    # date_from / date_to: сначала из snap, потом из params
    for field in ("date_from", "date_to"):
        summary[field] = s.get(field) or p.get(field)

    # kind-специфичные поля
    if kind == "chapter_intro":
        summary["text"] = p.get("text") or s.get("text")
    elif kind == "segment_analysis":
        segs = s.get("segments_extended") or []
        summary["n_points"] = s.get("n_points")
        summary["n_segments"] = len(segs) if isinstance(segs, list) else None
    elif kind == "criteria_rose":
        summary["score"] = s.get("score")
        summary["n_points"] = s.get("n_points")
    else:
        # baseline / period_analysis / comparison / observation_analysis / etc.
        summary["n_points"] = s.get("n_points") or s.get("days")

    return summary


def build_chapter_preview(
    db: Session,
    well_id: int,
    kinds: list[str] | None = None,
) -> dict[str, Any]:
    """Построить JSON-превью главы для правой панели.

    Читает customer_report_block для well_id (отсортировано по
    sort_order, created_at). Для каждого блока:
      • валидирует data_snapshot (есть / корректный формат → is_corrupted=False)
      • извлекает краткое summary
      • возвращает is_corrupted + warnings при проблемах

    Args:
        db: SQLAlchemy session
        well_id: id скважины
        kinds: опциональный фильтр по kind. None → все блоки скважины
               (поведение по умолчанию, обратно совместимо). Список →
               только блоки с kind из списка (для разделения по главам).

    НЕ делает ни одной записи в БД.
    Thread-safe: только SELECT, никаких мутаций.
    """
    sql = """
        SELECT id, well_id, kind, title, params, data_snapshot, comment,
               in_report, sort_order, created_at, updated_at
        FROM customer_report_block
        WHERE well_id = :wid
    """
    bind: dict[str, Any] = {"wid": well_id}
    if kinds:
        # = ANY(:kinds) с list — IN :param с tuple не работает в text()
        sql += " AND kind = ANY(:kinds)"
        bind["kinds"] = list(kinds)
    sql += " ORDER BY sort_order, created_at"
    rows = db.execute(text(sql), bind).mappings().fetchall()

    blocks_out: list[dict[str, Any]] = []
    corrupted_count = 0
    in_report_count = 0

    for row in rows:
        # Используем .get() напрямую по ключу — безопасно и для ORM Row,
        # и для мок-объектов в тестах (не зависим от dict(row)).
        kind = row.get("kind") or ""
        snap = row.get("data_snapshot")
        params_val = row.get("params")
        in_report_flag = bool(row.get("in_report", True))

        if in_report_flag:
            in_report_count += 1

        is_ok, warnings = _validate_snapshot(snap)
        is_corrupted = not is_ok
        if is_corrupted:
            corrupted_count += 1

        summary = _extract_block_summary(kind, params_val, snap)

        blocks_out.append({
            "block_id":   int(row["id"]),
            "kind":       kind,
            "title":      row.get("title") or "",
            "sort_order": int(row.get("sort_order") or 0),
            "in_report":  in_report_flag,
            "is_corrupted": is_corrupted,
            "warnings":   warnings,
            "summary":    summary,
        })

    return {
        "ok": True,
        "well_id": well_id,
        "blocks": blocks_out,
        "total": len(blocks_out),
        "in_report_count": in_report_count,
        "corrupted_count": corrupted_count,
    }
