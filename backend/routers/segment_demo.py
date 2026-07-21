"""Роутер для тестирования сегментного анализа временных рядов.

Демо-страница позволяет визуально работать с модулем анализа:
- Выбор скважины и периода
- Запуск анализа давления и дебита (данные с LoRa датчиков)
- Интерактивные графики Plotly
- Настройка порогов

Эндпоинты:
    GET  /segment-demo               — HTML-страница демо
    POST /api/segment-demo/analyze   — запуск анализа
    GET  /api/segment-demo/wells     — список скважин с данными давления
"""
from __future__ import annotations

import logging
import time as time_module
from datetime import date, datetime, timedelta
from typing import Optional, List

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import text

from backend.db import SessionLocal, engine as pg_engine
from backend.deps import get_current_user
from backend.models.segment_override import SegmentOverride
from backend.services.timeseries_analyzer import (
    AnalyzerConfig,
    analyze_timeseries,
    SEGMENT_TYPE_LABELS,
    SEGMENT_TYPE_COLORS,
    format_segment_description,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/segment-demo", tags=["segment-demo"])
pages_router = APIRouter(tags=["segment-demo-pages"])

templates = Jinja2Templates(directory="backend/templates")

# Вторичные ряды сегмента (давления/простой) — для расчёта secondary_means.
_SECONDARY_COLS = ["p_tube_mean", "p_line_mean", "dp_mean", "downtime_min"]


def _enrich_segment_dict(d: dict, primary_series: str = "flow_rate") -> dict:
    """ЕДИНАЯ точка обогащения сегмента: маппит secondary_means → top-level поля
    (mean_p_wellhead/mean_p_flowline/mean_dp/working_pct/mean_shutdown).

    Каждый эндпоинт, порождающий сегменты (/analyze, page-render, manual-cp,
    recalc-segment), обязан прогонять сегмент через этот хелпер — чтобы сегмент
    ВСЕГДА был полным в источнике, а снапшот/рендер только подставляли (без досчётов).
    """
    sm = d.get("secondary_means") or {}
    d["mean_p_flowline"] = sm.get("p_line_mean")
    d["mean_p_wellhead"] = sm.get("p_tube_mean")
    # Если primary=dp — mean_dp = основное значение сегмента; иначе из secondary.
    d["mean_dp"] = d.get("mean_value") if primary_series == "dp" else sm.get("dp_mean")
    downtime = sm.get("downtime_min")
    if downtime is not None:
        d["mean_shutdown"] = downtime
        d["working_pct"] = max(0, (1440 - downtime) / 1440 * 100)
    return d
templates.env.globals["time"] = lambda: int(time_module.time())


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════
#  Pydantic schemas
# ═══════════════════════════════════════════════════════════════════════

class AnalyzeRequest(BaseModel):
    """Запрос на анализ временного ряда."""
    well_id: int                  # ID скважины из таблицы wells
    date_from: str                # YYYY-MM-DD
    date_to: str                  # YYYY-MM-DD
    primary_series: str = "flow_rate"  # какой ряд анализировать
    # Опциональные настройки порогов
    changepoint_threshold_pct: Optional[float] = None
    min_segment_days: Optional[int] = None
    change_notable_pct: Optional[float] = None
    max_n_segments: Optional[int] = None  # макс. сегментов (0 = без ограничения)
    # Baseline из наблюдения для Quality Score (шаг 3 wizard)
    baseline: Optional[dict] = None  # {dp_median, q_median, ...}


class AnalyzeResponse(BaseModel):
    """Ответ с результатом анализа."""
    ok: bool
    well_id: int
    well_number: str
    date_from: str
    date_to: str
    n_points: int
    primary_series: str

    # Результаты анализа
    changepoints: List[int]
    segments: List[dict]
    anomaly_clusters: List[dict]

    # Данные для графиков
    chart_data: dict

    # Метки и цвета
    type_labels: dict
    type_colors: dict

    # Описания сегментов
    descriptions: List[str]

    # Использованная конфигурация
    config_used: dict

    # Extended metrics (segment_v2)
    extended_metrics: Optional[dict] = None


# ═══════════════════════════════════════════════════════════════════════
#  HTML-страница
# ═══════════════════════════════════════════════════════════════════════

def _fetch_wells_sync():
    """Синхронная загрузка списка скважин."""
    query = text("""
        SELECT w.id, w.number, w.name,
               MIN(pr.measured_at)::date as date_min,
               MAX(pr.measured_at)::date as date_max,
               COUNT(DISTINCT pr.measured_at::date) as n_days
        FROM wells w
        INNER JOIN pressure_raw pr ON pr.well_id = w.id
        WHERE pr.measured_at IS NOT NULL
        GROUP BY w.id, w.number, w.name
        HAVING COUNT(*) > 100
        ORDER BY w.number
    """)
    with pg_engine.connect() as conn:
        rows = conn.execute(query).fetchall()
    return [
        {"id": r[0], "number": r[1], "name": r[2] or "",
         "date_min": str(r[3]) if r[3] else None,
         "date_max": str(r[4]) if r[4] else None,
         "n_days": r[5] or 0}
        for r in rows
    ]


def _parse_date_flexible(date_str: str) -> date:
    """Парсинг даты в различных форматах: YYYY-MM-DD, YYYY-MM-DDTHH:MM, YYYY-MM-DD HH:MM."""
    if not date_str:
        raise ValueError("Пустая дата")
    # Убираем время (после T или пробела)
    date_part = date_str.split('T')[0].split(' ')[0].strip()
    return datetime.strptime(date_part, "%Y-%m-%d").date()


@pages_router.get("/segment-analysis", response_class=HTMLResponse)
def segment_analysis_page(
    request: Request,
    well_id: int,
    date_from: str,
    date_to: str,
    series: str = "flow_rate",
    sensitivity: int = 5,
    max_segments: int = 0,
):
    """Страница результатов анализа — всё рендерится на сервере."""
    from backend.services.flow_rate.full_pipeline import compute_full_flow
    from backend.services.flow_rate.data_access import get_well_info

    try:
        # Парсинг дат (поддержка разных форматов)
        try:
            d_from = _parse_date_flexible(date_from)
            d_to = _parse_date_flexible(date_to)
        except Exception as e:
            log.error(f"Date parse error: date_from={date_from!r}, date_to={date_to!r}, error={e}")
            return HTMLResponse(f"<h1>Ошибка формата даты: {e}</h1><p>date_from={date_from}, date_to={date_to}</p>", status_code=400)

        # Информация о скважине
        well_info = get_well_info(well_id)
        if not well_info:
            return HTMLResponse(f"<h1>Скважина {well_id} не найдена</h1>", status_code=404)

        well_number = str(well_info.get("number", well_id))

        # UTC времена для запроса
        d_from_dt = datetime.combine(d_from, datetime.min.time())
        d_to_dt = datetime.combine(d_to, datetime.min.time())
        utc_start = (d_from_dt - timedelta(hours=5)).isoformat()
        utc_end = (d_to_dt + timedelta(days=1) - timedelta(hours=5)).isoformat()

        try:
            full = compute_full_flow(well_id=well_id, dt_start=utc_start, dt_end=utc_end, smooth=True)
            df_raw = full["df"]
        except Exception as e:
            log.exception(f"compute_full_flow error for well {well_id}")
            return HTMLResponse(f"<h1>Ошибка загрузки данных: {e}</h1>", status_code=500)

        if df_raw.empty:
            return HTMLResponse(f"<h1>Нет данных за период {date_from} — {date_to}</h1>", status_code=404)

        # Агрегация в часовые
        df_daily = _aggregate_to_hourly(df_raw)

        # Маппинг
        col_map = {"flow_rate": "flow_rate_mean", "p_tube": "p_tube_mean", "p_line": "p_line_mean", "dp": "dp_mean"}
        series_labels = {"flow_rate": "Q дебит (тыс.м³/сут)", "p_tube": "P устьевое (кгс/см²)", "p_line": "P линии (кгс/см²)", "dp": "ΔP (кгс/см²)"}

        primary_col = col_map.get(series, series)
        series_label = series_labels.get(series, series)

        # Анализ с учётом чувствительности и ограничением сегментов
        config = AnalyzerConfig(sensitivity=max(1, min(10, sensitivity)))
        config = config.apply_sensitivity()
        if max_segments > 0:
            config.max_n_segments = max_segments

        # Вторичные ряды для расчёта secondary_means (P_шлейф, P_устье, ΔP, простой)
        secondary_cols = []
        for col in ["flow_rate_mean", "p_tube_mean", "p_line_mean", "dp_mean", "downtime_min"]:
            if col in df_daily.columns and col != primary_col:
                secondary_cols.append(col)

        result = analyze_timeseries(
            df=df_daily,
            primary_column=primary_col,
            date_column="date",
            config=config,
            secondary_columns=secondary_cols,
        )

        if not result.ok:
            return HTMLResponse("<h1>Ошибка анализа</h1>", status_code=500)

        # Обогащаем сегменты (secondary_means → top-level) единым хелпером.
        segments_enriched = [_enrich_segment_dict(s.to_dict(), series) for s in result.segments]

        # Описания
        unit_map = {"flow_rate": "тыс.м³/сут", "p_tube": "кгс/см²", "p_line": "кгс/см²", "dp": "кгс/см²"}
        descriptions = [format_segment_description(seg, unit_map.get(series, "")) for seg in result.segments]

        # Extended metrics (segment_v2)
        extended_metrics = None
        try:
            from backend.services.segment_analysis_module import compute_extended_metrics
            import pandas as pd
            dates_list = result.dates or []
            mapped_segments = []
            for seg in segments_enriched:
                start_idx = seg.get("start_idx", 0)
                end_idx = seg.get("end_idx", 0)
                start_date = dates_list[start_idx] if start_idx < len(dates_list) else None
                end_date = dates_list[end_idx - 1] if 0 < end_idx <= len(dates_list) else None
                # Вычисляем длительность в ЧАСАХ из дат (данные почасовые)
                try:
                    if start_date and end_date:
                        delta = pd.Timestamp(end_date) - pd.Timestamp(start_date)
                        hours_val = max(1, delta.total_seconds() / 3600.0)
                    else:
                        hours_val = 1.0
                except Exception:
                    hours_val = 1.0
                mapped_segments.append({
                    "slope_total": seg.get("slope"),
                    "mean_q_total": seg.get("mean_value"),
                    "type": seg.get("segment_type", "unknown"),
                    "hours": hours_val,
                    "start_date": start_date,
                    "end_date": end_date,
                    "mean_dp": seg.get("mean_dp"),
                    "mean_p_wellhead": seg.get("mean_p_wellhead"),
                    "mean_p_flowline": seg.get("mean_p_flowline"),
                    "working_pct": seg.get("working_pct"),
                    "mean_shutdown": seg.get("mean_shutdown"),
                })
            extended_metrics = compute_extended_metrics(
                segments=mapped_segments,
                df=df_daily,
                well=well_number,
                d_from=d_from_dt.date() if hasattr(d_from_dt, 'date') else d_from_dt,
                d_to=d_to_dt.date() if hasattr(d_to_dt, 'date') else d_to_dt,
            )
        except Exception as ext_err:
            log.warning("compute_extended_metrics for page failed: %s", ext_err)
            extended_metrics = None

        return templates.TemplateResponse("segment_result.html", {
            "request": request,
            "well_id": well_id,
            "well_number": well_number,
            "date_from": date_from,
            "date_to": date_to,
            "series": series,
            "series_label": series_label,
            "n_points": result.n_points,
            "changepoints": result.changepoints,
            "segments": segments_enriched,
            "descriptions": descriptions,
            "type_labels": SEGMENT_TYPE_LABELS,
            "type_colors": SEGMENT_TYPE_COLORS,
            "chart_data": {
                "dates": result.dates,
                "primary": {"name": series_label, "values": result.values},
                # Поточечные вторичные ряды (P_шл, P_уст, ΔP, простой) — чтобы
                # снимок нёс их в chart_data и описания считали ΔP «с→до».
                "secondary": {
                    col: {"name": col, "values": vals}
                    for col, vals in (result.secondary_values or {}).items()
                },
            },
            "sensitivity": sensitivity,
            "max_segments": max_segments,
            "extended_metrics": extended_metrics,
        })

    except Exception as e:
        log.exception(f"segment_analysis_page error: well_id={well_id}, date_from={date_from}, date_to={date_to}")
        return HTMLResponse(f"<h1>Внутренняя ошибка</h1><pre>{e}</pre>", status_code=500)


@pages_router.get("/segment-demo", response_class=HTMLResponse)
def segment_demo_page(
    request: Request,
    well_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Демо-страница сегментного анализа (без авторизации для теста)."""
    import json
    # Загружаем скважины на сервере, передаём в шаблон
    wells = _fetch_wells_sync()
    return templates.TemplateResponse(
        "segment_demo.html",
        {
            "request": request,
            "well_id": well_id or "",
            "date_from": date_from or "",
            "date_to": date_to or "",
            "username": "test",
            "wells_json": json.dumps(wells),
        },
    )


# ═══════════════════════════════════════════════════════════════════════
#  API endpoints
# ═══════════════════════════════════════════════════════════════════════

@router.get("/ping")
def api_ping():
    """Простой тест - без БД."""
    return {"ok": True, "msg": "pong", "time": datetime.now().isoformat()}


@router.get("/wells")
async def api_wells():
    """Список скважин с данными давления (LoRa датчиков)."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    def fetch_wells():
        query = text("""
            SELECT
                w.id,
                w.number,
                w.name,
                MIN(pr.measured_at)::date as date_min,
                MAX(pr.measured_at)::date as date_max,
                COUNT(DISTINCT pr.measured_at::date) as n_days
            FROM wells w
            INNER JOIN pressure_raw pr ON pr.well_id = w.id
            WHERE pr.measured_at IS NOT NULL
            GROUP BY w.id, w.number, w.name
            HAVING COUNT(*) > 100
            ORDER BY w.number
        """)
        with pg_engine.connect() as conn:
            result = conn.execute(query)
            return result.fetchall()

    try:
        loop = asyncio.get_event_loop()
        with ThreadPoolExecutor() as pool:
            rows = await loop.run_in_executor(pool, fetch_wells)

        wells_list = []
        for row in rows:
            wells_list.append({
                "id": row[0],
                "number": row[1],
                "name": row[2] or "",
                "date_min": str(row[3]) if row[3] else None,
                "date_max": str(row[4]) if row[4] else None,
                "n_days": row[5] or 0,
            })

        return {"ok": True, "wells": wells_list}

    except Exception as e:
        log.exception("wells error")
        return {"ok": False, "error": str(e), "wells": []}


@router.post("/analyze", response_model=AnalyzeResponse)
def api_analyze(
    req: AnalyzeRequest,
    db: Session = Depends(get_db),
):
    """Запуск сегментного анализа на данных скважины (давление + дебит)."""
    try:
        from backend.services.flow_rate.full_pipeline import compute_full_flow
        from backend.services.flow_rate.data_access import get_well_info

        # Парсинг дат (могут приходить как "2026-02-17" или "2026-02-17T00:00")
        d_from = datetime.fromisoformat(req.date_from.split('T')[0])
        d_to = datetime.fromisoformat(req.date_to.split('T')[0])

        # UTC времена для запроса
        utc_start = (d_from - timedelta(hours=5)).isoformat()
        utc_end = (d_to + timedelta(days=1) - timedelta(hours=5)).isoformat()

        # Информация о скважине
        well_info = get_well_info(req.well_id)
        if not well_info:
            raise HTTPException(
                status_code=404,
                detail=f"Скважина с ID {req.well_id} не найдена"
            )
        well_number = str(well_info.get("number", req.well_id))

        # Получаем данные через полный pipeline (как страница адаптации)
        try:
            full = compute_full_flow(
                well_id=req.well_id,
                dt_start=utc_start,
                dt_end=utc_end,
                smooth=True,
            )
        except ValueError as e:
            raise HTTPException(
                status_code=404,
                detail=str(e)
            )

        df_raw = full["df"]  # поминутные данные

        if df_raw.empty:
            raise HTTPException(
                status_code=404,
                detail=f"Нет данных для скважины {well_number} за период {req.date_from} — {req.date_to}"
            )

        # Агрегируем поминутные данные в дневные
        df_daily = _aggregate_to_hourly(df_raw)

        if df_daily.empty:
            raise HTTPException(
                status_code=404,
                detail=f"Нет дневных данных для анализа"
            )

        # Конфигурация анализа
        config = AnalyzerConfig()
        if req.changepoint_threshold_pct is not None:
            config.changepoint_threshold_pct = req.changepoint_threshold_pct
        if req.min_segment_days is not None:
            config.min_segment_days = req.min_segment_days
        if req.change_notable_pct is not None:
            config.change_notable_pct = req.change_notable_pct
        if req.max_n_segments is not None:
            config.max_n_segments = req.max_n_segments

        # Маппинг колонок для анализа
        col_map = {
            "flow_rate": "flow_rate_mean",
            "p_tube": "p_tube_mean",
            "p_line": "p_line_mean",
            "dp": "dp_mean",
            "downtime_min": "downtime_min",
        }

        primary_col = col_map.get(req.primary_series, req.primary_series)
        if primary_col not in df_daily.columns:
            raise HTTPException(
                status_code=400,
                detail=f"Колонка {req.primary_series} не найдена в данных"
            )

        # Вторичные ряды для визуализации
        secondary_cols = []
        for col in ["flow_rate_mean", "p_tube_mean", "p_line_mean", "dp_mean", "downtime_min"]:
            if col in df_daily.columns and col != primary_col:
                secondary_cols.append(col)

        # Колонка для детекции аномалий (простои)
        anomaly_col = "downtime_min" if "downtime_min" in df_daily.columns else None

        # Запуск анализа
        result = analyze_timeseries(
            df=df_daily,
            primary_column=primary_col,
            date_column="date",
            config=config,
            secondary_columns=secondary_cols,
            anomaly_column=anomaly_col,
        )

        if not result.ok:
            raise HTTPException(status_code=500, detail="Ошибка анализа данных")

        # Формирование данных для графиков
        chart_data = {
            "dates": result.dates,
            "primary": {
                "name": req.primary_series,
                "values": result.values,
            },
            "secondary": {},
        }

        # Маппинг имён для отображения
        display_names = {
            "flow_rate_mean": "Q (тыс.м³/сут)",
            "p_tube_mean": "P устьевое (кгс/см²)",
            "p_line_mean": "P линии (кгс/см²)",
            "dp_mean": "ΔP (кгс/см²)",
            "downtime_min": "Простой (мин/сут)",
        }

        for col, values in result.secondary_values.items():
            chart_data["secondary"][col] = {
                "name": display_names.get(col, col),
                "values": values,
            }

        # Формирование описаний
        unit_map = {
            "flow_rate": "тыс.м³/сут",
            "p_tube": "кгс/см²",
            "p_line": "кгс/см²",
            "dp": "кгс/см²",
            "downtime_min": "мин/сут",
        }
        unit = unit_map.get(req.primary_series, "")
        descriptions = [
            format_segment_description(seg, unit)
            for seg in result.segments
        ]

        # Обогащаем сегменты (secondary_means → top-level) единым хелпером.
        segments_enriched = [_enrich_segment_dict(s.to_dict(), req.primary_series) for s in result.segments]

        # Extended metrics (segment_v2) — маппинг полей segment_demo → segment_analysis
        extended_metrics = None
        try:
            from backend.services.segment_analysis_module import compute_extended_metrics
            # Маппинг: segment_demo использует slope/mean_value/segment_type,
            # segment_analysis ожидает slope_total/mean_q_total/type
            dates_list = result.dates or []
            mapped_segments = []
            for seg in segments_enriched:
                start_idx = seg.get("start_idx", 0)
                end_idx = seg.get("end_idx", 0)
                mapped_segments.append({
                    "slope_total": seg.get("slope"),
                    "mean_q_total": seg.get("mean_value"),
                    "type": seg.get("segment_type", "unknown"),
                    "days": end_idx - start_idx,
                    "start_date": dates_list[start_idx] if start_idx < len(dates_list) else None,
                    "end_date": dates_list[end_idx - 1] if 0 < end_idx <= len(dates_list) else None,
                    "mean_dp": seg.get("mean_dp"),
                    "mean_p_wellhead": seg.get("mean_p_wellhead"),
                    "mean_p_flowline": seg.get("mean_p_flowline"),
                    "working_pct": seg.get("working_pct"),
                    "mean_shutdown": seg.get("mean_shutdown"),
                })
            extended_metrics = compute_extended_metrics(
                segments=mapped_segments,
                df=df_daily,
                well=well_number,
                d_from=d_from.date() if hasattr(d_from, 'date') else d_from,
                d_to=d_to.date() if hasattr(d_to, 'date') else d_to,
                baseline=req.baseline,  # для Quality Score
            )
            # DEBUG: проверка что extended_metrics вычислены
            if extended_metrics and extended_metrics.get("period_summary"):
                ps = extended_metrics["period_summary"]
                log.info("extended_metrics OK: stability_score=%s, recovery_index=%s",
                         ps.get("stability_score"), ps.get("recovery_index"))
            else:
                log.warning("extended_metrics computed but period_summary is empty: %s", extended_metrics)
        except Exception as ext_err:
            log.warning("compute_extended_metrics failed: %s", ext_err, exc_info=True)
            extended_metrics = None

        return AnalyzeResponse(
            ok=True,
            well_id=req.well_id,
            well_number=well_number,
            date_from=req.date_from,
            date_to=req.date_to,
            n_points=result.n_points,
            primary_series=req.primary_series,
            changepoints=result.changepoints,
            segments=segments_enriched,
            anomaly_clusters=[c.to_dict() for c in result.anomaly_clusters],
            chart_data=chart_data,
            type_labels=SEGMENT_TYPE_LABELS,
            type_colors=SEGMENT_TYPE_COLORS,
            descriptions=descriptions,
            config_used=result.config_used,
            extended_metrics=extended_metrics,
        )

    except HTTPException:
        raise
    except Exception as e:
        log.exception("analyze error")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/series-options")
def api_series_options():
    """Список доступных временных рядов для анализа."""
    return {
        "ok": True,
        "options": [
            {"value": "flow_rate", "label": "Q дебит (тыс.м³/сут)"},
            {"value": "p_tube", "label": "P устьевое (кгс/см²)"},
            {"value": "p_line", "label": "P линии (кгс/см²)"},
            {"value": "dp", "label": "ΔP (кгс/см²)"},
            {"value": "downtime_min", "label": "Простой (мин/сут)"},
        ]
    }


# ═══════════════════════════════════════════════════════════════════════
#  Helpers
# ═══════════════════════════════════════════════════════════════════════

def _aggregate_to_hourly(df: pd.DataFrame) -> pd.DataFrame:
    """
    Агрегация поминутных данных в ЧАСОВЫЕ.

    50 дней × 24 часа = 1200 точек (достаточно для детального анализа).
    """
    if df.empty:
        return pd.DataFrame()

    df = df.copy()

    # Вычисляем ΔP если не вычислено
    if "dp" not in df.columns and "p_tube" in df.columns and "p_line" in df.columns:
        df["dp"] = df["p_tube"] - df["p_line"]

    # Группируем по часу
    df["_hour"] = df.index.floor("h")
    groups = df.groupby("_hour")

    records = []
    for hour_ts, group in groups:
        n_points = len(group)

        flow_vals = group["flow_rate"].dropna() if "flow_rate" in group.columns else pd.Series()
        p_tube_vals = group["p_tube"].dropna() if "p_tube" in group.columns else pd.Series()
        p_line_vals = group["p_line"].dropna() if "p_line" in group.columns else pd.Series()
        dp_vals = group["dp"].dropna() if "dp" in group.columns else pd.Series()

        # Простой
        downtime_min = 0
        if "flow_rate" in group.columns:
            downtime_mask = (group["flow_rate"].isna()) | (group["flow_rate"] <= 0)
            downtime_min = int(downtime_mask.sum())

        records.append({
            "date": hour_ts.strftime("%Y-%m-%d %H:%M"),
            "flow_rate_mean": float(flow_vals.mean()) if len(flow_vals) > 0 else 0.0,
            "p_tube_mean": float(p_tube_vals.mean()) if len(p_tube_vals) > 0 else None,
            "p_line_mean": float(p_line_vals.mean()) if len(p_line_vals) > 0 else None,
            "dp_mean": float(dp_vals.mean()) if len(dp_vals) > 0 else None,
            "downtime_min": downtime_min,
            "n_points": n_points,
        })

    return pd.DataFrame(records)


def _aggregate_to_daily(df: pd.DataFrame) -> pd.DataFrame:
    """
    Агрегация поминутных данных в дневные (для совместимости).
    """
    if df.empty:
        return pd.DataFrame()

    df = df.copy()
    df["_date"] = df.index.date

    if "dp" not in df.columns and "p_tube" in df.columns and "p_line" in df.columns:
        df["dp"] = df["p_tube"] - df["p_line"]

    groups = df.groupby("_date")
    daily_records = []

    for day, group in groups:
        n_points = len(group)
        flow_vals = group["flow_rate"].dropna() if "flow_rate" in group.columns else pd.Series()
        p_tube_vals = group["p_tube"].dropna() if "p_tube" in group.columns else pd.Series()
        p_line_vals = group["p_line"].dropna() if "p_line" in group.columns else pd.Series()
        dp_vals = group["dp"].dropna() if "dp" in group.columns else pd.Series()

        downtime_min = 0
        if "flow_rate" in group.columns:
            downtime_mask = (group["flow_rate"].isna()) | (group["flow_rate"] <= 0)
            downtime_min = int(downtime_mask.sum())

        daily_records.append({
            "date": str(day),
            "flow_rate_mean": float(flow_vals.mean()) if len(flow_vals) > 0 else 0.0,
            "p_tube_mean": float(p_tube_vals.mean()) if len(p_tube_vals) > 0 else None,
            "p_line_mean": float(p_line_vals.mean()) if len(p_line_vals) > 0 else None,
            "dp_mean": float(dp_vals.mean()) if len(dp_vals) > 0 else None,
            "downtime_min": downtime_min,
            "n_points": n_points,
        })

    return pd.DataFrame(daily_records)


# ═══════════════════════════════════════════════════════════════════════
#  API для ручных корректировок
# ═══════════════════════════════════════════════════════════════════════

class ManualCPRequest(BaseModel):
    """Запрос на добавление/удаление точки перелома."""
    well_id: int
    date_from: str
    date_to: str
    series: str = "flow_rate"
    sensitivity: int = 5
    # Текущие CP (чтобы добавить/удалить)
    changepoints: List[int]
    # Действие: add или remove
    action: str  # "add" | "remove"
    # Индекс для добавления или удаления
    index: int


class RecalcSegmentRequest(BaseModel):
    """Запрос на пересчёт сегмента с параметрами."""
    well_id: int
    date_from: str
    date_to: str
    series: str = "flow_rate"
    # Границы сегмента
    start_idx: int
    end_idx: int
    # Отступы для тренда
    trim_left: int = 0
    trim_right: int = 0
    # Исключённые области [(start, end), ...]
    exclude_ranges: List[List[int]] = []


class UpdateCommentRequest(BaseModel):
    """Запрос на обновление комментария."""
    segment_num: int
    comment: str


@router.post("/manual-cp")
def api_manual_changepoint(req: ManualCPRequest):
    """Добавить или удалить точку перелома вручную."""
    try:
        new_cps = list(req.changepoints)

        if req.action == "add":
            if req.index not in new_cps:
                new_cps.append(req.index)
                new_cps.sort()
        elif req.action == "remove":
            if req.index in new_cps:
                new_cps.remove(req.index)

        # Пересчитываем сегменты с новыми CP
        from backend.services.flow_rate.full_pipeline import compute_full_flow
        from backend.services.flow_rate.data_access import get_well_info

        d_from = datetime.fromisoformat(req.date_from.split('T')[0])
        d_to = datetime.fromisoformat(req.date_to.split('T')[0])
        utc_start = (d_from - timedelta(hours=5)).isoformat()
        utc_end = (d_to + timedelta(days=1) - timedelta(hours=5)).isoformat()

        full = compute_full_flow(well_id=req.well_id, dt_start=utc_start, dt_end=utc_end, smooth=True)
        df_raw = full["df"]
        df_hourly = _aggregate_to_hourly(df_raw)

        col_map = {"flow_rate": "flow_rate_mean", "p_tube": "p_tube_mean", "p_line": "p_line_mean", "dp": "dp_mean"}
        primary_col = col_map.get(req.series, req.series)

        series = df_hourly[primary_col].values.astype(float)
        dates = df_hourly["date"].astype(str).tolist()

        from backend.services.timeseries_analyzer import compute_segments, AnalyzerConfig

        # Вторичные ряды (давления/простой) → secondary_means сегмента. Без них
        # пересобранные сегменты уходили без давлений (баг «таблица пустая после правки»).
        secondary_series = {
            col: df_hourly[col].values.astype(float)
            for col in _SECONDARY_COLS
            if col in df_hourly.columns and col != primary_col
        }

        config = AnalyzerConfig(sensitivity=req.sensitivity).apply_sensitivity()
        segments = compute_segments(series, new_cps, config, dates=dates,
                                    secondary_series=secondary_series)

        segments_enriched = [_enrich_segment_dict(s.to_dict(), req.series) for s in segments]

        # ═══ Пересчёт extended_metrics на основе НОВЫХ сегментов ═══
        extended_metrics = None
        try:
            from backend.services.segment_analysis_module import compute_extended_metrics
            well_info = get_well_info(req.well_id)
            well_number = str(well_info.get("number", req.well_id)) if well_info else str(req.well_id)

            mapped_segments = []
            for seg in segments_enriched:
                start_idx = seg.get("start_idx", 0)
                end_idx = seg.get("end_idx", 0)
                start_date = dates[start_idx] if start_idx < len(dates) else None
                end_date = dates[end_idx - 1] if 0 < end_idx <= len(dates) else None
                # Вычисляем длительность в ЧАСАХ из дат (данные почасовые)
                try:
                    if start_date and end_date:
                        delta = pd.Timestamp(end_date) - pd.Timestamp(start_date)
                        hours_val = max(1, delta.total_seconds() / 3600.0)
                    else:
                        hours_val = 1.0
                except Exception:
                    hours_val = 1.0
                mapped_segments.append({
                    "slope_total": seg.get("slope"),
                    "mean_q_total": seg.get("mean_value"),
                    "type": seg.get("segment_type", "unknown"),
                    "hours": hours_val,
                    "start_date": start_date,
                    "end_date": end_date,
                    "mean_dp": seg.get("mean_dp"),
                    "mean_p_wellhead": seg.get("mean_p_wellhead"),
                    "mean_p_flowline": seg.get("mean_p_flowline"),
                    "working_pct": seg.get("working_pct"),
                    "mean_shutdown": seg.get("mean_shutdown"),
                })
            extended_metrics = compute_extended_metrics(
                segments=mapped_segments,
                df=df_hourly,
                well=well_number,
                d_from=d_from.date() if hasattr(d_from, 'date') else d_from,
                d_to=d_to.date() if hasattr(d_to, 'date') else d_to,
            )
        except Exception as ext_err:
            log.warning("manual-cp: compute_extended_metrics failed: %s", ext_err)
            extended_metrics = None

        return {
            "ok": True,
            "changepoints": new_cps,
            "segments": segments_enriched,
            "dates": dates,
            "values": [float(v) if np.isfinite(v) else None for v in series],
            "extended_metrics": extended_metrics,
        }

    except Exception as e:
        log.exception("manual-cp error")
        return {"ok": False, "error": str(e)}


@router.post("/recalc-segment")
def api_recalc_segment(req: RecalcSegmentRequest):
    """Пересчитать тренд сегмента с отступами и исключениями."""
    try:
        from backend.services.flow_rate.full_pipeline import compute_full_flow
        from backend.services.timeseries_analyzer import recalculate_segment_trend, Segment

        d_from = datetime.fromisoformat(req.date_from.split('T')[0])
        d_to = datetime.fromisoformat(req.date_to.split('T')[0])
        utc_start = (d_from - timedelta(hours=5)).isoformat()
        utc_end = (d_to + timedelta(days=1) - timedelta(hours=5)).isoformat()

        full = compute_full_flow(well_id=req.well_id, dt_start=utc_start, dt_end=utc_end, smooth=True)
        df_raw = full["df"]
        df_hourly = _aggregate_to_hourly(df_raw)

        col_map = {"flow_rate": "flow_rate_mean", "p_tube": "p_tube_mean", "p_line": "p_line_mean", "dp": "dp_mean"}
        primary_col = col_map.get(req.series, req.series)

        series = df_hourly[primary_col].values.astype(float)

        # Создаём временный сегмент для пересчёта
        segment_data = series[req.start_idx:req.end_idx]
        valid_data = segment_data[np.isfinite(segment_data)]

        temp_segment = Segment(
            num=1,
            start_idx=req.start_idx,
            end_idx=req.end_idx,
            days=req.end_idx - req.start_idx,
            mean_value=float(np.mean(valid_data)) if len(valid_data) > 0 else 0.0,
            std_value=float(np.std(valid_data)) if len(valid_data) > 1 else 0.0,
            min_value=float(np.min(valid_data)) if len(valid_data) > 0 else 0.0,
            max_value=float(np.max(valid_data)) if len(valid_data) > 0 else 0.0,
            slope=0.0, intercept=0.0, r_squared=0.0
        )

        # Преобразуем exclude_ranges
        exclude_tuples = [(r[0], r[1]) for r in req.exclude_ranges if len(r) == 2]

        # Пересчитываем
        updated = recalculate_segment_trend(
            series,
            temp_segment,
            trim_left=req.trim_left,
            trim_right=req.trim_right,
            exclude_ranges=exclude_tuples if exclude_tuples else None
        )

        # secondary_means (давления/простой) по диапазону сегмента — как compute_segments,
        # чтобы пересчитанный сегмент был полным (иначе давления терялись после пересчёта).
        sec_means = {}
        for col in _SECONDARY_COLS:
            if col in df_hourly.columns and col != primary_col:
                arr = df_hourly[col].values.astype(float)[req.start_idx:req.end_idx]
                valid_sec = arr[np.isfinite(arr)]
                if len(valid_sec) > 0:
                    sec_means[col] = float(np.mean(valid_sec))
        updated.secondary_means = sec_means

        return {
            "ok": True,
            "segment": _enrich_segment_dict(updated.to_dict(), req.series),
        }

    except Exception as e:
        log.exception("recalc-segment error")
        return {"ok": False, "error": str(e)}


class ComputeExtendedRequest(BaseModel):
    """Запрос на пересчёт extended_metrics на основе текущих сегментов."""
    well_id: int
    date_from: str
    date_to: str
    series: str = "flow_rate"
    segments: List[dict]  # Текущее состояние сегментов после редактирования
    baseline: Optional[dict] = None  # Для Quality Score


@router.post("/compute-extended")
def api_compute_extended(req: ComputeExtendedRequest):
    """Пересчитать extended_metrics на основе переданных сегментов.

    Используется после ручного редактирования сегментов (добавление/удаление CP,
    исключения, trim), когда нужно обновить Stability Score и др. метрики.
    """
    try:
        from backend.services.flow_rate.full_pipeline import compute_full_flow
        from backend.services.flow_rate.data_access import get_well_info
        from backend.services.segment_analysis_module import compute_extended_metrics

        d_from = datetime.fromisoformat(req.date_from.split('T')[0])
        d_to = datetime.fromisoformat(req.date_to.split('T')[0])
        utc_start = (d_from - timedelta(hours=5)).isoformat()
        utc_end = (d_to + timedelta(days=1) - timedelta(hours=5)).isoformat()

        full = compute_full_flow(well_id=req.well_id, dt_start=utc_start, dt_end=utc_end, smooth=True)
        df_raw = full["df"]
        df_hourly = _aggregate_to_hourly(df_raw)

        well_info = get_well_info(req.well_id)
        well_number = str(well_info.get("number", req.well_id)) if well_info else str(req.well_id)

        dates = df_hourly["date"].astype(str).tolist()

        # Маппинг сегментов в формат segment_analysis_module
        mapped_segments = []
        for seg in req.segments:
            start_idx = seg.get("start_idx", 0)
            end_idx = seg.get("end_idx", 0)
            start_date = dates[start_idx] if start_idx < len(dates) else seg.get("start_date")
            end_date = dates[end_idx - 1] if 0 < end_idx <= len(dates) else seg.get("end_date")
            # Вычисляем длительность в ЧАСАХ
            try:
                if start_date and end_date:
                    delta = pd.Timestamp(end_date) - pd.Timestamp(start_date)
                    hours_val = max(1, delta.total_seconds() / 3600.0)
                else:
                    hours_val = seg.get("hours", seg.get("days", 1) * 24)
            except Exception:
                hours_val = seg.get("hours", 1.0)
            mapped_segments.append({
                "slope_total": seg.get("slope", seg.get("slope_total")),
                "mean_q_total": seg.get("mean_value", seg.get("mean_q_total")),
                "type": seg.get("segment_type", seg.get("type", "unknown")),
                "hours": hours_val,
                "start_date": start_date,
                "end_date": end_date,
                "mean_dp": seg.get("mean_dp"),
                "mean_p_wellhead": seg.get("mean_p_wellhead"),
                "mean_p_flowline": seg.get("mean_p_flowline"),
                "working_pct": seg.get("working_pct"),
                "mean_shutdown": seg.get("mean_shutdown"),
            })

        extended_metrics = compute_extended_metrics(
            segments=mapped_segments,
            df=df_hourly,
            well=well_number,
            d_from=d_from.date() if hasattr(d_from, 'date') else d_from,
            d_to=d_to.date() if hasattr(d_to, 'date') else d_to,
            baseline=req.baseline,
        )

        return {
            "ok": True,
            "extended_metrics": extended_metrics,
        }

    except Exception as e:
        log.exception("compute-extended error")
        return {"ok": False, "error": str(e)}


# ═══════════════════════════════════════════════════════════════════════
#  API: События скважины для отображения на графике
# ═══════════════════════════════════════════════════════════════════════

@router.get("/events")
def api_get_events(
    well_id: int = Query(...),
    date_from: str = Query(...),
    date_to: str = Query(...),
    db: Session = Depends(get_db)
):
    """Получить события скважины за период для отображения на графике."""
    try:
        from backend.models.events import Event
        from backend.models.wells import Well  # wells.py, не well.py!

        # Получаем ключ скважины для поиска в events.well
        # (так же как в app.py well_page)
        well = db.query(Well).filter(Well.id == well_id).first()
        if not well:
            return {"ok": False, "error": f"Скважина с id={well_id} не найдена в таблице wells"}

        # well_key - строка для фильтрации Event.well (как в app.py)
        if well.number:
            well_key = str(well.number)
        else:
            well_key = str(well.id)

        log.info(f"Events query: well_id={well_id}, well_key={well_key}, date_from={date_from}, date_to={date_to}")

        d_from = datetime.fromisoformat(date_from.split('T')[0])
        d_to = datetime.fromisoformat(date_to.split('T')[0]) + timedelta(days=1)

        # Запрашиваем события (Event.well - это строка well_key)
        events = db.query(Event).filter(
            Event.well == well_key,
            Event.event_time >= d_from,
            Event.event_time < d_to
        ).order_by(Event.event_time).all()

        log.info(f"Found {len(events)} events for well_key={well_key}")

        # Группируем по типам (формат как в app.py well_page)
        reagent_events = []    # timeline_injections
        other_events = []      # timeline_events (включая purge)

        for ev in events:
            et = (ev.event_type or "other").lower().strip()

            if et == "reagent" or ev.reagent:
                # Вброс реагента — формат timeline_injections
                reagent_events.append({
                    "t": ev.event_time.isoformat() if ev.event_time else None,
                    "reagent": ev.reagent,
                    "qty": float(ev.qty or 0.0),
                    "well": ev.well,
                    "description": ev.description or "",
                    "geo_status": ev.geo_status,
                })
            else:
                # Прочие события — формат timeline_events
                other_events.append({
                    "t": ev.event_time.isoformat() if ev.event_time else None,
                    "type": et,
                    "well": ev.well,
                    "reagent": ev.reagent,
                    "qty": float(ev.qty or 0.0) if ev.qty is not None else None,
                    "description": ev.description or "",
                    "p_tube": ev.p_tube,
                    "p_line": ev.p_line,
                    "purge_phase": ev.purge_phase,
                })

        # Подсчитываем purge отдельно для статистики
        purge_count = sum(1 for e in other_events if e.get("type") == "purge" or e.get("purge_phase"))

        return {
            "ok": True,
            "well_id": well_id,
            "well_key": well_key,
            "well_number": well.number,
            "date_from": str(d_from),
            "date_to": str(d_to),
            # Формат как в app.py well_page
            "timeline_injections": reagent_events,  # вбросы реагента
            "timeline_events": other_events,        # прочие события (purge, pressure, etc.)
            "total": len(events),
            "debug": {
                "query_well_key": well_key,
                "reagent_count": len(reagent_events),
                "purge_count": purge_count,
                "other_count": len(other_events),
            }
        }

    except Exception as e:
        log.exception("events fetch error")
        return {"ok": False, "error": str(e)}


@router.get("/events-debug")
def api_events_debug(
    well_id: int = Query(...),
    db: Session = Depends(get_db)
):
    """Диагностика: проверить какие события есть для скважины."""
    try:
        from backend.models.events import Event
        from backend.models.wells import Well

        # 1. Информация о скважине
        well = db.query(Well).filter(Well.id == well_id).first()
        well_info = {
            "id": well.id if well else None,
            "number": well.number if well else None,
            "name": well.name if well else None,
        } if well else None

        if not well:
            return {"ok": False, "error": f"Well id={well_id} not found", "well_info": None}

        # well_key - как в app.py
        if well.number:
            well_key = str(well.number)
        else:
            well_key = str(well.id)

        # 2. Последние 10 событий для этой скважины
        recent_events = db.query(Event).filter(
            Event.well == well_key
        ).order_by(Event.event_time.desc()).limit(10).all()

        recent_list = [{
            "id": e.id,
            "time": e.event_time.isoformat() if e.event_time else None,
            "type": e.event_type,
            "reagent": e.reagent,
            "qty": float(e.qty) if e.qty else None,
        } for e in recent_events]

        # 3. Общее количество событий
        total_count = db.query(Event).filter(Event.well == well_key).count()

        # 4. Количество по типам
        from sqlalchemy import func
        type_counts = db.query(
            Event.event_type, func.count(Event.id)
        ).filter(Event.well == well_key).group_by(Event.event_type).all()

        # 5. Все уникальные well в таблице events (для отладки)
        unique_wells = db.query(Event.well).distinct().limit(20).all()
        unique_wells_list = [w[0] for w in unique_wells]

        return {
            "ok": True,
            "well_info": well_info,
            "well_key": well_key,
            "total_events": total_count,
            "events_by_type": {t: c for t, c in type_counts},
            "recent_events": recent_list,
            "sample_wells_in_events_table": unique_wells_list,
        }

    except Exception as e:
        log.exception("events-debug error")
        return {"ok": False, "error": str(e)}


# ═══════════════════════════════════════════════════════════════════════
#  Segment Override API — гибридный режим (авто + ручные дельты)
# ═══════════════════════════════════════════════════════════════════════

class SegmentOverrideRequest(BaseModel):
    """Запрос на сохранение/обновление дельт сегментов."""
    well_id: int
    date_from: str  # YYYY-MM-DD
    date_to: str    # YYYY-MM-DD
    added_changepoints: List[int] = []    # индексы добавленных CP
    removed_changepoints: List[int] = []  # индексы удалённых CP


@router.get("/override")
def get_segment_override(
    well_id: int,
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
):
    """Получить сохранённые дельты для периода."""
    try:
        df = datetime.strptime(date_from, "%Y-%m-%d").date()
        dt = datetime.strptime(date_to, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format")

    override = db.query(SegmentOverride).filter(
        SegmentOverride.well_id == well_id,
        SegmentOverride.date_from == df,
        SegmentOverride.date_to == dt,
    ).first()

    if not override:
        return {"ok": True, "exists": False, "added": [], "removed": []}

    return {
        "ok": True,
        "exists": True,
        "added": override.added_changepoints or [],
        "removed": override.removed_changepoints or [],
        "updated_at": override.updated_at.isoformat() if override.updated_at else None,
    }


@router.post("/override")
def save_segment_override(
    req: SegmentOverrideRequest,
    db: Session = Depends(get_db),
):
    """Сохранить дельты сегментов (добавленные/удалённые CP)."""
    try:
        df = datetime.strptime(req.date_from, "%Y-%m-%d").date()
        dt = datetime.strptime(req.date_to, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format")

    # Ищем существующую запись
    override = db.query(SegmentOverride).filter(
        SegmentOverride.well_id == req.well_id,
        SegmentOverride.date_from == df,
        SegmentOverride.date_to == dt,
    ).first()

    if override:
        # Обновляем
        override.added_changepoints = req.added_changepoints
        override.removed_changepoints = req.removed_changepoints
        override.updated_at = datetime.utcnow()
    else:
        # Создаём новую
        override = SegmentOverride(
            well_id=req.well_id,
            date_from=df,
            date_to=dt,
            added_changepoints=req.added_changepoints,
            removed_changepoints=req.removed_changepoints,
        )
        db.add(override)

    db.commit()
    db.refresh(override)

    return {
        "ok": True,
        "id": override.id,
        "added": override.added_changepoints,
        "removed": override.removed_changepoints,
    }


@router.delete("/override")
def delete_segment_override(
    well_id: int,
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
):
    """Удалить сохранённые дельты (сбросить к авто)."""
    try:
        df = datetime.strptime(date_from, "%Y-%m-%d").date()
        dt = datetime.strptime(date_to, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format")

    deleted = db.query(SegmentOverride).filter(
        SegmentOverride.well_id == well_id,
        SegmentOverride.date_from == df,
        SegmentOverride.date_to == dt,
    ).delete()

    db.commit()
    return {"ok": True, "deleted": deleted}
