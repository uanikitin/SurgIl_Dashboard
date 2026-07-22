"""
pressure_spectrum_service — «Спектр распределения давления» (стабильность скважины).

Переиспользуемый модуль: считает гистограмму распределения устьевого давления
P_уст и перепада ΔP за ОДИН период + метрики разброса/нормальности/стабильности.
Snapshot хранит И метрики, И данные графика (bins+counts) — чтобы в другой главе
можно было сравнить два сохранённых спектра БЕЗ повторного расчёта.

Этап 1: один период, без сравнения. Сравнение «до/после» — отдельный блок,
который читает два таких snapshot'а.

Сигналы (по согласованию с владельцем):
  • P_уст (p_tube)  — устьевое давление, бин 0.2 кгс/см² по умолчанию.
  • ΔP = max(0, p_tube − p_line) — перепад, бин 0.1. Косвенно включает линейное
    давление, поэтому отдельный спектр P_лин не строим.

Метод (см. HANDOFF спектра): основная мера разброса — нормированный IQR
(nIQR = IQR/медиана); нормальность — по асимметрии+эксцессу (не Шапиро, т.к. на
тысячах минутных точек он гиперчувствителен); классификация стабильности по nIQR.
Пороги помечены [требует калибровки] — уточняются на реальных данных.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import numpy as np

# ── Константы метода ────────────────────────────────────────────────────────
DEFAULT_BIN_WIDTH_PRESSURE = 0.2   # кгс/см²
DEFAULT_BIN_WIDTH_DP = 0.1         # кгс/см²
MIN_BIN_WIDTH = 0.05
MAX_BIN_WIDTH = 2.0

MIN_POINTS = 100                   # ниже — insufficient_data
SHORT_PERIOD_POINTS = 2880         # < 2 сут минутных данных → флаг short_period

KUNGRAD_OFFSET = timedelta(hours=5)

# Пороги классификации ширины спектра по nIQR = IQR/median (безразмерный).
# Калибровка 2026-07-13: смягчены по реальным скважинам (ранее были слишком жёсткие).
# Регулируются из UI (niqr_p_stable, niqr_dp_stable, etc.).
STABILITY_THRESHOLDS = {
    "p_tube": {"stable": 0.10, "moderate": 0.25},   # было 0.06/0.15
    "dp": {"stable": 0.20, "moderate": 0.45},       # было 0.10/0.25
}
HIGH_VARIABILITY_CV = 30.0         # % — порог эскалации/флага по CV (было 25)
OUTLIER_IQR_K = 3.0                # мягкий забор для промышленных данных
OUTLIER_PCT_FLAG = 5.0             # % выбросов → эскалация/флаг (было 3)

# Нормальность по форме (пороги не зависят от N → воспроизводимы).
# Скважинные данные почти никогда не идеально-нормальны (запуски, продувки,
# переходные процессы дают хвосты и острые пики). Калибровка 2026-07-13:
# смягчены пороги — унимодальное распределение с хвостами = нормально для скважины.
NORMAL_SKEW = 2.5                  # было 1.0
NORMAL_KURT = 12.0                 # было 3.0
NEAR_NORMAL_SKEW = 4.0             # было 2.0
NEAR_NORMAL_KURT = 25.0            # было 8.0

SIGNALS = [
    {"key": "p_tube", "label": "Устьевое давление", "unit": "кгс/см²",
     "default_bin": DEFAULT_BIN_WIDTH_PRESSURE},
    {"key": "dp", "label": "Перепад ΔP", "unit": "кгс/см²",
     "default_bin": DEFAULT_BIN_WIDTH_DP},
]


def _iso_utc(v, *, is_end: bool = False) -> str:
    """date/datetime/str (Кунград) → UTC ISO для compute_full_flow."""
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        t = time(23, 59, 59) if is_end else time(0, 0, 0)
        dt = datetime.combine(v, t)
    else:
        dt = datetime.fromisoformat(str(v))
    return (dt - KUNGRAD_OFFSET).isoformat()


def _clamp_bin(w: float | None, default: float) -> float:
    try:
        w = float(w)
    except (TypeError, ValueError):
        return default
    return max(MIN_BIN_WIDTH, min(MAX_BIN_WIDTH, w))


def _skew_kurt(x: np.ndarray) -> tuple[float, float]:
    """Асимметрия и эксцесс (Фишеровский, excess) через моменты. NaN-safe."""
    n = x.size
    if n < 3:
        return 0.0, 0.0
    mean = float(np.mean(x))
    std = float(np.std(x))  # population std
    if std == 0:
        return 0.0, 0.0
    z = (x - mean) / std
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4) - 3.0)
    return skew, kurt


# ── Детекция бимодальности (несколько режимов работы) ────────────────────────
# Простой подход: сглаживание гистограммы + поиск локальных максимумов.
# Без scipy — только numpy.
# Параметры ужесточены: только явно выраженные режимы (2-3 max).

MIN_PEAK_PROMINENCE = 0.25   # минимальная высота пика относительно max (25%)
MIN_PEAK_DISTANCE_BINS = 5   # минимум бинов между пиками
MIN_MODE_SHARE = 0.15        # режим должен содержать ≥15% точек
SMOOTHING_WINDOW = 5         # окно сглаживания гистограммы


def _smooth_histogram(counts: np.ndarray, window: int = SMOOTHING_WINDOW) -> np.ndarray:
    """Сглаживание гистограммы скользящим средним."""
    if len(counts) < window:
        return counts.astype(float)
    kernel = np.ones(window) / window
    # mode='same' сохраняет длину
    smoothed = np.convolve(counts, kernel, mode='same')
    return smoothed


def _find_local_maxima(arr: np.ndarray, min_distance: int = 3) -> list[int]:
    """Индексы локальных максимумов с минимальным расстоянием между ними."""
    if len(arr) < 3:
        return []
    # Локальный максимум: arr[i] > arr[i-1] и arr[i] > arr[i+1]
    maxima = []
    for i in range(1, len(arr) - 1):
        if arr[i] > arr[i - 1] and arr[i] > arr[i + 1]:
            maxima.append(i)
    if not maxima:
        return []
    # Фильтрация по минимальному расстоянию (оставляем более высокие)
    filtered = []
    for idx in sorted(maxima, key=lambda i: arr[i], reverse=True):
        if all(abs(idx - f) >= min_distance for f in filtered):
            filtered.append(idx)
    return sorted(filtered)


def _detect_modes(counts: np.ndarray, bin_edges: np.ndarray,
                  values: np.ndarray, thresholds: dict | None = None) -> list[dict]:
    """
    Детекция режимов (мод) в распределении.

    Возвращает список режимов, каждый:
    {center, share_pct, count, range_lo, range_hi, niqr, stability_class}.
    Пустой список = унимодальное распределение (один режим).
    """
    if len(counts) < 5 or len(bin_edges) < 6:
        return []

    total = int(np.sum(counts))
    if total == 0:
        return []

    # Сглаживание для устойчивости к шуму
    smoothed = _smooth_histogram(counts, window=3)
    max_height = float(np.max(smoothed))
    if max_height == 0:
        return []

    # Поиск локальных максимумов
    peaks = _find_local_maxima(smoothed, min_distance=MIN_PEAK_DISTANCE_BINS)

    # Фильтрация незначимых пиков
    significant = [p for p in peaks if smoothed[p] >= MIN_PEAK_PROMINENCE * max_height]

    if len(significant) < 2:
        # Унимодальное — не возвращаем ничего (один режим = норма)
        return []

    # Пороги для классификации стабильности внутри режима
    th = thresholds or {"stable": 0.10, "moderate": 0.25}

    # Для каждого пика определяем границы и характеристики
    modes = []
    bin_centers = (bin_edges[:-1] + bin_edges[1:]) / 2

    for i, peak_idx in enumerate(significant):
        # Границы режима: от середины до предыдущего пика до середины до следующего
        if i == 0:
            lo_idx = 0
        else:
            lo_idx = (significant[i - 1] + peak_idx) // 2

        if i == len(significant) - 1:
            hi_idx = len(counts) - 1
        else:
            hi_idx = (peak_idx + significant[i + 1]) // 2

        range_lo = float(bin_edges[lo_idx])
        range_hi = float(bin_edges[min(hi_idx + 1, len(bin_edges) - 1)])

        # Подсчёт точек в этом режиме
        mode_counts = counts[lo_idx:hi_idx + 1]
        mode_total = int(np.sum(mode_counts))
        share = mode_total / total

        if share < MIN_MODE_SHARE:
            continue

        # Центр режима (взвешенный по counts)
        if mode_total > 0:
            weights = mode_counts / mode_total
            center_bins = bin_centers[lo_idx:hi_idx + 1]
            center = float(np.sum(weights * center_bins))
        else:
            center = float(bin_centers[peak_idx])

        # Вычисляем nIQR внутри режима (по оригинальным values)
        mode_values = values[(values >= range_lo) & (values < range_hi)]
        if len(mode_values) >= 10:
            m_median = float(np.median(mode_values))
            m_p25, m_p75 = float(np.percentile(mode_values, 25)), float(np.percentile(mode_values, 75))
            m_iqr = m_p75 - m_p25
            m_niqr = m_iqr / m_median if m_median > 0 else 0.0
            # Классификация стабильности внутри режима
            if m_niqr <= th["stable"]:
                m_stab = "stable"
            elif m_niqr <= th["moderate"]:
                m_stab = "moderate"
            else:
                m_stab = "unstable"
        else:
            m_niqr = None
            m_stab = "no_data"

        modes.append({
            "center": round(center, 2),
            "share_pct": round(share * 100, 1),
            "count": mode_total,
            "range_lo": round(range_lo, 2),
            "range_hi": round(range_hi, 2),
            "niqr": round(m_niqr, 3) if m_niqr is not None else None,
            "stability_class": m_stab,
        })

    # Сортируем по доле (основной режим первым)
    modes.sort(key=lambda m: m["share_pct"], reverse=True)

    return modes if len(modes) >= 2 else []


def _compute_signal_spectrum(values: np.ndarray, *, bin_width: float,
                             left_edge_zero: bool, thresholds: dict,
                             cv_threshold: float = HIGH_VARIABILITY_CV,
                             outlier_threshold: float = OUTLIER_PCT_FLAG,
                             remove_outliers: bool = False) -> dict:
    """Гистограмма + метрики + класс стабильности для одного сигнала."""
    x = values[np.isfinite(values)]
    n = int(x.size)
    if n == 0:
        return {"n_points": 0, "bin_edges": [], "counts": [], "metrics": None,
                "stability_class": "no_data"}

    # Опциональное удаление выбросов (по галочке). По умолчанию — НЕ убираем.
    removed_pct = 0.0
    if remove_outliers and n >= 4:
        _p25, _p75 = np.percentile(x, [25, 75])
        _iqr = _p75 - _p25
        if _iqr > 0:
            lo = _p25 - OUTLIER_IQR_K * _iqr
            hi = _p75 + OUTLIER_IQR_K * _iqr
            keep = (x >= lo) & (x <= hi)
            removed = int(np.count_nonzero(~keep))
            if removed > 0 and int(keep.sum()) >= 2:
                removed_pct = removed / n * 100.0
                x = x[keep]
                n = int(x.size)

    vmin = 0.0 if left_edge_zero else float(np.floor(x.min() / bin_width) * bin_width)
    vmax = float(np.ceil(x.max() / bin_width) * bin_width)
    if vmax <= vmin:
        vmax = vmin + bin_width
    # +1.5*bin гарантирует, что верхний край включает max
    edges = np.arange(vmin, vmax + bin_width * 1.5, bin_width)
    counts, edges = np.histogram(x, bins=edges)

    median = float(np.median(x))
    mean = float(np.mean(x))
    std = float(np.std(x, ddof=1)) if n > 1 else 0.0
    p10, p25, p75, p90 = (float(np.percentile(x, p)) for p in (10, 25, 75, 90))
    iqr = p75 - p25
    w90 = p90 - p10
    mad = float(np.median(np.abs(x - median)))
    niqr = (iqr / median) if median else 0.0
    cv_median = (std / median * 100.0) if median else 0.0
    skew, kurt = _skew_kurt(x)

    is_normal = abs(skew) < NORMAL_SKEW and abs(kurt) < NORMAL_KURT
    is_near_normal = abs(skew) < NEAR_NORMAL_SKEW and abs(kurt) < NEAR_NORMAL_KURT
    norm_label = "normal" if is_normal else ("near_normal" if is_near_normal else "non_normal")

    # Класс стабильности по nIQR
    if iqr == 0:
        stability = "degenerate"
    elif niqr < thresholds["stable"]:
        stability = "stable"
    elif niqr < thresholds["moderate"]:
        stability = "moderate"
    else:
        stability = "unstable"

    # Выбросы (мягкий забор 3·IQR)
    fence_lo = p25 - OUTLIER_IQR_K * iqr
    fence_hi = p75 + OUTLIER_IQR_K * iqr
    outlier_cnt = int(np.count_nonzero((x < fence_lo) | (x > fence_hi)))
    outlier_pct = outlier_cnt / n * 100.0

    # Эскалация: узкое ядро (малый nIQR) не делает режим стабильным, если есть
    # заметные выбросы или высокая вариативность (CV). Это устраняет ложное
    # «стабильно» при явных хвостах в спектре.
    _levels = ["stable", "moderate", "unstable"]
    if stability in _levels and (outlier_pct > outlier_threshold or cv_median > cv_threshold):
        stability = _levels[min(_levels.index(stability) + 1, 2)]

    # Детекция бимодальности (несколько режимов работы)
    modes = _detect_modes(counts, edges, x, thresholds=thresholds)

    # Если бимодальное — сохраняем оба варианта: общий класс и "bimodal"
    is_bimodal = len(modes) >= 2

    return {
        "n_points": n,
        "bin_width": round(bin_width, 4),
        "bin_edges": [round(float(e), 4) for e in edges],
        "counts": [int(c) for c in counts],
        "metrics": {
            "median": round(median, 3), "mean": round(mean, 3), "std": round(std, 3),
            "min": round(float(x.min()), 3), "max": round(float(x.max()), 3),
            "p10": round(p10, 3), "p25": round(p25, 3),
            "p75": round(p75, 3), "p90": round(p90, 3),
            "iqr": round(iqr, 3), "w90": round(w90, 3), "mad": round(mad, 3),
            "niqr": round(niqr, 4), "cv_median": round(cv_median, 2),
            "skewness": round(skew, 3), "kurtosis": round(kurt, 3),
            "normality": norm_label, "is_normal": is_normal,
            "outlier_pct": round(outlier_pct, 2),
            "outliers_removed_pct": round(removed_pct, 2),
        },
        "stability_class": stability,
        "is_bimodal": is_bimodal,
        "modes": modes,  # [] = унимодальное, иначе список режимов с niqr/stability_class
    }


# Классификация стабильности с пояснениями.
_STAB_RANGE_RU = {
    "stable": "стабильный",
    "moderate": "умеренный",
    "unstable": "нестабильный",
    "bimodal": "бимодальный",
    "degenerate": "вырожденный",
    "no_data": "нет данных",
}
_STAB_HINT_RU = {
    "stable": "давление держится в узком коридоре — режим устойчивый",
    "moderate": "заметные колебания давления — режим переменный",
    "unstable": "большой разброс давления — работа в разных режимах или переходные процессы",
    "bimodal": "два выраженных режима работы — см. детализацию по режимам",
    "degenerate": "нет разброса — возможно датчик не работает",
    "no_data": "",
}
_NORM_RU = {
    "normal": "типичное",
    "near_normal": "приемлемое",
    "non_normal": "с переходными режимами",
}
_NORM_HINT_RU = {
    "normal": "распределение близко к нормальному — один устойчивый режим",
    "near_normal": "небольшая асимметрия — допустимо для скважины",
    "non_normal": "асимметрия или хвосты — скважина работала в нескольких режимах",
}


def _describe_signal(spec: dict) -> str:
    """Авто-описание распределения сигнала (для оператора, на русском)."""
    m = spec.get("metrics") or {}
    if not m:
        return ""
    unit = spec.get("unit") or ""
    label = spec.get("label") or ""
    cls = spec.get("stability_class")
    modes = spec.get("modes") or []

    parts = [f"{label}: медиана {m.get('median')} {unit};"]
    stab_label = _STAB_RANGE_RU.get(cls, str(cls))
    stab_hint = _STAB_HINT_RU.get(cls, "")
    parts.append(
        f"рабочий диапазон (P10–P90) {m.get('p10')}–{m.get('p90')} {unit}, "
        f"стабильность nIQR={m.get('niqr')} — {stab_label}"
        + (f" ({stab_hint})" if stab_hint else "") + "."
    )

    # Описание режимов (бимодальность)
    if modes and len(modes) >= 2:
        parts.append(f"Обнаружено {len(modes)} режима работы:")
        for i, mode in enumerate(modes, 1):
            parts.append(
                f"Режим {i}: ~{mode['center']} {unit} ({mode['share_pct']}% времени)."
            )

    rem = m.get("outliers_removed_pct") or 0
    if rem:
        parts.append(f"Выбросы удалены ({rem}% точек).")
    else:
        parts.append(f"Выбросов {m.get('outlier_pct')}% (за пределами 3·IQR).")
    parts.append(
        f"Распределение {_NORM_RU.get(m.get('normality'), str(m.get('normality')))} "
        f"(асимметрия {m.get('skewness')}, эксцесс {m.get('kurtosis')})."
    )
    return " ".join(parts)


def build_pressure_spectrum(
    db,
    *,
    well_id: int,
    well_number: str | None = None,
    period_from: date | str,
    period_to: date | str,
    bin_width_pressure: float | None = None,
    bin_width_dp: float | None = None,
    label: str | None = None,
    cv_threshold: float | None = None,
    outlier_threshold: float | None = None,
    niqr_p_stable: float | None = None,
    niqr_p_moderate: float | None = None,
    niqr_dp_stable: float | None = None,
    niqr_dp_moderate: float | None = None,
    remove_outliers: bool = False,
) -> dict[str, Any]:
    """Спектр распределения P_уст и ΔP за ОДИН период (этап 1, без сравнения).

    Возвращает snapshot (для сохранения в customer_report_block.data_snapshot и
    для UI). Содержит гистограммы (bins+counts) и метрики — достаточно для
    повторного рендера и для последующего сравнения двух периодов БЕЗ пересчёта.

    Критерии стабильности регулируются (cv_threshold, outlier_threshold, nIQR-
    пороги). Дефолты — мягкие; используемые значения сохраняются в snapshot.criteria.
    """
    bw_p = _clamp_bin(bin_width_pressure, DEFAULT_BIN_WIDTH_PRESSURE)
    bw_dp = _clamp_bin(bin_width_dp, DEFAULT_BIN_WIDTH_DP)

    # ── Эффективные критерии стабильности (override → дефолт) ──
    def _pos(v, default):
        try:
            v = float(v)
            return v if v > 0 else default
        except (TypeError, ValueError):
            return default

    cv_thr = _pos(cv_threshold, HIGH_VARIABILITY_CV)
    outl_thr = _pos(outlier_threshold, OUTLIER_PCT_FLAG)
    eff_thresholds = {
        "p_tube": {
            "stable": _pos(niqr_p_stable, STABILITY_THRESHOLDS["p_tube"]["stable"]),
            "moderate": _pos(niqr_p_moderate, STABILITY_THRESHOLDS["p_tube"]["moderate"]),
        },
        "dp": {
            "stable": _pos(niqr_dp_stable, STABILITY_THRESHOLDS["dp"]["stable"]),
            "moderate": _pos(niqr_dp_moderate, STABILITY_THRESHOLDS["dp"]["moderate"]),
        },
    }

    pf = period_from if isinstance(period_from, str) else period_from.isoformat()
    pt = period_to if isinstance(period_to, str) else period_to.isoformat()

    snapshot: dict[str, Any] = {
        "_v": "pressure_spectrum_v1",
        "schema_version": "1.0",
        "computed_at": None,  # проставляется вызывающим кодом / роутером
        "block_status": "ok",
        "well_id": well_id,
        "well_number": well_number,
        "label": label or "Спектр давления",
        "period": {"from": str(pf)[:10], "to": str(pt)[:10]},
        "bin_width_pressure": bw_p,
        "bin_width_dp": bw_dp,
        "criteria": {
            "cv_threshold": cv_thr,
            "outlier_threshold": outl_thr,
            "niqr_p_stable": eff_thresholds["p_tube"]["stable"],
            "niqr_p_moderate": eff_thresholds["p_tube"]["moderate"],
            "niqr_dp_stable": eff_thresholds["dp"]["stable"],
            "niqr_dp_moderate": eff_thresholds["dp"]["moderate"],
            "remove_outliers": bool(remove_outliers),
        },
        "signals": {},
        "flags": {},
    }

    # ── Данные через единый pipeline (тот же, что страница скважины) ──
    try:
        from backend.services.flow_rate.full_pipeline import compute_full_flow
        ds = _iso_utc(period_from, is_end=False)
        de = _iso_utc(period_to, is_end=True)
        result = compute_full_flow(well_id, ds, de, smooth=True)
        df = result["df"]
    except Exception as exc:  # noqa: BLE001
        snapshot["block_status"] = "no_data"
        snapshot["error"] = f"compute_full_flow failed: {exc}"
        return snapshot

    if df is None or df.empty:
        snapshot["block_status"] = "no_data"
        return snapshot

    p_tube = df["p_tube"].to_numpy(dtype=float)
    p_line = df["p_line"].to_numpy(dtype=float)
    # ΔP = max(0, p_tube − p_line) — соглашение проекта (перепад ≥ 0)
    dp = np.clip(p_tube - p_line, 0.0, None)
    # false-zeros: устьевое > 0
    p_tube_valid = np.where(p_tube > 0, p_tube, np.nan)

    series_map = {"p_tube": p_tube_valid, "dp": dp}
    bin_map = {"p_tube": bw_p, "dp": bw_dp}
    left_zero = {"p_tube": False, "dp": True}

    max_n = 0
    for sig in SIGNALS:
        key = sig["key"]
        spec = _compute_signal_spectrum(
            series_map[key], bin_width=bin_map[key],
            left_edge_zero=left_zero[key],
            thresholds=eff_thresholds[key],
            cv_threshold=cv_thr, outlier_threshold=outl_thr,
            remove_outliers=bool(remove_outliers),
        )
        spec["label"] = sig["label"]
        spec["unit"] = sig["unit"]
        spec["description"] = _describe_signal(spec)
        snapshot["signals"][key] = spec
        max_n = max(max_n, spec["n_points"])

    # ── Статус по объёму данных ──
    if max_n == 0:
        snapshot["block_status"] = "no_data"
    elif max_n < MIN_POINTS:
        snapshot["block_status"] = "insufficient_data"

    # ── Флаги ──
    pt_m = (snapshot["signals"].get("p_tube") or {}).get("metrics") or {}
    dp_m = (snapshot["signals"].get("dp") or {}).get("metrics") or {}
    snapshot["flags"] = {
        "short_period": 0 < max_n < SHORT_PERIOD_POINTS,
        "high_variability": (pt_m.get("cv_median", 0) > cv_thr
                             or dp_m.get("cv_median", 0) > cv_thr),
        "outliers_present": (pt_m.get("outlier_pct", 0) > outl_thr
                             or dp_m.get("outlier_pct", 0) > outl_thr),
    }

    return snapshot
