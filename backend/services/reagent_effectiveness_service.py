"""
Анализ эффективности реагента.

Строит интервалы реагентного воздействия (ИРВ) между вбросами,
рассчитывает метрики M1-M6, Score и шкалу эффективности.

Использует существующие модули:
- flow_rate.calculator — расчёт Q из давления
- flow_rate.data_access — чтение pressure_raw, choke_mm
- pressure_mask_service — маски давления
"""
from __future__ import annotations

import logging
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd
from sqlalchemy import text

from backend.db import engine as pg_engine
from backend.services.flow_rate.calculator import (
    calculate_flow_rate,
    calculate_cumulative,
)
from backend.services.flow_rate.cleaning import clean_pressure, smooth_pressure
from backend.services.flow_rate.config import FlowRateConfig, DEFAULT_FLOW
from backend.services.flow_rate.data_access import get_pressure_data, get_choke_mm
from backend.services.pressure_mask_service import load_active_masks, apply_masks

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Получение baseline-ов скважины (индивидуальные пороги)
# ---------------------------------------------------------------------------

def _get_well_baselines(well_id: int) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    """Получить индивидуальные baseline-ы скважины из customer_baseline.

    Возвращает:
        (observation_dp, adaptation_dp, observation_q, adaptation_q)

    observation_dp — ΔP из этапа наблюдения (МИНИМУМ, до реагентов)
    adaptation_dp — МАКСИМАЛЬНЫЙ ΔP из всех baseline-ов (ОПТИМУМ, цель)

    Если baseline не найден — возвращается None.
    """
    sql = text("""
        SELECT source, dp_median, q_total_median
        FROM customer_baseline
        WHERE well_id = :well_id
        ORDER BY period_from DESC
    """)
    observation_dp = None
    adaptation_dp = None
    observation_q = None
    adaptation_q = None
    max_dp = None  # Максимальный ΔP среди всех baseline-ов
    max_dp_q = None

    with pg_engine.connect() as conn:
        rows = conn.execute(sql, {"well_id": well_id}).fetchall()
        for row in rows:
            source, dp, q = row
            # observation_dp = первый baseline с source='observation'
            if source == "observation" and observation_dp is None:
                observation_dp = dp
                observation_q = q
            # Явный source='adaptation' имеет приоритет
            if source == "adaptation" and adaptation_dp is None:
                adaptation_dp = dp
                adaptation_q = q
            # Отслеживаем максимальный ΔP среди ВСЕХ baseline-ов
            if dp is not None and (max_dp is None or dp > max_dp):
                max_dp = dp
                max_dp_q = q

    # Если нет явного adaptation source — используем МАКСИМАЛЬНЫЙ ΔP
    if adaptation_dp is None and max_dp is not None:
        adaptation_dp = max_dp
        adaptation_q = max_dp_q

    return observation_dp, adaptation_dp, observation_q, adaptation_q

# ---------------------------------------------------------------------------
# Конфигурация анализа (значения по умолчанию, переопределяются из API)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReagentAnalysisConfig:
    """Параметры анализа эффективности реагента."""
    grace_period_min: float = 30.0        # минуты после вброса — игнорировать
    pre_window_hours: float = 2.0         # часы до вброса — baseline ΔP
    merge_window_hours: float = 4.0       # группировка вбросов ближе этого интервала
    max_window_days: float = 7.0          # макс. длина ИРВ
    dp_effect_threshold: float = 0.3      # порог прироста ΔP для M4 (кгс/см²)
    min_utilisation_pct: float = 50.0     # мин. M5 для включения в Score
    smoothing_window_min: int = 30        # окно скользящего среднего для M4 (мин)
    # Параметры бонуса за стабильное удержание (Шаг 2)
    rolling_baseline_days: float = 7.0    # дней для rolling baseline
    stability_above_rolling_pct: float = 70.0   # мин. % времени ΔP ≥ rolling baseline (снижено с 90)
    stability_max_rise_slope: float = 0.15      # макс. rise_slope для "нет роста"
    stability_max_decay_v: float = 0.30         # макс. decay_v для "нет быстрого спада" (повышено с 0.20)
    stability_bonus_base: float = 15.0          # базовый бонус за стабильное удержание
    stability_bonus_high_dp: float = 15.0       # доп. бонус при высоком абсолютном ΔP
    # Параметры абсолютного уровня ΔP и Q (Шаг 3)
    absolute_dp_good: float = 5.0         # порог "хороший ΔP" (кгс/см²)
    absolute_dp_excellent: float = 8.0    # порог "отличный ΔP" для нормализации
    q_level_good: float = 30.0            # порог "хороший Q" (тыс.м³/сут)
    q_level_excellent: float = 50.0       # порог "отличный Q" для нормализации


DEFAULT_CONFIG = ReagentAnalysisConfig()

# ---------------------------------------------------------------------------
# Типы результатов
# ---------------------------------------------------------------------------

@dataclass
class ReagentInjection:
    """Одно событие вброса (или группа объединённых)."""
    event_ids: list[int]
    event_time: datetime          # время первого вброса
    reagent: str
    qty: Optional[float]          # суммарное количество (None если не указано)
    p_tube: Optional[float]       # давление в момент первого вброса
    p_line: Optional[float]
    merged_count: int = 1         # сколько вбросов объединено


@dataclass
class DPPhases:
    """Фазовый анализ кривой ΔP внутри ИРВ."""
    # Фаза роста
    peak_dp: Optional[float] = None           # пик ΔP (кгс/см²)
    time_to_peak_min: Optional[float] = None  # минуты от t_start до пика
    rise_rate: Optional[float] = None         # скорость роста (кгс/см²/ч)
    # Фаза затухания
    decay_slope: Optional[float] = None       # наклон линейного тренда (кгс/см²/ч), отрицательный
    decay_start_dp: Optional[float] = None    # ΔP в начале затухания
    decay_end_dp: Optional[float] = None      # ΔP в конце затухания
    # Момент возврата к baseline
    time_to_baseline_hours: Optional[float] = None  # часы до возврата к baseline (None = не вернулся)


@dataclass
class IRVMetrics:
    """Метрики интервала реагентного воздействия."""
    # M1 — Накопленный дебит за ИРВ (тыс. м³)
    q_cumulative: Optional[float] = None
    # M2 — Накопленный дебит на единицу реагента (тыс. м³/шт)
    q_per_unit: Optional[float] = None
    # M3 — Прирост ΔP относительно baseline (кгс/см²)
    dp_gain: Optional[float] = None
    # M4 — Продолжительность эффекта (часы)
    effect_duration_hours: Optional[float] = None
    # M5 — Коэффициент использования времени (%)
    utilisation_pct: Optional[float] = None
    # Фазовый анализ ΔP
    phases: Optional[DPPhases] = None
    # Вспомогательные
    baseline_dp: Optional[float] = None
    avg_dp: Optional[float] = None
    avg_flow_rate: Optional[float] = None
    data_points: int = 0
    invalid_reason: Optional[str] = None
    # Дополнительный дебит от реагента (тыс. м³) = Q_факт - Q_baseline
    delta_q: Optional[float] = None
    # Дополнительный дебит на единицу (тыс. м³/шт)
    delta_q_per_unit: Optional[float] = None
    # Базовый расход (тыс. м³/ч) — расход при baseline ΔP
    baseline_flow_rate: Optional[float] = None
    # Относительный эффект = dp_gain × duration (атм·ч) — "площадь под кривой"
    # Это главная метрика эффективности: учитывает И прирост, И длительность
    dp_area: Optional[float] = None


@dataclass
class IRVResult:
    """Полный результат по одному ИРВ."""
    injection: ReagentInjection
    t_start: datetime             # начало ИРВ (после grace)
    t_end: datetime               # конец ИРВ
    duration_hours: float
    choke_mm: Optional[float]
    metrics: IRVMetrics
    # Сегменты + Score реагента (для общей таблицы ИРВ).
    # Поле extended содержит результат _compute_extended_metrics.
    segments: list[dict] = field(default_factory=list)
    extended: dict = field(default_factory=dict)
    # Для графиков — сырые данные (не сериализуются в JSON)
    pressure_df: Optional[pd.DataFrame] = field(default=None, repr=False)


@dataclass
class ReagentScore:
    """Агрегированный Score по паре (скважина, реагент, штуцер)."""
    reagent: str
    choke_mm: Optional[float]
    irv_count: int                # всего ИРВ
    valid_irv_count: int          # ИРВ с M5 >= порога
    score: float                  # 0..1
    level: int                    # 1..5
    level_name: str
    median_q_per_unit: Optional[float]
    median_dp_gain: Optional[float]
    median_effect_hours: Optional[float]
    median_dp_area: Optional[float]  # dp_gain × duration (атм·ч)
    median_above_baseline: Optional[float]  # % времени ΔP ≥ local baseline (2ч до вброса)
    degradation_slope: Optional[float]  # M6
    flags: list[str]
    # НОВОЕ: раздельные оценки (из extended metrics)
    reaction_score: Optional[float] = None          # реакция на вброс (0-100)
    reaction_category: Optional[str] = None         # выраженная / умеренная / слабо выраженная
    effectiveness_score: Optional[float] = None     # эффективность применения (0-100)
    effectiveness_category: Optional[str] = None    # высокая / хорошая / средняя / низкая


# ---------------------------------------------------------------------------
# Получение вбросов реагента из events
# ---------------------------------------------------------------------------

def _get_reagent_injections(
    well_id: int,
    period_start: datetime,
    period_end: datetime,
) -> list[dict]:
    """
    Вбросы реагента из events для скважины за период.
    """
    query = text("""
        SELECT e.id, e.event_time, e.reagent, e.qty, e.p_tube, e.p_line
        FROM events e
        JOIN wells w ON e.well = w.number::text
        WHERE w.id = :well_id
          AND e.event_type = 'reagent'
          AND e.event_time BETWEEN :start AND :end
          AND e.reagent IS NOT NULL
        ORDER BY e.event_time
    """)
    with pg_engine.connect() as conn:
        rows = conn.execute(
            query,
            {"well_id": well_id, "start": period_start, "end": period_end},
        ).fetchall()
    return [
        {
            "id": r[0],
            "event_time": r[1],
            "reagent": r[2],
            "qty": float(r[3]) if r[3] is not None else None,
            "p_tube": r[4],
            "p_line": r[5],
        }
        for r in rows
    ]


def _get_purge_times(
    well_id: int,
    period_start: datetime,
    period_end: datetime,
) -> list[datetime]:
    """
    Времена начала продувок (purge_phase='start' или первая запись).
    """
    query = text("""
        SELECT e.event_time
        FROM events e
        JOIN wells w ON e.well = w.number::text
        WHERE w.id = :well_id
          AND e.event_type = 'purge'
          AND e.event_time BETWEEN :start AND :end
        ORDER BY e.event_time
    """)
    with pg_engine.connect() as conn:
        rows = conn.execute(
            query,
            {"well_id": well_id, "start": period_start, "end": period_end},
        ).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# Группировка близких вбросов
# ---------------------------------------------------------------------------

def _merge_injections(
    injections: list[dict],
    merge_window: timedelta,
) -> list[ReagentInjection]:
    """
    Объединяет вбросы с интервалом < merge_window в один.

    Правила:
    - qty суммируется
    - reagent: если одинаковый — он; если разные — 'комбинированный'
    - event_time = время первого вброса в группе
    - p_tube/p_line = из первого вброса
    """
    if not injections:
        return []

    groups: list[list[dict]] = []
    current_group: list[dict] = [injections[0]]

    for inj in injections[1:]:
        prev = current_group[-1]
        gap = inj["event_time"] - prev["event_time"]
        if gap < merge_window:
            current_group.append(inj)
        else:
            groups.append(current_group)
            current_group = [inj]
    groups.append(current_group)

    result = []
    for group in groups:
        first = group[0]
        reagents = set(g["reagent"] for g in group)
        reagent_name = first["reagent"] if len(reagents) == 1 else "комбинированный"

        qtys = [g["qty"] for g in group if g["qty"] is not None]
        total_qty = sum(qtys) if qtys else None

        result.append(ReagentInjection(
            event_ids=[g["id"] for g in group],
            event_time=first["event_time"],
            reagent=reagent_name,
            qty=total_qty,
            p_tube=first["p_tube"],
            p_line=first["p_line"],
            merged_count=len(group),
        ))
    return result


# ---------------------------------------------------------------------------
# Построение ИРВ
# ---------------------------------------------------------------------------

def _build_irv_boundaries(
    injections: list[ReagentInjection],
    purge_times: list[datetime],
    cfg: ReagentAnalysisConfig,
    period_end: datetime,
) -> list[tuple[ReagentInjection, datetime, datetime]]:
    """
    Для каждого вброса определяет (injection, t_start, t_end).

    t_end = min(следующий вброс, ближайшая продувка после t_start, period_end, t_start + max_window)
    """
    grace = timedelta(minutes=cfg.grace_period_min)
    max_dur = timedelta(days=cfg.max_window_days)
    boundaries = []

    for i, inj in enumerate(injections):
        t_start = inj.event_time + grace

        # Следующий вброс
        t_next_inj = injections[i + 1].event_time if i + 1 < len(injections) else period_end

        # Ближайшая продувка ПОСЛЕ t_start
        t_next_purge = period_end
        for pt in purge_times:
            if pt > inj.event_time + timedelta(minutes=5):  # не тот же момент
                t_next_purge = pt
                break

        t_end = min(t_next_inj, t_next_purge, t_start + max_dur, period_end)

        if t_end <= t_start:
            continue

        boundaries.append((inj, t_start, t_end))

    return boundaries


# ---------------------------------------------------------------------------
# Фазовый анализ кривой ΔP
# ---------------------------------------------------------------------------

def _analyze_dp_phases(
    df_irv: pd.DataFrame,
    baseline_dp: Optional[float],
    cfg: ReagentAnalysisConfig,
) -> DPPhases:
    """
    Анализирует кривую ΔP внутри ИРВ: рост → пик → затухание → возврат к baseline.
    """
    phases = DPPhases()

    dp_series = df_irv[["p_tube", "p_line"]].dropna()
    if dp_series.empty or len(dp_series) < 5:
        return phases

    dp_raw = dp_series["p_tube"] - dp_series["p_line"]

    # Сглаженная кривая ΔP (скользящее среднее)
    window = min(cfg.smoothing_window_min, len(dp_raw))
    dp_smooth = dp_raw.rolling(window=window, min_periods=1, center=True).mean()

    t0 = dp_smooth.index[0]

    # --- Пик ΔP ---
    peak_idx = dp_smooth.idxmax()
    phases.peak_dp = round(float(dp_smooth[peak_idx]), 3)
    phases.time_to_peak_min = round((peak_idx - t0).total_seconds() / 60.0, 1)

    # --- Скорость роста (от начала до пика) ---
    if phases.time_to_peak_min and phases.time_to_peak_min > 1:
        dp_start = float(dp_smooth.iloc[0])
        rise = phases.peak_dp - dp_start
        hours_to_peak = phases.time_to_peak_min / 60.0
        phases.rise_rate = round(rise / hours_to_peak, 3) if hours_to_peak > 0 else None

    # --- Фаза затухания (от пика до конца) ---
    dp_after_peak = dp_smooth.loc[peak_idx:]
    if len(dp_after_peak) >= 5:
        # Линейный тренд затухания
        t_sec = np.array([(t - peak_idx).total_seconds() for t in dp_after_peak.index], dtype=float)
        t_hours = t_sec / 3600.0
        y = dp_after_peak.values.astype(float)

        if t_hours[-1] > 0:
            coeffs = np.polyfit(t_hours, y, 1)
            phases.decay_slope = round(float(coeffs[0]), 4)  # кгс/см²/ч

        phases.decay_start_dp = round(float(dp_after_peak.iloc[0]), 3)
        phases.decay_end_dp = round(float(dp_after_peak.iloc[-1]), 3)

    # --- Время возврата к baseline ---
    if baseline_dp is not None:
        below_baseline = dp_smooth.loc[peak_idx:] <= baseline_dp + cfg.dp_effect_threshold * 0.5
        if below_baseline.any():
            first_below = below_baseline[below_baseline].index[0]
            phases.time_to_baseline_hours = round(
                (first_below - t0).total_seconds() / 3600.0, 2
            )

    return phases


# ---------------------------------------------------------------------------
# Сегментация ΔP кривой: рост / плато / спад
# ---------------------------------------------------------------------------

def _smooth_dp_for_display(
    df_irv: pd.DataFrame,
) -> pd.Series:
    """ΔP, рассчитанная из уже сглаженных p_tube/p_line (Savitzky–Golay
    сделан выше, в `_compute_irv_metrics`) с ресэмплом на 1 мин.

    Используется для:
      * визуализации в модалке («ΔP сглаж.»)
      * расчёта peak_dp_gain в extended-метриках.

    Дополнительного сглаживания НЕ применяем — ряд уже прошёл тот же
    pipeline, что и страница скважины. Это важно: раньше здесь было
    агрессивное 60мин-median + 20мин-mean, из-за которого пики Q/ΔP
    шириной < 60 мин смазывались и классифицировались как «плато».
    """
    dp_raw = df_irv[["p_tube", "p_line"]].dropna()
    if len(dp_raw) < 30:
        return pd.Series(dtype=float)
    dp = dp_raw["p_tube"] - dp_raw["p_line"]
    try:
        dp_1m = dp.resample("1min").mean().interpolate(limit=10)
    except Exception:
        dp_1m = dp
    return dp_1m.dropna()


def _detect_segments(
    df_irv: pd.DataFrame,
    event_time: datetime,
    min_segment_min: int = 30,
    slope_threshold: float = 0.1,
) -> list[dict]:
    """
    Определяет участки кривой ΔP: рост, плато, спад.

    Вход: `df_irv` с p_tube/p_line уже прошедшими тот же pipeline, что
    на странице скважины (`clean_pressure` + `smooth_pressure`, SG w=17).
    Раньше здесь было собственное агрессивное сглаживание
    (60мин-median + 20мин-mean), которое смазывало реальные пики Q/ΔP
    шириной < 60 мин и ошибочно классифицировало их как «плато».

    Алгоритм:
    1. ΔP = p_tube − p_line (уже сглаженные SG-фильтром)
    2. Ресэмпл на 1 мин
    3. Скользящий наклон в окне 30 мин (линейная регрессия)
    4. Классификация точек: rise / plateau / decay по slope_threshold
    5. Группировка последовательных одинаковых классов в сегменты
    6. Сегменты короче min_segment_min объединяются с соседями

    Параметры:
        slope_threshold — кгс/см²/ч, граница между плато и ростом/спадом

    Возвращает список сегментов:
        {
            "type": "rise" | "plateau" | "decay",
            "start_hours": float,    # часы от вброса
            "end_hours": float,
            "duration_hours": float,
            "slope": float,           # кгс/см²/ч (средний наклон)
            "start_dp": float,
            "end_dp": float,
        }
    """
    dp_raw = df_irv[["p_tube", "p_line"]].dropna()
    if len(dp_raw) < 30:
        return []

    dp = dp_raw["p_tube"] - dp_raw["p_line"]

    # Ресэмпл на 1 мин. Дополнительное сглаживание НЕ применяем —
    # ряд уже сглажен Savitzky–Golay-фильтром в `_compute_irv_metrics`.
    try:
        dp_smooth = dp.resample("1min").mean().interpolate(limit=10)
    except Exception:
        dp_smooth = dp
    dp_smooth = dp_smooth.dropna()
    if len(dp_smooth) < 30:
        return []

    # Скользящий наклон: окно 30 мин
    win = 30
    slopes = np.zeros(len(dp_smooth))
    y_arr = dp_smooth.values
    for i in range(len(dp_smooth)):
        s = max(0, i - win // 2)
        e = min(len(dp_smooth), i + win // 2 + 1)
        if e - s < 5:
            slopes[i] = 0.0
            continue
        seg = y_arr[s:e]
        x_h = np.arange(len(seg)) / 60.0  # часы
        slopes[i] = np.polyfit(x_h, seg, 1)[0]

    # Классификация
    classes = np.where(
        slopes > slope_threshold, 1,
        np.where(slopes < -slope_threshold, -1, 0)
    )

    # Группировка в сегменты
    raw_segs = []
    cur_cls = classes[0]
    s_idx = 0
    for i in range(1, len(classes)):
        if classes[i] != cur_cls:
            raw_segs.append((s_idx, i, cur_cls))
            cur_cls = classes[i]
            s_idx = i
    raw_segs.append((s_idx, len(classes), cur_cls))

    # Фильтр коротких сегментов: сливаем с соседним более длинным
    filtered: list[tuple[int, int, int]] = []
    for seg in raw_segs:
        s, e, c = seg
        duration_min = e - s  # т.к. 1 мин = 1 точка
        if duration_min < min_segment_min and filtered:
            # Слить с предыдущим (расширить его конец)
            ps, pe, pc = filtered[-1]
            filtered[-1] = (ps, e, pc)
        elif duration_min < min_segment_min and len(raw_segs) > 1:
            # Пока пропускаем — может объединиться со следующим
            pass
        else:
            filtered.append((s, e, c))

    if not filtered:
        return []

    # Ещё раз: если после слияния остался очень короткий в начале — объединить
    merged: list[tuple[int, int, int]] = []
    for s, e, c in filtered:
        if merged and (e - s) < min_segment_min:
            ps, pe, pc = merged[-1]
            merged[-1] = (ps, e, pc)
        else:
            merged.append((s, e, c))

    # Формируем результат
    times = dp_smooth.index
    type_map = {1: "rise", -1: "decay", 0: "plateau"}
    result = []
    for s, e, c in merged:
        if e <= s:
            continue
        t_start = times[s]
        t_end = times[min(e - 1, len(times) - 1)]
        dur_h = (t_end - t_start).total_seconds() / 3600.0
        if dur_h < 0.1:
            continue

        seg_y = y_arr[s:e]
        if len(seg_y) >= 2:
            x_h = np.arange(len(seg_y)) / 60.0
            slope = float(np.polyfit(x_h, seg_y, 1)[0])
        else:
            slope = 0.0

        result.append({
            "type": type_map[int(c)],
            "start_hours": round((t_start - event_time).total_seconds() / 3600.0, 3),
            "end_hours": round((t_end - event_time).total_seconds() / 3600.0, 3),
            "duration_hours": round(dur_h, 2),
            "slope": round(slope, 4),
            "start_dp": round(float(seg_y[0]), 3),
            "end_dp": round(float(seg_y[-1]), 3),
        })
    return result


# ═══════════════════════════════════════════════════════════════════════════
#  Расширенные метрики реагента + сводный Score (0..100)
# ═══════════════════════════════════════════════════════════════════════════
#
# Цель: единая количественная оценка эффективности реагента по ИРВ
# (Интервалу Реагентного Воздействия), охватывающая все физические аспекты
# работы: скорость отклика, величину эффекта, длительность плато,
# характер затухания и коэффициент использования времени.
#
# Источник данных:
#   • Сегменты ИРВ (rise/plateau/decay) из `_detect_segments` —
#     рассчитаны на сглаженной ΔP-кривой (медиана 60 мин + среднее 20 мин)
#     ПОСЛЕ применения масок коррекции и удаления LoRa false-zeros.
#   • Сглаженная ΔP-серия из `_smooth_dp_for_display` — для расчёта
#     ΔP_peak (максимум за период ИРВ, относительно baseline_dp).
#
# Девять метрик (см. `_compute_extended_metrics` ниже):
#
#   ┌──────────┬────────────────────────────────┬─────────┬──────────────┬──────┐
#   │   Код    │ Семантика                      │ Хорошо  │ Норм. диап.  │ Вес  │
#   ├──────────┼────────────────────────────────┼─────────┼──────────────┼──────┤
#   │ T_resp   │ от вброса до начала 1-го rise  │ ↓ малое │ 0..2 ч       │ 0.07 │
#   │ ΔP_peak  │ max(сглаж.ΔP) − baseline_dp    │ ↑ больш.│ 0..3 кгс/см² │ 0.18 │
#   │ V_rise   │ slope первого rise             │ ↑ больш.│ 0..1 кгс/см²/ч│ 0.08 │
#   │ T_plat.  │ Σ длит. plateau-сегментов      │ ↑ больш.│ 0..6 ч       │ 0.14 │
#   │ V_decay  │ взвеш. сред. |slope| decay     │ ↓ малая │ 0..1 кгс/см²/ч│ 0.11 │
#   │ T_decay  │ Σ длит. decay-сегментов        │ ↑ больш.│ 0..12 ч      │ 0.10 │
#   │ M5       │ utilisation (рабочих минут %)  │ ↑ больш.│ 0..100 %     │ 0.04 │
#   │ above_bl │ % времени ΔP ≥ LOCAL baseline  │ ↑ больш.│ 0..100 %     │ 0.13 │
#   │ above_gl │ % времени ΔP ≥ GLOBAL baseline │ ↑ больш.│ 0..100 %     │ 0.15 │
#   └──────────┴────────────────────────────────┴─────────┴──────────────┴──────┘
#
#   LOCAL baseline  = медиана ΔP за 2ч ДО вброса (была ли реакция?)
#   GLOBAL baseline = медиана ΔP за ВЕСЬ период анализа (держится ли выше среднего?)
#
#   Метрика above_gl решает проблему «накопленного эффекта»:
#   если предыдущий вброс поднял ΔP и оно не упало, следующий вброс имеет
#   высокий LOCAL baseline → peak_dp_gain будет низким. Но above_gl покажет,
#   что ΔP всё равно высокое относительно среднего по скважине за период.
#
#   Σ весов = 1.00. Score = 100 × Σ(w_i × n_i),
#   где n_i ∈ [0..1] — нормализованное значение по диапазону lo..hi.
#   Для T_resp и V_decay используется (1 − n_i) — «меньше = лучше».
#
# Категории (пороги снижены для учёта установившегося режима):
#   Score ≥ 60   →  "good"     🟢  «реагент работает хорошо»
#   35 ≤ S < 60  →  "average"  🟡  «средняя эффективность»
#   Score < 35   →  "weak"     🔴  «слабый эффект / другой реагент»
#
# Физическая интерпретация (важно для отчёта об адаптации):
#   • Рост ΔP   = реагент вспенивает флюид, облегчая вынос воды (ПОЛОЖИТЕЛЬНО).
#   • Плато     = стабильное действие; дольше — лучше.
#   • Спад      = затухание эффекта. МЕДЛЕННЫЙ спад лучше резкого:
#                 длительность T_decay ↑ полезна, скорость |V_decay| ↓ полезна.
#   • above_bl  = % времени, когда ΔP ≥ LOCAL baseline. «Была ли реакция?»
#   • above_gl  = % времени, когда ΔP ≥ GLOBAL baseline. «Держится ли выше среднего?»
#                 Решает проблему накопленного эффекта (см. выше).
#   • Только plateau без rise/decay → реагент НЕ контактирует с водой,
#                                     рекомендовать другой состав.
#   • Рост Q (отдельно) = эффективность реагента + удаление воды
#                         (НЕ «активизация газопроявления» — это неверная
#                         формулировка для нашего контекста).
#
# Где используется в системе:
#   1. `get_irv_detail()` → result["extended_metrics"]
#      → отображается в модалке ИРВ (большая Score-плашка + таблица из 9 строк
#        с цветовой индикацией ячеек по нормализованному значению).
#   2. `analyze_reagent_effectiveness()` → IRVResult.extended
#      → отображается как колонка «Score» в основной таблице ИРВ
#        (с цветным фоном по категории + сортировкой по клику).
#
# Пользовательская документация: блок `<details>` «ⓘ как считается?»
# в `templates/reagent_analysis.html` — там же описание для оператора.
#
# Калибровка: при накоплении реальных данных пересмотреть _SCORE_WEIGHTS
# и пороги lo/hi в _compute_extended_metrics. Согласовано с владельцем
# 2026-04-23.
# ═══════════════════════════════════════════════════════════════════════════


# Веса Score (сумма = 1.00). Можно откалибровать по реальным данным.
# Метрики "выше baseline":
#   - above_bl: локальный baseline (2ч до вброса) — "была ли реакция на вброс?"
#   - above_gl: глобальный baseline (медиана за период) — "держится ли выше среднего?"
# Метрики абсолютного уровня (решают проблему "установившегося режима"):
#   - abs_dp: абсолютный уровень ΔP — "высокий ΔP = хорошо независимо от реакции"
#   - q_level: уровень дебита — "высокий Q = хорошо"
_SCORE_WEIGHTS = {
    # Метрики "реакции" — снижены, т.к. при установившемся режиме реакция минимальна
    "peak":     0.08,   # прирост пика ΔP
    "plateau":  0.08,   # длительность плато
    "decay_t":  0.08,   # время спада
    "decay_v":  0.10,   # скорость спада (инвертирована)
    "resp":     0.06,   # время отклика (инвертировано)
    "rise":     0.03,   # скорость роста
    "util":     0.03,   # утилизация данных
    "above_bl": 0.11,   # % времени ΔP ≥ local baseline
    "above_gl": 0.13,   # % времени ΔP ≥ global baseline
    # Метрики абсолютного уровня — УВЕЛИЧЕНЫ (30% суммарно)
    "abs_dp":   0.18,   # абсолютный уровень ΔP (5-8 кгс/см² = хорошо)
    "q_level":  0.12,   # уровень дебита (30-50 тыс.м³/сут = хорошо)
}


def _norm(value: Optional[float], lo: float, hi: float) -> float:
    """Нормализация в [0..1] с обрезанием за границы."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return 0.0
    if hi <= lo:
        return 0.0
    return float(max(0.0, min(1.0, (value - lo) / (hi - lo))))


def _compute_extended_metrics(
    segments: list[dict],
    baseline_dp: Optional[float],
    dp_smoothed: pd.Series,
    utilisation_pct: Optional[float] = None,
    global_baseline_dp: Optional[float] = None,
    rolling_baseline_dp: Optional[float] = None,
    avg_flow_rate: Optional[float] = None,
    cfg: Optional[ReagentAnalysisConfig] = None,
    # Индивидуальные baseline-ы скважины (из customer_baseline)
    observation_dp: Optional[float] = None,  # ΔP наблюдения = МИНИМУМ
    adaptation_dp: Optional[float] = None,   # ΔP адаптации = ОПТИМУМ
    observation_q: Optional[float] = None,   # Q наблюдения
    adaptation_q: Optional[float] = None,    # Q адаптации
) -> dict:
    """Расширенные метрики реагента + сводный Score (0..100).

    Параметры
    ---------
    segments    — выход _detect_segments (список, отсортирован по времени)
    baseline_dp — медиана ΔP в pre-window (локальный baseline, 2ч до вброса)
    dp_smoothed — сглаженная серия ΔP внутри ИРВ (для peak)
    utilisation_pct — M5
    global_baseline_dp — медиана ΔP за весь период (глобальный baseline)
    rolling_baseline_dp — медиана ΔP за N дней ДО вброса (скользящий baseline).
        Решает проблему "установившегося режима": если предыдущие вбросы подняли ΔP
        и текущий вброс ПОДДЕРЖИВАЕТ уровень, above_rolling_pct будет высоким
        и сработает бонус за стабильность.
    avg_flow_rate — средний дебит за ИРВ (тыс.м³/сут) для метрики q_level
    cfg — конфиг с порогами стабильности (если None — используется DEFAULT_CONFIG)
    observation_dp — ΔP из этапа наблюдения скважины (МИНИМУМ, до реагентов)
    adaptation_dp — ΔP из этапа адаптации скважины (ОПТИМУМ, цель)
    observation_q — Q из этапа наблюдения
    adaptation_q — Q из этапа адаптации
    """
    if cfg is None:
        cfg = DEFAULT_CONFIG
    rises    = [s for s in segments if s.get("type") == "rise"]
    plateaus = [s for s in segments if s.get("type") == "plateau"]
    decays   = [s for s in segments if s.get("type") == "decay"]

    # T_resp — час до начала первого rise (если есть). Если первый сегмент —
    # rise и start_hours≤0, считаем T_resp=0.
    response_time = None
    if rises:
        response_time = max(0.0, float(rises[0]["start_hours"]))

    # ΔP_peak gain — относительно baseline (если baseline неизвестен, считаем 0).
    peak_dp = None
    peak_dp_gain = None
    avg_dp = None  # средний ΔP за ИРВ (для метрики abs_dp)
    if dp_smoothed is not None and len(dp_smoothed) > 0:
        try:
            peak_dp = float(dp_smoothed.max())
            avg_dp = float(dp_smoothed.mean())  # НОВОЕ: средний ΔP
            if baseline_dp is not None:
                peak_dp_gain = round(peak_dp - float(baseline_dp), 3)
            else:
                peak_dp_gain = round(peak_dp, 3)
            peak_dp = round(peak_dp, 3)
            avg_dp = round(avg_dp, 3)
        except Exception:
            pass

    # V_rise — slope первого rise.
    rise_slope = round(float(rises[0]["slope"]), 4) if rises else None

    # T_plateau, T_decay — сумма длительностей.
    plateau_total = round(sum(float(s["duration_hours"]) for s in plateaus), 2) if plateaus else 0.0
    decay_total   = round(sum(float(s["duration_hours"]) for s in decays), 2) if decays else 0.0

    # V_decay — взвешенный по длительности средний |slope|.
    decay_v_abs = None
    if decays:
        total_w = sum(float(s["duration_hours"]) for s in decays)
        if total_w > 0:
            decay_v_abs = round(
                sum(abs(float(s["slope"])) * float(s["duration_hours"])
                    for s in decays) / total_w,
                4,
            )

    # T_effect — от вброса до конца последнего decay (или последнего сегмента).
    effect_total = None
    if segments:
        effect_total = round(float(segments[-1]["end_hours"]), 2)

    # above_baseline_pct — % времени, когда ΔP ≥ baseline (не упало ниже baseline = хорошо)
    above_baseline_pct = None
    if dp_smoothed is not None and len(dp_smoothed) > 0 and baseline_dp is not None:
        above_mask = dp_smoothed >= baseline_dp
        above_baseline_pct = round(100.0 * above_mask.sum() / len(above_mask), 1)

    # above_global_pct — % времени, когда ΔP ≥ global_baseline
    # Показывает: "держится ли ΔP выше среднего по всему периоду?"
    # Решает проблему "накопленного эффекта": если предыдущий вброс поднял ΔP
    # и оно не упало, следующий вброс будет иметь высокий baseline — и локальная
    # реакция (peak_dp_gain) будет низкой. Но above_global_pct покажет, что ΔP
    # всё равно высокое относительно среднего по скважине.
    above_global_pct = None
    if dp_smoothed is not None and len(dp_smoothed) > 0 and global_baseline_dp is not None:
        above_global_mask = dp_smoothed >= global_baseline_dp
        above_global_pct = round(100.0 * above_global_mask.sum() / len(above_global_mask), 1)

    # above_rolling_pct — % времени, когда ΔP ≥ rolling_baseline_7d
    # Rolling baseline = медиана ΔP за 7 дней ДО вброса.
    # Решает проблему "установившегося режима": если предыдущие вбросы подняли ΔP
    # и текущий вброс ПОДДЕРЖИВАЕТ уровень (нет роста, но нет и спада), это хорошо.
    above_rolling_pct = None
    if dp_smoothed is not None and len(dp_smoothed) > 0 and rolling_baseline_dp is not None:
        above_rolling_mask = dp_smoothed >= rolling_baseline_dp
        above_rolling_pct = round(100.0 * above_rolling_mask.sum() / len(above_rolling_mask), 1)

    # ── Score: нормализуем + взвешенно складываем ──
    n_peak     = _norm(peak_dp_gain, 0.0, 3.0)
    n_plat     = _norm(plateau_total, 0.0, 6.0)
    n_decay_t  = _norm(decay_total, 0.0, 12.0)
    n_decay_v  = 1.0 - _norm(decay_v_abs, 0.0, 1.0)   # инвертируем
    n_resp     = 1.0 - _norm(response_time, 0.0, 2.0) # инвертируем
    n_rise     = _norm(rise_slope, 0.0, 1.0)
    n_util     = _norm(utilisation_pct, 0.0, 100.0)
    n_above_bl = _norm(above_baseline_pct, 0.0, 100.0)  # 100% = всё время выше local baseline
    n_above_gl = _norm(above_global_pct, 0.0, 100.0)    # 100% = всё время выше global baseline

    # МЕТРИКИ АБСОЛЮТНОГО УРОВНЯ (индивидуальные пороги скважины)
    # Используем baseline-ы скважины вместо фиксированных порогов:
    #   observation_dp = МИНИМУМ (без реагентов)
    #   adaptation_dp = ОПТИМУМ (цель после адаптации)
    # Если baseline не задан — fallback на config-пороги.
    dp_lo = observation_dp if observation_dp is not None else cfg.absolute_dp_good
    dp_hi = adaptation_dp if adaptation_dp is not None else cfg.absolute_dp_excellent
    # Если dp_hi < dp_lo (нет данных адаптации) — используем dp_lo * 2 как оптимум
    if dp_hi is not None and dp_lo is not None and dp_hi <= dp_lo:
        dp_hi = dp_lo * 2.0
    n_abs_dp = _norm(avg_dp, dp_lo, dp_hi)

    q_lo = observation_q if observation_q is not None else cfg.q_level_good
    q_hi = adaptation_q if adaptation_q is not None else cfg.q_level_excellent
    if q_hi is not None and q_lo is not None and q_hi <= q_lo:
        q_hi = q_lo * 1.5
    n_q_level = _norm(avg_flow_rate, q_lo, q_hi)

    w = _SCORE_WEIGHTS

    # ═══════════════════════════════════════════════════════════════════════════
    # РАЗДЕЛЕНИЕ: Реакция на вброс vs Эффективность применения
    # ═══════════════════════════════════════════════════════════════════════════
    #
    # 1) РЕАКЦИЯ — насколько выражен немедленный отклик после вброса:
    #    - peak (прирост пика ΔP)
    #    - rise (скорость роста)
    #    - resp (время отклика — быстрый лучше)
    #    На устоявшемся режиме реакция может быть "умеренной" — это нормально.
    #
    # 2) ЭФФЕКТИВНОСТЬ — способность удерживать ΔP высоко относительно
    #    observation/adaptation baselines и сохранять со временем:
    #    - abs_dp (уровень ΔP vs baselines скважины)
    #    - above_bl, above_gl (% времени выше baselines)
    #    - q_level (уровень дебита)
    #    - stability_bonus (удержание без спада)
    #
    # Реагент может иметь: "умеренная реакция" + "высокая эффективность" — это OK!
    # ═══════════════════════════════════════════════════════════════════════════

    # -- Подсчёт: Реакция на вброс (0-100) --
    # Веса пересчитаны на сумму = 1 для этих метрик
    reaction_raw = (
        w["peak"] * n_peak
        + w["rise"] * n_rise
        + w["resp"] * n_resp
    )
    reaction_sum = w["peak"] + w["rise"] + w["resp"]  # нормировка
    reaction_score = 100.0 * (reaction_raw / reaction_sum) if reaction_sum > 0 else 50.0

    # Категория реакции (описательная, без негатива)
    if reaction_score >= 70:
        reaction_category = "выраженная"      # чёткий пик, быстрый отклик
    elif reaction_score >= 40:
        reaction_category = "умеренная"       # есть реакция, но не яркая
    else:
        reaction_category = "слабо выраженная"  # минимальный немедленный отклик

    # -- Подсчёт: Эффективность применения (0-100) --
    effectiveness_raw = (
        w["abs_dp"] * n_abs_dp
        + w["above_bl"] * n_above_bl
        + w["above_gl"] * n_above_gl
        + w["q_level"] * n_q_level
    )
    effectiveness_sum = w["abs_dp"] + w["above_bl"] + w["above_gl"] + w["q_level"]
    effectiveness_score_base = 100.0 * (effectiveness_raw / effectiveness_sum) if effectiveness_sum > 0 else 50.0

    # -- Бонус за стабильное удержание (добавляется к эффективности) --
    stability_bonus_val = 0.0
    is_stable_hold = False
    if above_rolling_pct is not None and above_rolling_pct >= cfg.stability_above_rolling_pct:
        no_fast_decay = (decay_v_abs is None or decay_v_abs < cfg.stability_max_decay_v)
        if no_fast_decay:
            stability_bonus_val = cfg.stability_bonus_base  # +15
            dp_threshold = observation_dp if observation_dp is not None else cfg.absolute_dp_good
            if avg_dp is not None and avg_dp >= dp_threshold:
                stability_bonus_val += cfg.stability_bonus_high_dp  # +15 = итого +30
            is_stable_hold = True

    effectiveness_score = min(100.0, effectiveness_score_base + stability_bonus_val)

    # Категория эффективности (главный показатель!)
    if effectiveness_score >= 70:
        effectiveness_category = "высокая"    # ΔP на уровне адаптации, стабильно
    elif effectiveness_score >= 50:
        effectiveness_category = "хорошая"    # выше наблюдения, близко к адаптации
    elif effectiveness_score >= 30:
        effectiveness_category = "средняя"    # работает, но не оптимально
    else:
        effectiveness_category = "низкая"     # ΔP ниже ожиданий

    # -- Общий Score (комбинированный, для совместимости) --
    score = 100.0 * (
        w["peak"]     * n_peak
        + w["plateau"]  * n_plat
        + w["decay_t"]  * n_decay_t
        + w["decay_v"]  * n_decay_v
        + w["resp"]     * n_resp
        + w["rise"]     * n_rise
        + w["util"]     * n_util
        + w["above_bl"] * n_above_bl
        + w["above_gl"] * n_above_gl
        + w["abs_dp"]   * n_abs_dp
        + w["q_level"]  * n_q_level
    )
    score = min(100.0, score + stability_bonus_val)

    # Общая категория (для совместимости)
    if score >= 60:
        category = "good"
    elif score >= 35:
        category = "average"
    else:
        category = "low"

    # Краткий вывод
    parts: list[str] = []
    if is_stable_hold:
        parts.append("стабильное удержание 🟢")
    if response_time is not None:
        parts.append(
            f"отклик {response_time:.1f}ч"
            + (" (быстрый)" if response_time <= 0.5 else
               " (медленный)" if response_time > 1.5 else "")
        )
    if peak_dp_gain is not None:
        parts.append(f"пик ΔP +{peak_dp_gain:.2f} кгс/см²")
    if plateau_total > 0:
        parts.append(f"плато {plateau_total:.1f}ч")
    if decay_total > 0 and decay_v_abs is not None:
        parts.append(
            f"спад {decay_total:.1f}ч (|v|={decay_v_abs:.3f}/ч"
            + (", медленный)" if decay_v_abs < 0.2 else
               ", быстрый)" if decay_v_abs > 0.5 else ")")
        )
    summary = "; ".join(parts) if parts else "недостаточно данных"

    return {
        "response_time_h":    response_time,
        "peak_dp":            peak_dp,
        "peak_dp_gain":       peak_dp_gain,
        "avg_dp":             avg_dp,           # НОВОЕ: средний ΔP за ИРВ
        "avg_flow_rate":      avg_flow_rate,    # НОВОЕ: средний Q за ИРВ
        "rise_slope":         rise_slope,
        "plateau_total_h":    plateau_total,
        "decay_total_h":      decay_total,
        "decay_v_abs":        decay_v_abs,
        "effect_total_h":     effect_total,
        "above_baseline_pct": above_baseline_pct,  # % времени ≥ local baseline
        "above_global_pct":   above_global_pct,    # % времени ≥ global baseline
        "above_rolling_pct":  above_rolling_pct,   # % времени ≥ rolling baseline
        "stability_bonus":    stability_bonus_val, # бонус если стабильное удержание
        "is_stable_hold":     is_stable_hold,      # флаг "стабильное удержание"
        "score":              round(score, 1),
        "category":           category,
        # НОВОЕ: Раздельные оценки реакции и эффективности
        "reaction_score":     round(reaction_score, 1),
        "reaction_category":  reaction_category,      # выраженная / умеренная / слабо выраженная
        "effectiveness_score": round(effectiveness_score, 1),
        "effectiveness_category": effectiveness_category,  # высокая / хорошая / средняя / низкая
        "summary":            summary,
        # Нормализованные значения — для возможной отладки/тюнинга (11 метрик)
        "normalized": {
            "peak":     round(n_peak, 3),
            "plateau":  round(n_plat, 3),
            "decay_t":  round(n_decay_t, 3),
            "decay_v":  round(n_decay_v, 3),
            "resp":     round(n_resp, 3),
            "rise":     round(n_rise, 3),
            "util":     round(n_util, 3),
            "above_bl": round(n_above_bl, 3),
            "above_gl": round(n_above_gl, 3),
            "abs_dp":   round(n_abs_dp, 3),
            "q_level":  round(n_q_level, 3),
        },
        # Индивидуальные пороги скважины (для отладки/UI)
        "well_thresholds": {
            "dp_lo": round(dp_lo, 2) if dp_lo else None,  # observation_dp (min)
            "dp_hi": round(dp_hi, 2) if dp_hi else None,  # adaptation_dp (opt)
            "q_lo": round(q_lo, 1) if q_lo else None,     # observation_q (min)
            "q_hi": round(q_hi, 1) if q_hi else None,     # adaptation_q (opt)
        },
    }


# ---------------------------------------------------------------------------
# Подготовка ΔP кривой для графика (прореженная)
# ---------------------------------------------------------------------------

def _build_dp_curve(
    df_irv: pd.DataFrame,
    event_time: datetime,
    smoothing_window: int = 15,
    max_points: int = 500,
) -> Optional[dict]:
    """
    Строит кривую ΔP для графика.
    Возвращает {hours_from_injection: [...], dp: [...], dp_smooth: [...]}.
    Ось X — часы от момента вброса (может быть отрицательной для pre-window).
    """
    dp_series = df_irv[["p_tube", "p_line"]].dropna()
    if dp_series.empty:
        return None

    dp_raw = dp_series["p_tube"] - dp_series["p_line"]
    dp_smooth = dp_raw.rolling(window=smoothing_window, min_periods=1, center=True).mean()

    # Прореживание если слишком много точек
    step = max(1, len(dp_raw) // max_points)
    dp_raw_s = dp_raw.iloc[::step]
    dp_smooth_s = dp_smooth.iloc[::step]

    hours = [(t - event_time).total_seconds() / 3600.0 for t in dp_raw_s.index]

    return {
        "hours_from_injection": [round(h, 3) for h in hours],
        "dp": [_safe_float(v) for v in dp_raw_s.values],
        "dp_smooth": [_safe_float(v) for v in dp_smooth_s.values],
    }


# ---------------------------------------------------------------------------
# Расчёт метрик для одного ИРВ
# ---------------------------------------------------------------------------

def _prepare_period_pressure(
    well_id: int,
    period_start: datetime,
    period_end: datetime,
) -> pd.DataFrame:
    """
    Загружает и подготавливает давление ОДИН раз на весь период.

    Делает: SQL → удаление LoRa false-zeros → активные маски →
    clean_pressure → smooth_pressure (SavGol).

    Используется в analyze_reagent_effectiveness как замена
    N+1 загрузки внутри цикла по вбросам.

    Возвращает DataFrame с колонками p_tube, p_line (+ _raw),
    индекс = measured_at (UTC). Пустой DF если нет данных.
    """
    df = get_pressure_data(
        well_id,
        start=period_start.isoformat(),
        end=period_end.isoformat(),
    )
    if df.empty:
        return df

    # LoRa false-zeros → NaN (SMOD-PT-60 ~4% даёт 0.0 вместо реального).
    df["p_tube"] = df["p_tube"].where(df["p_tube"] > 0)
    df["p_line"] = df["p_line"].where(df["p_line"] > 0)

    # Все active маски за период.
    masks = load_active_masks(well_id, period_start, period_end)
    if masks:
        df, _ = apply_masks(df, masks)

    # Единый pipeline: clean → smooth (Savitzky-Golay 2 прохода).
    df = clean_pressure(df)
    df = smooth_pressure(df)
    return df


def _compute_irv_metrics_from_df(
    df_full: pd.DataFrame,
    inj: ReagentInjection,
    t_start: datetime,
    t_end: datetime,
    choke_mm: Optional[float],
    flow_cfg: FlowRateConfig,
    cfg: ReagentAnalysisConfig,
) -> tuple[IRVMetrics, Optional[pd.DataFrame]]:
    """
    Рассчитывает M1-M5 для одного ИРВ из УЖЕ ПОДГОТОВЛЕННОГО давления.

    df_full должен быть результатом _prepare_period_pressure (или
    эквивалентного pipeline) и содержать pre-window + ИРВ.

    Не делает SQL и не вызывает clean/smooth — только slice + расчёты.
    """
    metrics = IRVMetrics()

    duration_hours = (t_end - t_start).total_seconds() / 3600.0

    if df_full is None or df_full.empty:
        metrics.invalid_reason = "нет данных давления"
        return metrics, None

    # Slice интересующего диапазона: pre-window + ИРВ
    pre_start = inj.event_time - timedelta(hours=cfg.pre_window_hours)
    df_full = df_full.loc[pre_start:t_end]
    if df_full.empty:
        metrics.invalid_reason = "нет данных давления"
        return metrics, None

    # --- Baseline ΔP (pre-window) ---
    pre_end = inj.event_time
    df_pre = df_full.loc[:pre_end]
    df_pre_valid = df_pre.dropna(subset=["p_tube", "p_line"])
    df_pre_valid = df_pre_valid[
        (df_pre_valid["p_tube"] > df_pre_valid["p_line"])
        & ((df_pre_valid["p_tube"] - df_pre_valid["p_line"]) > 0.1)
    ]
    baseline_flow_rate: Optional[float] = None
    if not df_pre_valid.empty:
        baseline_dp = float(np.median(df_pre_valid["p_tube"] - df_pre_valid["p_line"]))
        # Рассчитываем baseline_flow_rate (расход при baseline ΔP)
        if choke_mm is not None and choke_mm > 0:
            df_pre_calc = calculate_flow_rate(df_pre_valid.copy(), choke_mm, flow_cfg)
            baseline_flow_rate = float(df_pre_calc["flow_rate"].median())
            metrics.baseline_flow_rate = round(baseline_flow_rate, 4)
    else:
        baseline_dp = None
    metrics.baseline_dp = baseline_dp

    # --- Данные ИРВ (после grace) ---
    df_irv = df_full.loc[t_start:t_end]
    if df_irv.empty:
        metrics.invalid_reason = "нет данных давления в интервале ИРВ"
        return metrics, df_full

    # Фильтрация: p_tube > p_line AND ΔP > 0.1 AND оба NOT NULL
    df_valid = df_irv.dropna(subset=["p_tube", "p_line"])
    df_valid = df_valid[
        (df_valid["p_tube"] > df_valid["p_line"])
        & ((df_valid["p_tube"] - df_valid["p_line"]) > 0.1)
    ]

    metrics.data_points = len(df_valid)
    if df_valid.empty:
        metrics.invalid_reason = "нет валидных точек (после фильтрации ΔP)"
        return metrics, df_full

    # --- M5: Коэффициент использования ---
    total_minutes = duration_hours * 60.0
    # «Рабочие минуты» = количество валидных точек (≈1 точка/мин)
    working_minutes = len(df_valid)
    metrics.utilisation_pct = min(100.0, (working_minutes / max(total_minutes, 1)) * 100.0)

    # --- M3: Прирост ΔP ---
    dp_values = (df_valid["p_tube"] - df_valid["p_line"]).values
    avg_dp = float(np.median(dp_values))
    metrics.avg_dp = avg_dp
    if baseline_dp is not None:
        metrics.dp_gain = round(avg_dp - baseline_dp, 3)

    # --- M4: Продолжительность эффекта ---
    # Ищем максимальный непрерывный блок, где ΔP >= baseline + threshold.
    # Реагент может подействовать не сразу → ищем первое превышение,
    # потом считаем до момента падения ниже порога.
    if baseline_dp is not None:
        threshold = baseline_dp + cfg.dp_effect_threshold
        dp_series = df_irv[["p_tube", "p_line"]].dropna()
        if not dp_series.empty:
            dp_rolling = (
                (dp_series["p_tube"] - dp_series["p_line"])
                .rolling(window=cfg.smoothing_window_min, min_periods=1)
                .mean()
            )
            above = dp_rolling >= threshold

            if above.any():
                # Находим первый момент превышения порога
                first_above_idx = above[above].index[0]
                # От этого момента ищем первое падение ниже порога
                after_rise = above.loc[first_above_idx:]
                below_after = after_rise[~after_rise]
                if len(below_after) > 0:
                    end_effect = below_after.index[0]
                else:
                    end_effect = dp_rolling.index[-1]
                effect_minutes = (end_effect - first_above_idx).total_seconds() / 60.0
                metrics.effect_duration_hours = round(effect_minutes / 60.0, 2)
            else:
                metrics.effect_duration_hours = 0.0

    # --- dp_area: Относительный эффект (площадь под кривой выше baseline) ---
    # dp_area = dp_gain × effect_duration_hours (атм·ч)
    if metrics.dp_gain is not None and metrics.effect_duration_hours is not None:
        metrics.dp_area = round(metrics.dp_gain * metrics.effect_duration_hours, 4)

    # --- Фазовый анализ ΔP ---
    metrics.phases = _analyze_dp_phases(df_irv, baseline_dp, cfg)

    # --- M1: Накопленный дебит ---
    if choke_mm is not None and choke_mm > 0:
        df_calc = calculate_flow_rate(df_valid.copy(), choke_mm, flow_cfg)
        df_calc = calculate_cumulative(df_calc)
        q_cum = float(df_calc["cumulative_flow"].iloc[-1])
        metrics.q_cumulative = round(q_cum, 4)
        metrics.avg_flow_rate = round(float(df_calc["flow_rate"].mean()), 4)

        # --- M2: Q_cum / qty ---
        if inj.qty is not None and inj.qty > 0:
            metrics.q_per_unit = round(q_cum / inj.qty, 4)

        # --- DELTA_Q: Дополнительный дебит от реагента ---
        # delta_q = Q_факт - Q_baseline_expected
        # Q_baseline_expected = baseline_flow_rate (тыс.м³/сут) × duration_hours / 24
        if baseline_flow_rate is not None and baseline_flow_rate > 0:
            q_baseline_expected = baseline_flow_rate * (duration_hours / 24.0)
            delta_q = q_cum - q_baseline_expected
            metrics.delta_q = round(delta_q, 4)
            if inj.qty is not None and inj.qty > 0:
                metrics.delta_q_per_unit = round(delta_q / inj.qty, 4)

    return metrics, df_full


def _compute_irv_metrics(
    well_id: int,
    inj: ReagentInjection,
    t_start: datetime,
    t_end: datetime,
    choke_mm: Optional[float],
    flow_cfg: FlowRateConfig,
    cfg: ReagentAnalysisConfig,
) -> tuple[IRVMetrics, Optional[pd.DataFrame]]:
    """
    Совместимая обёртка: загружает давление + маски + clean/smooth для ОДНОГО ИРВ
    и считает метрики. Используется в `get_irv_detail` (детальный popup для
    одного вброса).

    Для массового анализа (analyze_reagent_effectiveness) используется связка
    `_prepare_period_pressure` + `_compute_irv_metrics_from_df`, которая
    загружает давление ОДИН раз на весь период.
    """
    pre_start = inj.event_time - timedelta(hours=cfg.pre_window_hours)
    df_full = _prepare_period_pressure(well_id, pre_start, t_end)
    if df_full is None or df_full.empty:
        return IRVMetrics(invalid_reason="нет данных давления"), None
    return _compute_irv_metrics_from_df(
        df_full, inj, t_start, t_end, choke_mm, flow_cfg, cfg,
    )


# ---------------------------------------------------------------------------
# M6: Тренд деградации
# ---------------------------------------------------------------------------

def _compute_degradation(
    irv_results: list[IRVResult],
    min_count: int = 5,
) -> Optional[float]:
    """
    Линейный тренд M2 по порядковому номеру вброса.
    Возвращает наклон (отрицательный = деградация) или None если мало данных.
    """
    values = [
        r.metrics.q_per_unit
        for r in irv_results
        if r.metrics.q_per_unit is not None
        and r.metrics.utilisation_pct is not None
        and r.metrics.utilisation_pct >= 50.0
    ]
    if len(values) < min_count:
        return None

    x = np.arange(len(values), dtype=float)
    y = np.array(values, dtype=float)
    # Линейная регрессия: y = a*x + b
    coeffs = np.polyfit(x, y, 1)
    slope = float(coeffs[0])
    return round(slope, 6)


# ---------------------------------------------------------------------------
# Score и шкала
# ---------------------------------------------------------------------------

LEVEL_NAMES = {
    5: "Высокая",
    4: "Хорошая",
    3: "Средняя",
    2: "Умеренная",        # было: Слабая
    1: "Неявная реакция",  # было: Не работает (смягчено по требованию)
}


def _score_to_level(score: float) -> int:
    if score >= 0.80:
        return 5
    if score >= 0.60:
        return 4
    if score >= 0.40:
        return 3
    if score >= 0.20:
        return 2
    return 1


def _normalize_values(values: list[float]) -> list[float]:
    """Нормализация в [0, 1]."""
    if not values:
        return []
    vmin, vmax = min(values), max(values)
    rng = vmax - vmin
    if rng < 1e-9:
        return [0.5] * len(values)
    return [(v - vmin) / rng for v in values]


def _compute_scores(
    irv_by_reagent: dict[str, list[IRVResult]],
    cfg: ReagentAnalysisConfig,
) -> list[ReagentScore]:
    """
    Рассчитывает Score для каждого реагента на основе его ИРВ.

    Формула Score (3 компонента + коэффициент надёжности):
      raw_score = dp_area × 0.5 + above_baseline × 0.3 + Q/шт × 0.2
      confidence = min(1.0, valid_count / 5)
      Score = raw_score × confidence

    Метрики:
    - dp_area (50%): ΔP_gain × duration (атм·ч) — "площадь эффекта"
    - above_baseline (30%): % времени ΔP ≥ local baseline (2ч до вброса) — "подъём и удержание"
    - Q/шт (20%): прирост дебита на единицу реагента — "удельная эффективность"

    Коэффициент надёжности (confidence):
    - Реагенты с < 5 валидных ИРВ получают штраф: Score × (valid_count / 5)
    - Это предотвращает завышение оценки при малой выборке
    """
    # Собираем медианные значения по каждому реагенту
    reagent_medians: dict[str, dict] = {}
    for reagent, irvs in irv_by_reagent.items():
        valid = [
            r for r in irvs
            if r.metrics.utilisation_pct is not None
            and r.metrics.utilisation_pct >= cfg.min_utilisation_pct
        ]
        m2_vals = [r.metrics.q_per_unit for r in valid if r.metrics.q_per_unit is not None]
        m3_vals = [r.metrics.dp_gain for r in valid if r.metrics.dp_gain is not None]
        m4_vals = [r.metrics.effect_duration_hours for r in valid if r.metrics.effect_duration_hours is not None]
        # dp_area = dp_gain × duration
        dp_area_vals = [r.metrics.dp_area for r in valid if r.metrics.dp_area is not None]
        # above_baseline_pct из extended (% времени ≥ local baseline 2ч до вброса)
        above_bl_vals = [
            r.extended.get("above_baseline_pct")
            for r in valid
            if r.extended.get("above_baseline_pct") is not None
        ]
        # НОВОЕ: reaction_score и effectiveness_score из extended
        reaction_vals = [
            r.extended.get("reaction_score")
            for r in valid
            if r.extended.get("reaction_score") is not None
        ]
        effectiveness_vals = [
            r.extended.get("effectiveness_score")
            for r in valid
            if r.extended.get("effectiveness_score") is not None
        ]

        reagent_medians[reagent] = {
            "valid_count": len(valid),
            "total_count": len(irvs),
            "m2_median": float(np.median(m2_vals)) if m2_vals else None,
            "m3_median": float(np.median(m3_vals)) if m3_vals else None,
            "m4_median": float(np.median(m4_vals)) if m4_vals else None,
            "dp_area_median": float(np.median(dp_area_vals)) if dp_area_vals else None,
            "above_bl_median": float(np.median(above_bl_vals)) if above_bl_vals else None,
            "m2_vals": m2_vals,
            # НОВОЕ
            "reaction_median": float(np.median(reaction_vals)) if reaction_vals else None,
            "effectiveness_median": float(np.median(effectiveness_vals)) if effectiveness_vals else None,
        }

    # Нормализация метрик по всем реагентам
    all_m3 = [v["m3_median"] for v in reagent_medians.values() if v["m3_median"] is not None]
    all_m4 = [v["m4_median"] for v in reagent_medians.values() if v["m4_median"] is not None]
    all_m2 = [v["m2_median"] for v in reagent_medians.values() if v["m2_median"] is not None]
    all_dp_area = [v["dp_area_median"] for v in reagent_medians.values() if v["dp_area_median"] is not None]
    all_above_bl = [v["above_bl_median"] for v in reagent_medians.values() if v["above_bl_median"] is not None]

    norm_m3 = dict(zip(
        [r for r, v in reagent_medians.items() if v["m3_median"] is not None],
        _normalize_values(all_m3),
    ))
    norm_m4 = dict(zip(
        [r for r, v in reagent_medians.items() if v["m4_median"] is not None],
        _normalize_values(all_m4),
    ))
    norm_m2 = dict(zip(
        [r for r, v in reagent_medians.items() if v["m2_median"] is not None],
        _normalize_values(all_m2),
    ))
    norm_dp_area = dict(zip(
        [r for r, v in reagent_medians.items() if v["dp_area_median"] is not None],
        _normalize_values(all_dp_area),
    ))
    norm_above_bl = dict(zip(
        [r for r, v in reagent_medians.items() if v["above_bl_median"] is not None],
        _normalize_values(all_above_bl),
    ))

    results = []
    for reagent, irvs in irv_by_reagent.items():
        med = reagent_medians[reagent]
        flags: list[str] = []

        # Score: dp_area (50%) + above_baseline (30%) + Q/шт (20%)
        s_dp_area = norm_dp_area.get(reagent, 0.0) * 0.5
        s_above_bl = norm_above_bl.get(reagent, 0.0) * 0.3
        s_m2 = norm_m2.get(reagent, 0.0) * 0.2
        raw_score = s_dp_area + s_above_bl + s_m2

        # Коэффициент надёжности: штраф за малое число валидных ИРВ
        # confidence = min(1.0, valid_count / 5)
        MIN_RELIABLE_COUNT = 5
        confidence = min(1.0, med["valid_count"] / MIN_RELIABLE_COUNT)
        score = round(raw_score * confidence, 4)

        # Флаги
        if med["valid_count"] < MIN_RELIABLE_COUNT:
            flags.append("мало данных")
        if med["m2_vals"] and len(med["m2_vals"]) >= 3:
            cv = float(np.std(med["m2_vals"]) / max(np.mean(med["m2_vals"]), 1e-9))
            if cv > 0.5:
                flags.append("нестабильный")

        degradation = _compute_degradation(irvs)
        if degradation is not None and degradation < 0:
            m2_med = med["m2_median"] or 1.0
            if abs(degradation) > 0.1 * abs(m2_med):
                flags.append("деградация")

        # Определяем choke_mm (одинаковый для всех ИРВ в группе)
        choke = irvs[0].choke_mm if irvs else None

        level = _score_to_level(score)

        # НОВОЕ: категории реакции и эффективности
        reaction_med = med.get("reaction_median")
        effectiveness_med = med.get("effectiveness_median")

        # Категория реакции (на основе медианного reaction_score 0-100)
        reaction_cat = None
        if reaction_med is not None:
            if reaction_med >= 70:
                reaction_cat = "выраженная"
            elif reaction_med >= 40:
                reaction_cat = "умеренная"
            else:
                reaction_cat = "слабо выраженная"

        # Категория эффективности (на основе медианного effectiveness_score 0-100)
        effectiveness_cat = None
        if effectiveness_med is not None:
            if effectiveness_med >= 70:
                effectiveness_cat = "высокая"
            elif effectiveness_med >= 50:
                effectiveness_cat = "хорошая"
            elif effectiveness_med >= 30:
                effectiveness_cat = "средняя"
            else:
                effectiveness_cat = "низкая"

        results.append(ReagentScore(
            reagent=reagent,
            choke_mm=choke,
            irv_count=med["total_count"],
            valid_irv_count=med["valid_count"],
            score=score,
            level=level,
            level_name=LEVEL_NAMES[level],
            median_q_per_unit=med["m2_median"],
            median_dp_gain=med["m3_median"],
            median_effect_hours=med["m4_median"],
            median_dp_area=med["dp_area_median"],
            median_above_baseline=med["above_bl_median"],
            degradation_slope=degradation,
            flags=flags,
            # НОВОЕ
            reaction_score=reaction_med,
            reaction_category=reaction_cat,
            effectiveness_score=effectiveness_med,
            effectiveness_category=effectiveness_cat,
        ))

    # Сортируем по Score убыванию
    results.sort(key=lambda s: s.score, reverse=True)
    return results


# ---------------------------------------------------------------------------
# Основная функция: полный анализ
# ---------------------------------------------------------------------------

def analyze_reagent_effectiveness(
    well_id: int,
    period_start: datetime,
    period_end: datetime,
    cfg: ReagentAnalysisConfig = DEFAULT_CONFIG,
    include_pressure_data: bool = False,
) -> dict:
    """
    Полный анализ эффективности реагентов для скважины.

    Возвращает dict:
    {
        "well_id": int,
        "period": {"start": str, "end": str},
        "config": {...},
        "choke_mm": float | None,
        "injections_total": int,
        "merged_injections": int,
        "irv_results": [...],   # список ИРВ с метриками
        "scores": [...],        # Score по реагентам
        "best_reagent": {...},  # лучший реагент
        "warnings": [...],
    }
    """
    warnings: list[str] = []

    # --- 1. Получаем штуцер ---
    choke_mm = get_choke_mm(well_id)
    if choke_mm is None:
        warnings.append("Штуцер не найден — M1/M2 (дебит) не будут рассчитаны")

    # --- 2. Получаем вбросы реагента ---
    raw_injections = _get_reagent_injections(well_id, period_start, period_end)
    if not raw_injections:
        return {
            "well_id": well_id,
            "period": {"start": period_start.isoformat(), "end": period_end.isoformat()},
            "config": _cfg_to_dict(cfg),
            "choke_mm": choke_mm,
            "injections_total": 0,
            "merged_injections": 0,
            "irv_results": [],
            "scores": [],
            "best_reagent": None,
            "best_reagents": [],
            "top_by_reaction": [],
            "top_by_effectiveness": [],
            "warnings": ["Нет вбросов реагента за выбранный период"],
        }

    # --- 3. Группируем близкие вбросы ---
    merge_window = timedelta(hours=cfg.merge_window_hours)
    injections = _merge_injections(raw_injections, merge_window)

    # --- 4. Получаем продувки ---
    purge_times = _get_purge_times(well_id, period_start, period_end)

    # --- 5. Строим границы ИРВ ---
    boundaries = _build_irv_boundaries(injections, purge_times, cfg, period_end)

    # --- 6. FlowRateConfig из baseline сценария ---
    flow_cfg = _get_flow_config(well_id)

    # --- 6a. Подготавливаем давление ОДИН раз на весь период.
    # Раньше это делалось для каждого ИРВ отдельно (N+1 SQL + N×clean+smooth).
    # Теперь: один SQL, одно применение масок, один clean+smooth.
    # Слайсим под каждый ИРВ через df.loc[pre_start:t_end].
    if boundaries:
        _t0 = _time.perf_counter()
        first_inj_time = min(inj.event_time for inj, _, _ in boundaries)
        load_start = first_inj_time - timedelta(hours=cfg.pre_window_hours)
        load_end = max(t_end for _, _, t_end in boundaries)
        df_period = _prepare_period_pressure(well_id, load_start, load_end)
        log.info(
            "reagent_effectiveness: well=%d IRV=%d prepare_period_pressure=%.2fs rows=%d",
            well_id, len(boundaries), _time.perf_counter() - _t0, len(df_period),
        )
    else:
        df_period = pd.DataFrame()

    # --- 6b. Глобальный baseline (медиана ΔP за весь период) ---
    # Используется для метрики above_global_pct: "% времени выше среднего по скважине"
    global_baseline_dp: Optional[float] = None
    if not df_period.empty:
        dp_all = df_period["p_tube"] - df_period["p_line"]
        dp_valid = dp_all.dropna()
        dp_valid = dp_valid[dp_valid > 0.1]  # фильтр false-zeros
        if len(dp_valid) > 0:
            global_baseline_dp = float(np.median(dp_valid))

    # --- 6c. Индивидуальные baseline-ы скважины (observation/adaptation) ---
    # Используются для расчёта n_abs_dp и n_q_level вместо фиксированных порогов.
    # observation_dp = ΔP этапа наблюдения (МИНИМУМ, без реагентов)
    # adaptation_dp = ΔP этапа адаптации (ОПТИМУМ, цель)
    observation_dp, adaptation_dp, observation_q, adaptation_q = _get_well_baselines(well_id)
    log.info(
        "reagent_effectiveness: well=%d baselines: obs_dp=%.2f adapt_dp=%.2f obs_q=%.1f adapt_q=%.1f",
        well_id,
        observation_dp or 0, adaptation_dp or 0,
        observation_q or 0, adaptation_q or 0,
    )

    # --- 7. Рассчитываем метрики для каждого ИРВ ---
    _t_loop = _time.perf_counter()
    irv_results: list[IRVResult] = []
    for inj, t_start, t_end in boundaries:
        duration_hours = (t_end - t_start).total_seconds() / 3600.0
        metrics, df = _compute_irv_metrics_from_df(
            df_period, inj, t_start, t_end,
            choke_mm, flow_cfg, cfg,
        )

        # --- Rolling baseline (Шаг 1) ---
        # Медиана ΔP за N дней ДО вброса (cfg.rolling_baseline_days).
        # Решает проблему "установившегося режима": если предыдущие вбросы подняли ΔP,
        # rolling_baseline растёт → прирост считается относительно долгосрочного тренда.
        rolling_baseline_dp: Optional[float] = None
        if not df_period.empty:
            rolling_start = inj.event_time - timedelta(days=cfg.rolling_baseline_days)
            rolling_end = inj.event_time
            df_rolling = df_period.loc[rolling_start:rolling_end]
            if not df_rolling.empty:
                dp_rolling = df_rolling["p_tube"] - df_rolling["p_line"]
                dp_rolling_valid = dp_rolling.dropna()
                dp_rolling_valid = dp_rolling_valid[dp_rolling_valid > 0.1]
                if len(dp_rolling_valid) > 0:
                    rolling_baseline_dp = float(np.median(dp_rolling_valid))

        # Сегменты + extended (Score) — для сводной таблицы ИРВ.
        segs: list[dict] = []
        ext: dict = {}
        if df is not None and not df.empty:
            df_irv_only = df.loc[t_start:t_end]
            segs = _detect_segments(df_irv_only, inj.event_time)
            dp_smoothed = _smooth_dp_for_display(df_irv_only)
            ext = _compute_extended_metrics(
                segments=segs, baseline_dp=metrics.baseline_dp,
                dp_smoothed=dp_smoothed,
                utilisation_pct=metrics.utilisation_pct,
                global_baseline_dp=global_baseline_dp,
                rolling_baseline_dp=rolling_baseline_dp,
                avg_flow_rate=metrics.avg_flow_rate,
                cfg=cfg,
                # Индивидуальные baseline-ы скважины
                observation_dp=observation_dp,
                adaptation_dp=adaptation_dp,
                observation_q=observation_q,
                adaptation_q=adaptation_q,
            )
        irv_results.append(IRVResult(
            injection=inj,
            t_start=t_start,
            t_end=t_end,
            duration_hours=round(duration_hours, 2),
            choke_mm=choke_mm,
            metrics=metrics,
            segments=segs,
            extended=ext,
            pressure_df=df if include_pressure_data else None,
        ))

    if boundaries:
        log.info(
            "reagent_effectiveness: well=%d IRV loop=%.2fs (avg %.3fs/IRV)",
            well_id, _time.perf_counter() - _t_loop,
            (_time.perf_counter() - _t_loop) / max(len(boundaries), 1),
        )

    # --- 8. Группируем ИРВ по реагенту и считаем Score ---
    irv_by_reagent: dict[str, list[IRVResult]] = {}
    for irv in irv_results:
        r = irv.injection.reagent
        irv_by_reagent.setdefault(r, []).append(irv)

    scores = _compute_scores(irv_by_reagent, cfg)

    best = scores[0] if scores else None

    # --- 9. Топ-2 по Реакции и Эффективности (раздельно) ---
    # Фильтруем реагенты с валидными оценками
    with_reaction = [s for s in scores if s.reaction_score is not None]
    with_effectiveness = [s for s in scores if s.effectiveness_score is not None]

    # Сортируем по соответствующим метрикам
    top_by_reaction = sorted(with_reaction, key=lambda s: s.reaction_score or 0, reverse=True)[:2]
    top_by_effectiveness = sorted(with_effectiveness, key=lambda s: s.effectiveness_score or 0, reverse=True)[:2]

    # --- 10. Предупреждения ---
    no_qty_count = sum(1 for irv in irv_results if irv.injection.qty is None)
    if no_qty_count > 0:
        pct = no_qty_count / len(irv_results) * 100
        if pct > 30:
            warnings.append(
                f"{no_qty_count}/{len(irv_results)} вбросов ({pct:.0f}%) без указания количества — M2 ненадёжен"
            )

    # Предупреждение по эффективности (вместо старого Score)
    best_eff = top_by_effectiveness[0] if top_by_effectiveness else None
    if best_eff and (best_eff.effectiveness_score or 0) < 40:
        warnings.append("Ни один реагент не достигает эффективности 40% — рекомендуется пересмотр программы")

    return {
        "well_id": well_id,
        "period": {"start": period_start.isoformat(), "end": period_end.isoformat()},
        "config": _cfg_to_dict(cfg),
        "choke_mm": choke_mm,
        "injections_total": len(raw_injections),
        "merged_injections": len(injections),
        "irv_results": [_irv_to_dict(irv) for irv in irv_results],
        "scores": [_score_to_dict(s) for s in scores],
        "best_reagent": _score_to_dict(best) if best else None,
        # DEPRECATED: старый топ-2 по комбинированному Score (для совместимости)
        "best_reagents": [_score_to_dict(s) for s in scores[:2]],
        # НОВОЕ: раздельные топы
        "top_by_reaction": [_score_to_dict(s) for s in top_by_reaction],
        "top_by_effectiveness": [_score_to_dict(s) for s in top_by_effectiveness],
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Детальный анализ одного ИРВ (для popup / детальной страницы)
# ---------------------------------------------------------------------------

def get_irv_detail(
    well_id: int,
    event_time: datetime,
    cfg: ReagentAnalysisConfig = DEFAULT_CONFIG,
) -> Optional[dict]:
    """
    Детальный анализ ИРВ начиная от конкретного вброса.
    Включает данные давления и дебита для графиков.
    """
    # Находим вброс и окружающие события
    window_start = event_time - timedelta(hours=cfg.pre_window_hours + 1)
    window_end = event_time + timedelta(days=cfg.max_window_days)

    raw_injections = _get_reagent_injections(well_id, window_start, window_end)
    if not raw_injections:
        return None

    merge_window = timedelta(hours=cfg.merge_window_hours)
    injections = _merge_injections(raw_injections, merge_window)

    # Ищем вброс, содержащий event_time
    target_inj = None
    for inj in injections:
        if abs((inj.event_time - event_time).total_seconds()) < 60:
            target_inj = inj
            break
    if target_inj is None:
        return None

    purge_times = _get_purge_times(well_id, window_start, window_end)
    boundaries = _build_irv_boundaries(injections, purge_times, cfg, window_end)

    choke_mm = get_choke_mm(well_id)
    flow_cfg = _get_flow_config(well_id)

    for inj, t_start, t_end in boundaries:
        if inj is target_inj:
            metrics, df = _compute_irv_metrics(
                well_id, inj, t_start, t_end,
                choke_mm, flow_cfg, cfg,
            )
            result = _irv_to_dict(IRVResult(
                injection=inj,
                t_start=t_start,
                t_end=t_end,
                duration_hours=round((t_end - t_start).total_seconds() / 3600.0, 2),
                choke_mm=choke_mm,
                metrics=metrics,
            ))

            # Добавляем данные для графиков
            if df is not None and not df.empty:
                chart_df = df.copy()
                chart_df["dp"] = chart_df["p_tube"] - chart_df["p_line"]
                if choke_mm and choke_mm > 0:
                    chart_df = calculate_flow_rate(chart_df, choke_mm, flow_cfg)
                    chart_df = calculate_cumulative(chart_df)
                    # calculate_flow_rate возвращает Q=0 для строк, где
                    # (p_tube ≤ p_line) ИЛИ (p_tube/p_line = NaN после масок и
                    # false-zero фильтра LoRa SMOD-PT-60). На графике это выглядит
                    # как драматичные провалы до нуля, хотя реально это «нет
                    # валидных данных». Приводим такие строки к NaN чтобы Chart.js
                    # с spanGaps=true рисовал непрерывную линию по валидным
                    # точкам, а реальные длинные простои оставались разрывами.
                    idle_mask = ~(
                        chart_df["p_tube"].notna()
                        & chart_df["p_line"].notna()
                        & (chart_df["p_tube"] > chart_df["p_line"])
                        & ((chart_df["p_tube"] - chart_df["p_line"]) > 0.1)
                    )
                    chart_df.loc[idle_mask, "flow_rate"] = np.nan
                    chart_df.loc[idle_mask, "cumulative_flow"] = np.nan

                result["chart_data"] = {
                    "timestamps": [t.isoformat() for t in chart_df.index],
                    "p_tube": [_safe_float(v) for v in chart_df["p_tube"]],
                    "p_line": [_safe_float(v) for v in chart_df["p_line"]],
                    "dp": [_safe_float(v) for v in chart_df["dp"]],
                    "flow_rate": [_safe_float(v) for v in chart_df.get("flow_rate", [])],
                    "cumulative_flow": [_safe_float(v) for v in chart_df.get("cumulative_flow", [])],
                    "event_time": inj.event_time.isoformat(),
                    "t_start": t_start.isoformat(),
                    "t_end": t_end.isoformat(),
                    "baseline_dp": metrics.baseline_dp,
                }

                # ΔP кривая (ось X = часы от вброса)
                dp_curve = _build_dp_curve(df, inj.event_time, cfg.smoothing_window_min)
                if dp_curve:
                    result["dp_curve"] = dp_curve

                # Сегменты (рост/плато/спад) внутри ИРВ
                df_irv_only = df.loc[t_start:t_end]
                segments = _detect_segments(df_irv_only, inj.event_time)
                result["segments"] = segments

                # Сглаженная ΔP-кривая для отображения (ось X — абсолютное время).
                dp_smoothed = _smooth_dp_for_display(df_irv_only)
                if len(dp_smoothed) > 0:
                    # Прореживаем до ~500 точек для скорости отрисовки
                    step = max(1, len(dp_smoothed) // 500)
                    s = dp_smoothed.iloc[::step]
                    result["dp_smoothed"] = {
                        "timestamps": [t.isoformat() for t in s.index],
                        "values":     [_safe_float(v) for v in s.values],
                    }

                # Rolling baseline для детальной страницы
                rolling_baseline_dp: Optional[float] = None
                rolling_start = inj.event_time - timedelta(days=cfg.rolling_baseline_days)
                df_rolling = get_pressure_data(
                    well_id,
                    start=rolling_start.isoformat(),
                    end=inj.event_time.isoformat(),
                )
                if not df_rolling.empty:
                    dp_r = df_rolling["p_tube"] - df_rolling["p_line"]
                    dp_r = dp_r.dropna()
                    dp_r = dp_r[dp_r > 0.1]
                    if len(dp_r) > 0:
                        rolling_baseline_dp = float(np.median(dp_r))

                # Расширенные метрики реагента + Score
                result["extended_metrics"] = _compute_extended_metrics(
                    segments=segments,
                    baseline_dp=metrics.baseline_dp,
                    dp_smoothed=dp_smoothed,
                    utilisation_pct=metrics.utilisation_pct,
                    rolling_baseline_dp=rolling_baseline_dp,
                    avg_flow_rate=metrics.avg_flow_rate,  # НОВОЕ: для q_level
                    cfg=cfg,
                )

            return result

    return None


# ---------------------------------------------------------------------------
# Overlay: ΔP кривые всех ИРВ одного реагента наложены (X=часы от вброса)
# ---------------------------------------------------------------------------

def get_overlay_data(
    well_id: int,
    period_start: datetime,
    period_end: datetime,
    reagent_name: Optional[str] = None,
    cfg: ReagentAnalysisConfig = DEFAULT_CONFIG,
) -> dict:
    """
    Собирает ΔP кривые для каждого ИРВ.
    Ось X — часы от вброса (0 = момент вброса).
    Каждая кривая — отдельный dataset для overlay графика.

    Возвращает:
    {
        "reagent": str,
        "curves": [
            {
                "label": "дд.мм HH:MM (N л)",
                "event_time": str,
                "hours": [...],
                "dp_smooth": [...],
                "baseline_dp": float,
                "phases": {...}
            }, ...
        ]
    }
    """
    raw_injections = _get_reagent_injections(well_id, period_start, period_end)
    if not raw_injections:
        return {"reagent": reagent_name, "curves": []}

    merge_window = timedelta(hours=cfg.merge_window_hours)
    injections = _merge_injections(raw_injections, merge_window)

    # Фильтр по реагенту
    if reagent_name:
        injections = [inj for inj in injections if inj.reagent == reagent_name]
    if not injections:
        return {"reagent": reagent_name, "curves": []}

    purge_times = _get_purge_times(well_id, period_start, period_end)
    boundaries = _build_irv_boundaries(injections, purge_times, cfg, period_end)

    curves = []
    for inj, _t_start, t_end in boundaries:
        # Получаем данные: от момента вброса (не от pre-window)
        df = get_pressure_data(
            well_id,
            start=inj.event_time.isoformat(),
            end=t_end.isoformat(),
        )
        if df.empty:
            continue

        masks = load_active_masks(well_id, inj.event_time, t_end, verified_only=True)
        if masks:
            df, _ = apply_masks(df, masks)

        # Единый pipeline со страницей скважины: clean + Savitzky–Golay.
        df = clean_pressure(df)
        df = smooth_pressure(df)

        dp_curve = _build_dp_curve(df, inj.event_time, cfg.smoothing_window_min, max_points=300)
        if not dp_curve:
            continue

        # Baseline
        pre_start = inj.event_time - timedelta(hours=cfg.pre_window_hours)
        df_pre = get_pressure_data(well_id, start=pre_start.isoformat(), end=inj.event_time.isoformat())
        baseline = None
        if not df_pre.empty:
            df_pv = df_pre.dropna(subset=["p_tube", "p_line"])
            df_pv = df_pv[(df_pv["p_tube"] > df_pv["p_line"]) & ((df_pv["p_tube"] - df_pv["p_line"]) > 0.1)]
            if not df_pv.empty:
                baseline = round(float(np.median(df_pv["p_tube"] - df_pv["p_line"])), 3)

        # Phases
        phases = _analyze_dp_phases(df, baseline, cfg)

        label_parts = [inj.event_time.strftime("%d.%m %H:%M")]
        if inj.qty is not None:
            label_parts.append(f"{inj.qty} л")

        curves.append({
            "label": " | ".join(label_parts),
            "event_time": inj.event_time.isoformat(),
            "hours": dp_curve["hours_from_injection"],
            "dp_smooth": dp_curve["dp_smooth"],
            "baseline_dp": baseline,
            "phases": _phases_to_dict(phases),
        })

    return {"reagent": reagent_name or (injections[0].reagent if injections else ""), "curves": curves}


# ---------------------------------------------------------------------------
# Хелперы: сериализация
# ---------------------------------------------------------------------------

def _safe_float(v) -> Optional[float]:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    return round(float(v), 4)


def _phases_to_dict(p: DPPhases) -> dict:
    return {
        "peak_dp": p.peak_dp,
        "time_to_peak_min": p.time_to_peak_min,
        "rise_rate": p.rise_rate,
        "decay_slope": p.decay_slope,
        "decay_start_dp": p.decay_start_dp,
        "decay_end_dp": p.decay_end_dp,
        "time_to_baseline_hours": p.time_to_baseline_hours,
    }


def _cfg_to_dict(cfg: ReagentAnalysisConfig) -> dict:
    return {
        "grace_period_min": cfg.grace_period_min,
        "pre_window_hours": cfg.pre_window_hours,
        "merge_window_hours": cfg.merge_window_hours,
        "max_window_days": cfg.max_window_days,
        "dp_effect_threshold": cfg.dp_effect_threshold,
        "min_utilisation_pct": cfg.min_utilisation_pct,
    }


def _irv_to_dict(irv: IRVResult) -> dict:
    m = irv.metrics
    return {
        "event_ids": irv.injection.event_ids,
        "event_time": irv.injection.event_time.isoformat(),
        "reagent": irv.injection.reagent,
        "qty": irv.injection.qty,
        "merged_count": irv.injection.merged_count,
        "t_start": irv.t_start.isoformat(),
        "t_end": irv.t_end.isoformat(),
        "duration_hours": irv.duration_hours,
        "choke_mm": irv.choke_mm,
        "metrics": {
            "q_cumulative": m.q_cumulative,
            "q_per_unit": m.q_per_unit,
            "dp_gain": m.dp_gain,
            "effect_duration_hours": m.effect_duration_hours,
            "utilisation_pct": round(m.utilisation_pct, 1) if m.utilisation_pct else None,
            "baseline_dp": m.baseline_dp,
            "avg_dp": m.avg_dp,
            "avg_flow_rate": m.avg_flow_rate,
            "data_points": m.data_points,
            "invalid_reason": m.invalid_reason,
            "phases": _phases_to_dict(m.phases) if m.phases else None,
        },
        # Сегменты + Score (видны в основной таблице как колонка Score)
        "segments": irv.segments or [],
        "extended": irv.extended or {},
    }


def _score_to_dict(s: ReagentScore) -> dict:
    return {
        "reagent": s.reagent,
        "choke_mm": s.choke_mm,
        "irv_count": s.irv_count,
        "valid_irv_count": s.valid_irv_count,
        "score": s.score,
        "level": s.level,
        "level_name": s.level_name,
        "median_q_per_unit": s.median_q_per_unit,
        "median_dp_gain": s.median_dp_gain,
        "median_effect_hours": s.median_effect_hours,
        "median_dp_area": s.median_dp_area,       # ΔP × duration (атм·ч)
        "median_above_baseline": s.median_above_baseline,  # % времени ≥ local baseline (2ч до вброса)
        "degradation_slope": s.degradation_slope,
        "flags": s.flags,
        # НОВОЕ: раздельные оценки
        "reaction_score": s.reaction_score,
        "reaction_category": s.reaction_category,
        "effectiveness_score": s.effectiveness_score,
        "effectiveness_category": s.effectiveness_category,
    }


def _get_flow_config(well_id: int) -> FlowRateConfig:
    """
    Пытается загрузить параметры из baseline flow_scenario.
    Если нет — возвращает DEFAULT_FLOW.
    """
    query = text("""
        SELECT c1, c2, c3, multiplier, critical_ratio
        FROM flow_scenario
        WHERE well_id = :well_id
          AND is_baseline = true
          AND status = 'calculated'
          AND deleted_at IS NULL
        ORDER BY period_end DESC
        LIMIT 1
    """)
    with pg_engine.connect() as conn:
        row = conn.execute(query, {"well_id": well_id}).fetchone()
    if row is None:
        return DEFAULT_FLOW
    return FlowRateConfig(
        C1=float(row[0]),
        C2=float(row[1]),
        C3=float(row[2]),
        multiplier=float(row[3]),
        critical_ratio=float(row[4]),
    )
