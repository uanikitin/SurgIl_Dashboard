"""
pressure_mask_service.py — Применение масок коррекции давления.

Маски НЕ изменяют pressure_raw. Коррекции применяются in-memory к DataFrame.
Используется как в chart pipeline, так и в flow rate pipeline.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd
from sqlalchemy import text

from backend.db import engine as pg_engine

log = logging.getLogger(__name__)


# ──────────────────── Загрузка масок из БД ────────────────────


def load_active_masks(
    well_id: int,
    dt_start: datetime,
    dt_end: datetime,
    verified_only: bool = False,
) -> list:
    """
    Загружает активные маски для скважины, пересекающиеся с периодом.
    Возвращает список объектов-словарей (не ORM, чтобы не тянуть сессию).

    Parameters
    ----------
    verified_only : bool
        Если True — возвращает только подтверждённые маски (is_verified = true).
    """
    verified_clause = "AND is_verified = true" if verified_only else ""
    with pg_engine.connect() as conn:
        rows = conn.execute(
            text(f"""
                SELECT id, well_id, problem_type, affected_sensor,
                       correction_method, dt_start, dt_end,
                       manual_delta_p, reason, is_verified, meta
                FROM pressure_mask
                WHERE well_id = :well_id
                  AND is_active = true
                  {verified_clause}
                  AND dt_start < :period_end
                  AND dt_end > :period_start
                ORDER BY dt_start
            """),
            {
                "well_id": well_id,
                "period_start": dt_start,
                "period_end": dt_end,
            },
        ).fetchall()

    masks = []
    for r in rows:
        masks.append({
            "id": r[0],
            "well_id": r[1],
            "problem_type": r[2],
            "affected_sensor": r[3],
            "correction_method": r[4],
            "dt_start": r[5],
            "dt_end": r[6],
            "manual_delta_p": r[7],
            "reason": r[8],
            "is_verified": r[9],
            "meta": r[10] if len(r) > 10 else {},
        })
    return masks


# ──────────────────── Применение масок ────────────────────


def apply_masks(
    df: pd.DataFrame,
    masks: list[dict],
    fill_index_gaps: bool = False,
) -> tuple[pd.DataFrame, int]:
    """
    Применяет маски коррекции к DataFrame давления.

    Parameters
    ----------
    df : DataFrame с индексом measured_at (UTC), колонками p_tube, p_line.
    masks : список масок (dict) из load_active_masks().
    fill_index_gaps : bool
        Если True — создаёт отсутствующие timestamp'ы внутри масок (1 точка/минуту).
        Это позволяет полностью заполнить разрывы без "дырок" в данных.

    Returns
    -------
    (corrected_df, total_corrected_points)

    Оригинальный df не изменяется (делается копия).
    """
    if not masks or df.empty:
        return df, 0

    df = df.copy()
    total_corrected = 0

    # ── Если fill_index_gaps — создаём полный индекс для масок с реконструкцией ──
    # Только для методов, которые реально заполняют данные, а не для "note" и "exclude"
    FILL_METHODS = {
        "median_1d", "median_3d", "delta_reconstruct",
        "interpolate", "interpolate_noise", "bridge_median",
        "seasonal_reconstruct", "spectral_reconstruct",
    }
    if fill_index_gaps and len(df) > 0:
        # Ограничиваем fill_index_gaps диапазоном данных в DataFrame
        # Это важно когда запрос охватывает только часть маски
        df_min, df_max = df.index.min(), df.index.max()
        for mask in masks:
            method = mask.get("correction_method", "")
            if method not in FILL_METHODS:
                continue  # Не создаём timestamp'ы для note, exclude, zero_flow, zero_all
            # Пересечение периода маски с периодом данных
            fill_start = max(mask["dt_start"], df_min)
            fill_end = min(mask["dt_end"], df_max)
            if fill_start >= fill_end:
                continue  # Нет пересечения
            # Создаём полный индекс с шагом 1 минута
            full_idx = pd.date_range(start=fill_start, end=fill_end, freq="1min")
            # Добавляем отсутствующие timestamp'ы
            missing = full_idx.difference(df.index)
            if len(missing) > 0:
                # Создаём пустые строки для отсутствующих точек
                new_rows = pd.DataFrame(
                    index=missing,
                    columns=df.columns,
                    dtype=float,
                )
                df = pd.concat([df, new_rows]).sort_index()
                log.info(
                    "mask %s: fill_index_gaps added %d missing timestamps (range %s to %s)",
                    mask["id"], len(missing), fill_start, fill_end,
                )

    for mask in masks:
        sensor = mask["affected_sensor"]  # 'p_tube', 'p_line', or 'both'
        method = mask["correction_method"]
        dt_start = mask["dt_start"]
        dt_end = mask["dt_end"]

        # Маска по времени
        time_mask = (df.index >= dt_start) & (df.index <= dt_end)
        n_affected = int(time_mask.sum())
        if n_affected == 0:
            continue

        # Если affected_sensor == 'both' — применяем ко обоим, иначе к одному
        sensors_to_fix = ["p_tube", "p_line"] if sensor == "both" else [sensor]

        for affected in sensors_to_fix:
            total_corrected += n_affected

            if method == "median_1d":
                _apply_median(df, time_mask, affected, dt_start, window_days=1)

            elif method == "median_3d":
                _apply_median(df, time_mask, affected, dt_start, window_days=3)

            elif method == "delta_reconstruct":
                _apply_delta_reconstruct(
                    df, time_mask, affected, dt_start,
                    manual_delta_p=mask.get("manual_delta_p"),
                )

            elif method == "interpolate":
                _apply_bridge(
                    df, time_mask, affected, dt_start, dt_end,
                    noise_factor=0.0, anchor_window_min=30,
                )

            elif method == "interpolate_noise":
                # noise_factor (из manual_delta_p): 0 = гладкая, 1 = естественный, >1 = усиленный
                noise_factor = mask.get("manual_delta_p")
                if noise_factor is None or noise_factor < 0:
                    noise_factor = 1.0
                _apply_bridge(
                    df, time_mask, affected, dt_start, dt_end,
                    noise_factor=float(noise_factor), anchor_window_min=30,
                )

            elif method == "bridge_median":
                # Робастный мост: медиана чистых данных (без нулей/спайков)
                # по обе стороны маски + линейная интерполяция + лёгкий шум.
                # Устойчив к ложным нулям LoRa у границ маски.
                noise_factor = mask.get("manual_delta_p")
                if noise_factor is None or noise_factor < 0:
                    noise_factor = 1.0
                _apply_bridge(
                    df, time_mask, affected, dt_start, dt_end,
                    noise_factor=float(noise_factor), anchor_window_min=60,
                )

            elif method == "seasonal_reconstruct":
                _apply_seasonal_reconstruct(
                    df, time_mask, affected, dt_start, dt_end,
                    mask.get("well_id"), mask,
                )

            elif method == "spectral_reconstruct":
                _apply_spectral_reconstruct(
                    df, time_mask, affected, dt_start, dt_end,
                    mask.get("well_id"), mask,
                )

            elif method == "exclude":
                df.loc[time_mask, affected] = np.nan

            elif method == "zero_flow":
                # Дебит = 0: ставим p_tube = p_line (нет перепада → нет потока)
                # Используем среднее значение p_line за период маски
                mean_line = df.loc[time_mask, "p_line"].median()
                if pd.notna(mean_line) and mean_line > 0:
                    df.loc[time_mask, "p_tube"] = mean_line
                    df.loc[time_mask, "p_line"] = mean_line
                    log.info(
                        "mask %s: zero_flow → p_tube=p_line=%.2f for %d points",
                        mask["id"], mean_line, n_affected,
                    )
                else:
                    # Если p_line тоже некорректен — обнуляем оба
                    df.loc[time_mask, "p_tube"] = 0.0
                    df.loc[time_mask, "p_line"] = 0.0
                    log.info(
                        "mask %s: zero_flow → p_tube=p_line=0 for %d points (no valid p_line)",
                        mask["id"], n_affected,
                    )

            elif method == "zero_all":
                # Простой / ГДИС: все давления = 0 (скважина не работает)
                df.loc[time_mask, affected] = 0.0
                log.info(
                    "mask %s: zero_all → %s=0 for %d points",
                    mask["id"], affected, n_affected,
                )

            elif method == "note":
                # Только метка — данные не изменяются
                log.debug("mask %s: note (no data change)", mask["id"])

            log.debug(
                "mask %s: method=%s sensor=%s %d points",
                mask["id"], method, affected, n_affected,
            )

        # ── Заполняем NaN только ВНУТРИ текущей маски (не весь DataFrame!) ──
        # Это предотвращает "смещение" данных за пределами маски.
        for col in ("p_tube", "p_line"):
            if col in df.columns:
                # ffill/bfill только внутри периода маски
                mask_data = df.loc[time_mask, col]
                if mask_data.isna().any():
                    df.loc[time_mask, col] = mask_data.ffill().bfill()

    return df, total_corrected


def _robust_anchor(
    df: pd.DataFrame,
    affected: str,
    dt_ref: datetime,
    side: str,
    window_min: int = 30,
    zero_thr: float = 0.1,
) -> Optional[float]:
    """
    Робастный якорь для интерполяции: медиана чистых (> zero_thr, не-NaN,
    без спайков) значений за `window_min` минут с заданной стороны маски.

    side: 'left' — окно [dt_ref - window; dt_ref), 'right' — (dt_ref; dt_ref + window].
    Если в окне нет валидных точек — расширяет до 3×window. Возвращает None,
    если всё равно пусто (нет чистых данных с этой стороны).
    """
    def _window_data(w_min: int) -> pd.Series:
        if side == "left":
            m = (df.index >= dt_ref - timedelta(minutes=w_min)) & (df.index < dt_ref)
        else:
            m = (df.index > dt_ref) & (df.index <= dt_ref + timedelta(minutes=w_min))
        return df.loc[m, affected].dropna()

    s = _window_data(window_min)
    s = s[s > zero_thr]
    if len(s) == 0:
        s = _window_data(window_min * 3)
        s = s[s > zero_thr]
        if len(s) == 0:
            return None

    med = float(s.median())
    if len(s) >= 5:
        mad = float(np.median(np.abs(s - med)))
        if mad > 0:
            clean = s[np.abs(s - med) <= 3 * mad * 1.4826]
            if len(clean) >= 3:
                med = float(clean.median())
    return med


def _estimate_noise_std(
    df: pd.DataFrame,
    affected: str,
    dt_start: datetime,
    zero_thr: float = 0.1,
) -> float:
    """σ шума из MAD detrended значений за 6ч ПЕРЕД маской (ложные нули отфильтрованы)."""
    clean_window = df.loc[df.index < dt_start, affected].dropna()
    clean_window = clean_window[clean_window > zero_thr]
    clean_window = clean_window.tail(6 * 60)
    if len(clean_window) < 20:
        return 0.05
    detrended = clean_window - clean_window.rolling(30, center=True, min_periods=5).mean()
    detrended = detrended.dropna()
    if len(detrended) < 10:
        return 0.05
    mad = float(np.median(np.abs(detrended)))
    return max(0.02, min(mad * 1.4826, 0.5))


def _apply_bridge(
    df: pd.DataFrame,
    time_mask: pd.Series,
    affected: str,
    dt_start: datetime,
    dt_end: datetime,
    noise_factor: float = 1.0,
    anchor_window_min: int = 30,
) -> None:
    """
    Мост через пропуск: робастная медиана по обе стороны + линия + шум.

    noise_factor = 0 → чистая прямая; 1 → естественный шум (σ из MAD за 6ч);
    >1 — усиленный. Якорь игнорирует нули и спайки, устойчив к ложным нулям LoRa.
    Если с одной стороны нет чистых данных — якорь зеркалится с другой стороны.
    Если нет ни с одной — fallback к обычному linear interpolate по всему столбцу.
    """
    n_affected = int(time_mask.sum())
    if n_affected == 0:
        return

    anchor_left = _robust_anchor(df, affected, dt_start, side="left", window_min=anchor_window_min)
    anchor_right = _robust_anchor(df, affected, dt_end, side="right", window_min=anchor_window_min)

    if anchor_left is None and anchor_right is None:
        log.warning(
            "[bridge] %s: no clean anchors for %s..%s — fallback to whole-column interpolate",
            affected, dt_start, dt_end,
        )
        df.loc[time_mask, affected] = np.nan
        df[affected] = df[affected].interpolate(method="linear")
        return

    if anchor_left is None:
        anchor_left = anchor_right
    if anchor_right is None:
        anchor_right = anchor_left

    df.loc[time_mask, affected] = np.linspace(anchor_left, anchor_right, n_affected)

    if noise_factor and noise_factor > 0:
        noise_std = _estimate_noise_std(df, affected, dt_start) * noise_factor
        if noise_std > 0.001:
            white = np.random.normal(0, noise_std * 0.3, size=n_affected)
            correlated = np.cumsum(white)
            reset_len = 15
            for i in range(reset_len, len(correlated), reset_len):
                correlated[i:] -= correlated[i]
            if correlated.std() > 0:
                correlated = correlated / correlated.std() * noise_std
            df.loc[time_mask, affected] += correlated


def _apply_median(
    df: pd.DataFrame,
    time_mask: pd.Series,
    affected: str,
    dt_start: datetime,
    window_days: int,
) -> None:
    """Заменяет affected_sensor медианой за window_days ДО начала проблемы."""
    window_start = dt_start - timedelta(days=window_days)
    pre_data = df.loc[
        (df.index >= window_start) & (df.index < dt_start),
        affected,
    ]
    if pre_data.empty or pre_data.isna().all():
        # Нет данных до проблемы — fallback к общей медиане
        median_val = df[affected].median()
    else:
        median_val = pre_data.median()

    if pd.notna(median_val):
        df.loc[time_mask, affected] = median_val


def _apply_delta_reconstruct(
    df: pd.DataFrame,
    time_mask: pd.Series,
    affected: str,
    dt_start: datetime,
    manual_delta_p: Optional[float] = None,
) -> None:
    """
    Восстанавливает плохой датчик через хороший + медиана ΔP.

    ΔP = p_tube - p_line (всегда).
    Если affected='p_line' → p_line = p_tube - median_ΔP
    Если affected='p_tube' → p_tube = p_line + median_ΔP
    """
    if manual_delta_p is not None:
        median_dp = manual_delta_p
    else:
        # Считаем медиану ΔP за 1 день ДО проблемы
        pre_start = dt_start - timedelta(days=1)
        pre_data = df.loc[
            (df.index >= pre_start) & (df.index < dt_start)
        ]
        if pre_data.empty:
            log.warning("delta_reconstruct: no pre-data, skipping mask")
            return
        dp = pre_data["p_tube"] - pre_data["p_line"]
        median_dp = dp.median()
        if pd.isna(median_dp):
            log.warning("delta_reconstruct: median_dp is NaN, skipping mask")
            return

    good_col = "p_tube" if affected == "p_line" else "p_line"

    if affected == "p_line":
        df.loc[time_mask, "p_line"] = df.loc[time_mask, good_col] - median_dp
    else:
        df.loc[time_mask, "p_tube"] = df.loc[time_mask, good_col] + median_dp


def _apply_seasonal_reconstruct(
    df: pd.DataFrame,
    time_mask: pd.Series,
    affected: str,
    dt_start: datetime,
    dt_end: datetime,
    well_id: int | None,
    mask: dict | None = None,
) -> None:
    """Реконструкция с сезонностью: тренд + сезонные волны + шум.

    Алгоритм:
    1. Тренд: линейная интерполяция от границы к границе
    2. Сезонность: STL-декомпозиция эталонного окна → тайлим seasonal
    3. Шум: residual из STL, масштабированный по noise_floor
    """
    from statsmodels.tsa.seasonal import STL

    n_gap = int(time_mask.sum())
    if n_gap == 0:
        return

    # ── Параметры из маски ──
    mask_data = mask or {}
    meta = mask_data.get("meta") or {}

    noise_factor = mask_data.get("manual_delta_p")
    if noise_factor is None or noise_factor < 0:
        noise_factor = 1.0

    # noise_floor — верхний предел амплитуды шума (не сезонности!)
    noise_floor = meta.get("noise_floor", 0.5)
    seasonal_strength = meta.get("seasonal_strength", 1.0)  # множитель сезонности
    seasonal_period_hours = meta.get("seasonal_period", 6)  # период волн в часах

    # ── 1. Границы: медиана чистых данных ──
    before = df.loc[df.index < dt_start, affected]
    before_clean = before[(before > 0.1) & before.notna()]
    val_before = before_clean.tail(30).median() if len(before_clean) >= 5 else before.tail(5).median()

    after = df.loc[df.index > dt_end, affected]
    after_clean = after[(after > 0.1) & after.notna()]
    val_after = after_clean.head(30).median() if len(after_clean) >= 5 else val_before

    if pd.isna(val_before) or pd.isna(val_after):
        log.warning(
            "[reconstruct] well %d: no valid boundary values! "
            "before_clean=%d pts (val=%.2f), after_clean=%d pts (val=%.2f). "
            "Check if data exists around mask boundaries.",
            well_id or 0, len(before_clean), val_before if pd.notna(val_before) else 0,
            len(after_clean), val_after if pd.notna(val_after) else 0,
        )
        return

    # ── 2. Линейный тренд ──
    gap_trend = np.linspace(val_before, val_after, n_gap)

    # ── 3. Сезонность + шум из эталонного окна ──
    ref_start_str = meta.get("ref_start")
    ref_end_str = meta.get("ref_end")
    seasonal_pattern = np.zeros(n_gap)
    noise_pattern = np.zeros(n_gap)

    # Источник для STL: эталонное окно или данные до маски
    ref_series = None
    if ref_start_str and ref_end_str:
        try:
            from backend.routers.pressure_masks import KUNGRAD_OFFSET
            ref_start = datetime.fromisoformat(ref_start_str.replace("Z", "")) - KUNGRAD_OFFSET
            ref_end = datetime.fromisoformat(ref_end_str.replace("Z", "")) - KUNGRAD_OFFSET
            ref_data = df.loc[(df.index >= ref_start) & (df.index <= ref_end), affected]
            ref_clean = ref_data[(ref_data > 0.1) & ref_data.notna()]
            if len(ref_clean) >= 120:  # минимум 2 часа для STL
                ref_series = ref_clean
                log.info("[reconstruct] well %d: using ref window %s-%s (%d pts)",
                         well_id or 0, ref_start.date(), ref_end.date(), len(ref_clean))
        except Exception as e:
            log.warning("[reconstruct] ref window error: %s", e)

    # Fallback: данные до маски
    if ref_series is None and len(before_clean) >= 120:
        ref_series = before_clean.tail(720)  # последние 12 часов
        log.info("[reconstruct] well %d: using before-mask data (%d pts)", well_id or 0, len(ref_series))

    # STL-декомпозиция
    if ref_series is not None and len(ref_series) >= 120:
        try:
            # period в минутах: часы * 60
            stl_period = seasonal_period_hours * 60
            stl_period = min(stl_period, len(ref_series) // 2)  # не больше половины данных
            stl_period = max(stl_period, 60)  # минимум 1 час
            stl = STL(ref_series, period=stl_period, robust=True)
            result = stl.fit()

            # Сезонный компонент — тайлим на длину пропуска
            ref_seasonal = result.seasonal.values
            tiled_seasonal = np.tile(ref_seasonal, n_gap // len(ref_seasonal) + 1)[:n_gap]
            seasonal_pattern = tiled_seasonal * seasonal_strength

            # Шум (residual) — тайлим и масштабируем
            ref_resid = result.resid.values
            ref_resid_std = np.nanstd(ref_resid)
            if ref_resid_std > 0.01:
                target_noise_std = min(noise_floor, ref_resid_std) * noise_factor
                tiled_resid = np.tile(ref_resid, n_gap // len(ref_resid) + 1)[:n_gap]
                # Масштабируем до целевой амплитуды
                noise_pattern = tiled_resid * (target_noise_std / ref_resid_std)

            log.info(
                "[reconstruct] well %d: STL period=%d min, seasonal_std=%.3f, resid_std=%.3f → noise_std=%.3f",
                well_id or 0, stl_period, np.std(ref_seasonal), ref_resid_std,
                np.std(noise_pattern) if len(noise_pattern) else 0,
            )
        except Exception as e:
            log.warning("[reconstruct] STL failed: %s", e)

    # ── 4. Fallback: синтетическая сезонность ──
    if np.std(seasonal_pattern) < 0.01:
        # Генерируем синусоиду с периодом ~2-3 часа
        t = np.arange(n_gap)
        period = 120 + np.random.randint(-30, 30)  # 90-150 минут
        amplitude = 0.3 * seasonal_strength
        seasonal_pattern = amplitude * np.sin(2 * np.pi * t / period)
        log.info("[reconstruct] well %d: synthetic seasonal (period=%d, amp=%.2f)",
                 well_id or 0, period, amplitude)

    # ── 5. Собираем результат ──
    reconstruction = gap_trend + seasonal_pattern + noise_pattern
    df.loc[time_mask, affected] = reconstruction

    log.info(
        "[reconstruct] well %d sensor=%s: %d pts, trend %.1f→%.1f, seasonal_str=%.1f, noise_factor=%.1f",
        well_id or 0, affected, n_gap, val_before, val_after, seasonal_strength, noise_factor,
    )


def _apply_spectral_reconstruct(
    df: pd.DataFrame,
    time_mask: pd.Series,
    affected: str,
    dt_start: datetime,
    dt_end: datetime,
    well_id: int | None,
    mask: dict | None = None,
) -> None:
    """Спектральная реконструкция (SARIMA-подобная): тренд + сезонность + шум.

    Алгоритм:
    1. ТРЕНД: линейный от медианы ДО пропуска к медиане ПОСЛЕ пропуска
    2. СЕЗОННОСТЬ: FFT эталонного окна → выделение осцилляций (с центром 0)
    3. ШУМ: высокочастотный остаток
    """
    n_gap = int(time_mask.sum())
    if n_gap == 0:
        return

    # ── Параметры из маски ──
    mask_data = mask or {}
    meta = mask_data.get("meta") or {}

    noise_factor = mask_data.get("manual_delta_p")
    if noise_factor is None or noise_factor < 0:
        noise_factor = 0.5  # умеренный шум по умолчанию

    amplitude_scale = meta.get("amplitude_scale", 1.0)
    num_bands = meta.get("num_bands", 3)

    # ═══════════════════════════════════════════════════════════════════
    # 1. ЭТАЛОННОЕ ОКНО ДЛЯ СПЕКТРА (ПРИОРИТЕТ!)
    # ═══════════════════════════════════════════════════════════════════
    ref_start_str = meta.get("ref_start")
    ref_end_str = meta.get("ref_end")
    ref_series = None

    if ref_start_str and ref_end_str:
        try:
            from backend.routers.pressure_masks import KUNGRAD_OFFSET
            ref_start = datetime.fromisoformat(ref_start_str.replace("Z", "")) - KUNGRAD_OFFSET
            ref_end = datetime.fromisoformat(ref_end_str.replace("Z", "")) - KUNGRAD_OFFSET
            ref_data = df.loc[(df.index >= ref_start) & (df.index <= ref_end), affected]
            # Фильтруем: > 1 атм (не нули), < 100 атм (не спайки)
            ref_clean = ref_data[(ref_data > 1.0) & (ref_data < 100.0) & ref_data.notna()]
            if len(ref_clean) >= 30:
                ref_series = ref_clean
                log.info("[spectral] well %d: REF WINDOW %s to %s = %d pts, median=%.2f",
                         well_id or 0, ref_start, ref_end, len(ref_clean), ref_clean.median())
        except Exception as e:
            log.warning("[spectral] ref window error: %s", e)

    # ═══════════════════════════════════════════════════════════════════
    # 2. ДАННЫЕ ДО И ПОСЛЕ ПРОПУСКА
    # ═══════════════════════════════════════════════════════════════════
    before_all = df.loc[df.index < dt_start, affected]
    after_all = df.loc[df.index > dt_end, affected]

    # Жёсткая фильтрация: только значения 1-100 атм
    before_clean = before_all[(before_all > 1.0) & (before_all < 100.0) & before_all.notna()]
    after_clean = after_all[(after_all > 1.0) & (after_all < 100.0) & after_all.notna()]

    log.info("[spectral] well %d: before_clean=%d pts, after_clean=%d pts",
             well_id or 0, len(before_clean), len(after_clean))

    # Fallback: если нет эталонного окна, берём данные до/после
    if ref_series is None:
        combined = pd.concat([before_clean.tail(360), after_clean.head(360)])
        if len(combined) >= 30:
            ref_series = combined
            log.info("[spectral] well %d: FALLBACK ref = before+after (%d pts, median=%.2f)",
                     well_id or 0, len(ref_series), ref_series.median())

    if ref_series is None or len(ref_series) < 30:
        log.warning("[spectral] well %d: NO VALID REF DATA, skipping", well_id or 0)
        return

    # ═══════════════════════════════════════════════════════════════════
    # 3. ТРЕНД: линейный от уровня ДО к уровню ПОСЛЕ
    # ═══════════════════════════════════════════════════════════════════
    # Берём медиану за последние 60 точек ДО и первые 60 точек ПОСЛЕ
    if len(before_clean) >= 10:
        val_before = before_clean.tail(60).median()
    elif len(before_clean) > 0:
        val_before = before_clean.median()
    else:
        val_before = ref_series.median()  # fallback к эталону

    if len(after_clean) >= 10:
        val_after = after_clean.head(60).median()
    elif len(after_clean) > 0:
        val_after = after_clean.median()
    else:
        val_after = val_before

    # Валидация: оба значения должны быть в разумных пределах
    if pd.isna(val_before) or val_before < 1 or val_before > 100:
        val_before = ref_series.median()
    if pd.isna(val_after) or val_after < 1 or val_after > 100:
        val_after = val_before

    gap_trend = np.linspace(val_before, val_after, n_gap)

    log.info("[spectral] well %d: TREND %.2f → %.2f (%d pts)",
             well_id or 0, val_before, val_after, n_gap)

    # ═══════════════════════════════════════════════════════════════════
    # 4. СЕЗОННОСТЬ/ОСЦИЛЛЯЦИИ: извлечение из эталона через FFT
    # ═══════════════════════════════════════════════════════════════════
    ref_values = ref_series.values.copy()
    n_ref = len(ref_values)
    ref_median = np.median(ref_values)

    # Детрендинг: вычитаем медиану (чтобы осцилляции были вокруг 0)
    ref_detrended = ref_values - ref_median

    # FFT
    fft_full = np.fft.rfft(ref_detrended)
    n_freqs = len(fft_full)

    # Убираем DC-компоненту (индекс 0)
    fft_full[0] = 0

    # Разделяем на частотные полосы
    band_size = max(1, (n_freqs - 1) // num_bands)
    oscillation_signal = np.zeros(n_ref)

    for band_idx in range(num_bands):
        start_idx = 1 + band_idx * band_size
        end_idx = min(1 + (band_idx + 1) * band_size, n_freqs)

        if start_idx >= n_freqs:
            break

        band_fft = np.zeros_like(fft_full)
        band_fft[start_idx:end_idx] = fft_full[start_idx:end_idx]
        band_signal = np.fft.irfft(band_fft, n=n_ref)
        oscillation_signal += band_signal

    # ВАЖНО: осцилляции должны быть с центром 0
    oscillation_signal = oscillation_signal - np.mean(oscillation_signal)
    ref_osc_std = np.std(oscillation_signal)

    log.info("[spectral] well %d: oscillation std=%.4f, mean=%.6f",
             well_id or 0, ref_osc_std, np.mean(oscillation_signal))

    # ── Тайлим паттерн на длину пропуска ──
    if n_gap <= n_ref:
        start_offset = (n_ref - n_gap) // 2
        tiled = oscillation_signal[start_offset:start_offset + n_gap]
    else:
        n_tiles = (n_gap // n_ref) + 1
        tiled = np.tile(oscillation_signal, n_tiles)[:n_gap]

    # Масштабируем
    spectral_pattern = tiled * amplitude_scale

    # ═══════════════════════════════════════════════════════════════════
    # 5. ШУМ: высокочастотный остаток
    # ═══════════════════════════════════════════════════════════════════
    noise_pattern = np.zeros(n_gap)

    if noise_factor > 0.01:
        ref_smooth = pd.Series(ref_values).rolling(7, min_periods=1, center=True).mean()
        residual = ref_values - ref_smooth.values
        residual_std = np.std(residual)

        target_noise_std = residual_std * noise_factor
        noise_pattern = np.random.normal(0, target_noise_std, n_gap)

        log.info("[spectral] well %d: NOISE std=%.4f",
                 well_id or 0, target_noise_std)

    # ═══════════════════════════════════════════════════════════════════
    # 6. СОБИРАЕМ РЕЗУЛЬТАТ: trend + oscillation + noise
    # ═══════════════════════════════════════════════════════════════════
    reconstruction = gap_trend + spectral_pattern + noise_pattern

    # ВАЛИДАЦИЯ: результат должен быть в разумных пределах (0.5-100 атм)
    reconstruction = np.clip(reconstruction, 0.5, 100.0)

    df.loc[time_mask, affected] = reconstruction

    log.info("[spectral] well %d sensor=%s: DONE %d pts, result range [%.2f, %.2f]",
             well_id or 0, affected, n_gap, reconstruction.min(), reconstruction.max())


# ──────────────────── Preview реконструкции ────────────────────


def preview_reconstruction(
    well_id: int,
    dt_start: datetime,
    dt_end: datetime,
    mask: dict,
) -> dict:
    """
    Предпросмотр реконструкции без сохранения.

    Загружает данные, применяет маску, возвращает:
    - points: реконструированные точки [{t, p_tube, p_line}]
    - raw_points: исходные точки (только область маски)
    - stats: статистика
    """
    # Загружаем данные с буфером 12 часов до и после
    buffer = timedelta(hours=12)
    load_start = dt_start - buffer
    load_end = dt_end + buffer

    with pg_engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT measured_at, p_tube, p_line
                FROM pressure_raw
                WHERE well_id = :well_id
                  AND measured_at >= :start
                  AND measured_at <= :end
                ORDER BY measured_at
            """),
            {"well_id": well_id, "start": load_start, "end": load_end},
        ).fetchall()

    if not rows:
        return {
            "points": [],
            "raw_points": [],
            "stats": {"error": "No data found for period"},
        }

    df = pd.DataFrame(rows, columns=["measured_at", "p_tube", "p_line"])
    df["measured_at"] = pd.to_datetime(df["measured_at"])
    df = df.set_index("measured_at").sort_index()

    # Сохраняем исходные данные в области маски
    raw_mask = (df.index >= dt_start) & (df.index <= dt_end)
    raw_data = df.loc[raw_mask].copy()

    # Применяем маску
    affected = mask["affected_sensor"]
    sensors = ["p_tube", "p_line"] if affected == "both" else [affected]

    # Создаём копию для реконструкции
    df_recon = df.copy()

    # Применяем реконструкцию (ВАЖНО: используем возвращаемый DataFrame!)
    df_recon, corrected = apply_masks(df_recon, [mask])

    # Извлекаем только область маски
    recon_data = df_recon.loc[raw_mask]

    # Формируем ответ
    kungrad_offset = timedelta(hours=5)

    points = []
    for idx, row in recon_data.iterrows():
        points.append({
            "t": (idx + kungrad_offset).isoformat(),
            "p_tube": round(row["p_tube"], 3) if pd.notna(row["p_tube"]) else None,
            "p_line": round(row["p_line"], 3) if pd.notna(row["p_line"]) else None,
        })

    raw_points = []
    for idx, row in raw_data.iterrows():
        raw_points.append({
            "t": (idx + kungrad_offset).isoformat(),
            "p_tube": round(row["p_tube"], 3) if pd.notna(row["p_tube"]) else None,
            "p_line": round(row["p_line"], 3) if pd.notna(row["p_line"]) else None,
        })

    # Статистика
    stats = {
        "points_count": len(points),
        "corrected_count": corrected,
    }

    # Вычисляем разницу между raw и recon
    for sensor in sensors:
        raw_vals = raw_data[sensor].dropna()
        recon_vals = recon_data[sensor].dropna()
        if len(raw_vals) > 0 and len(recon_vals) > 0:
            stats[f"{sensor}_raw_mean"] = round(float(raw_vals.mean()), 3)
            stats[f"{sensor}_raw_std"] = round(float(raw_vals.std()), 3)
            stats[f"{sensor}_recon_mean"] = round(float(recon_vals.mean()), 3)
            stats[f"{sensor}_recon_std"] = round(float(recon_vals.std()), 3)

    return {
        "points": points,
        "raw_points": raw_points,
        "stats": stats,
    }


# ──────────────────── Авто-детекция аномалий ────────────────────


def detect_anomalies(
    well_id: int,
    days: int = 30,
    dp_threshold_sigma: float = 3.0,
    min_duration_min: int = 30,
    exclude_windows: list[tuple[datetime, datetime]] | None = None,
) -> list[dict]:
    """
    Базовая эвристика: ищет участки с аномальным ΔP.
    exclude_windows — список (dt_start, dt_end) окон продувок, которые НЕ считаются аномалиями.

    Returns
    -------
    list of {dt_start, dt_end, affected_sensor, confidence, suggested_method, dp_deviation}
    """
    dt_end = datetime.utcnow()
    dt_start = dt_end - timedelta(days=days)

    with pg_engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT measured_at,
                       NULLIF(p_tube, 0) AS p_tube,
                       NULLIF(p_line, 0) AS p_line
                FROM pressure_raw
                WHERE well_id = :well_id
                  AND measured_at >= :start
                  AND measured_at <= :end
                ORDER BY measured_at
            """),
            {"well_id": well_id, "start": dt_start, "end": dt_end},
        ).fetchall()

    if len(rows) < 100:
        return []

    df = pd.DataFrame(rows, columns=["measured_at", "p_tube", "p_line"])
    df["measured_at"] = pd.to_datetime(df["measured_at"])
    df = df.set_index("measured_at").sort_index()

    # Ресэмплинг до 5-минутного интервала для скорости
    df = df.resample("5min").median().dropna(how="all")
    if df.empty:
        return []

    # Маскируем окна продувок — заменяем на NaN чтобы не влияли на статистику
    if exclude_windows:
        for w_start, w_end in exclude_windows:
            purge_mask = (df.index >= w_start) & (df.index <= w_end)
            df.loc[purge_mask, ["p_tube", "p_line"]] = np.nan

    # Интерполируем NaN (от продувок) для расчёта ΔP
    df["p_tube"] = df["p_tube"].interpolate(method="linear")
    df["p_line"] = df["p_line"].interpolate(method="linear")
    df = df.dropna(subset=["p_tube", "p_line"])

    if df.empty:
        return []

    df["dp"] = df["p_tube"] - df["p_line"]

    # Скользящая медиана ΔP (окно 6 часов = 72 точки при 5 мин)
    window = 72
    df["dp_median"] = df["dp"].rolling(window=window, center=True, min_periods=10).median()
    df["dp_dev"] = (df["dp"] - df["dp_median"]).abs()

    # MAD — robust estimator of standard deviation
    global_mad = df["dp_dev"].median() * 1.4826  # scale to σ
    if global_mad < 0.1:
        global_mad = 0.1  # минимальный порог

    threshold = dp_threshold_sigma * global_mad

    # Маска аномалий
    df["is_anomaly"] = df["dp_dev"] > threshold

    # Исключить окна продувок (ещё раз — на случай если интерполяция оставила артефакты)
    # Margin 30 мин — продувка влияет на давление: стабилизация после stop + набор давления
    if exclude_windows:
        for w_start, w_end in exclude_windows:
            margin = timedelta(minutes=30)
            purge_mask = (df.index >= w_start - margin) & (df.index <= w_end + margin)
            df.loc[purge_mask, "is_anomaly"] = False

    # Группировка последовательных аномалий
    anomalies = []
    in_anomaly = False
    start_idx = None

    for idx, row in df.iterrows():
        if row["is_anomaly"] and not in_anomaly:
            in_anomaly = True
            start_idx = idx
        elif not row["is_anomaly"] and in_anomaly:
            in_anomaly = False
            duration = (idx - start_idx).total_seconds() / 60
            if duration >= min_duration_min:
                anomalies.append((start_idx, idx))

    # Закрыть последнюю аномалию
    if in_anomaly and start_idx is not None:
        last_idx = df.index[-1]
        duration = (last_idx - start_idx).total_seconds() / 60
        if duration >= min_duration_min:
            anomalies.append((start_idx, last_idx))

    # Определить affected_sensor для каждой аномалии
    results = []
    for a_start, a_end in anomalies:
        segment = df.loc[a_start:a_end]
        pre_start = a_start - timedelta(hours=6)
        pre_data = df.loc[pre_start:a_start]

        if pre_data.empty:
            continue

        pre_tube_median = pre_data["p_tube"].median()
        pre_line_median = pre_data["p_line"].median()
        seg_tube_median = segment["p_tube"].median()
        seg_line_median = segment["p_line"].median()

        tube_change = abs(seg_tube_median - pre_tube_median) if pd.notna(pre_tube_median) and pd.notna(seg_tube_median) else 0
        line_change = abs(seg_line_median - pre_line_median) if pd.notna(pre_line_median) and pd.notna(seg_line_median) else 0

        if tube_change > line_change:
            affected = "p_tube"
        else:
            affected = "p_line"

        # Confidence: насколько один датчик изменился больше другого
        total_change = tube_change + line_change
        if total_change > 0:
            confidence = round(max(tube_change, line_change) / total_change, 2)
        else:
            confidence = 0.5

        duration_hours = (a_end - a_start).total_seconds() / 3600
        suggested_method = "delta_reconstruct" if duration_hours > 2 else "interpolate"

        dp_deviation = round(float(segment["dp_dev"].mean()), 2)

        results.append({
            "dt_start": a_start.isoformat(),
            "dt_end": a_end.isoformat(),
            "affected_sensor": affected,
            "confidence": confidence,
            "suggested_method": suggested_method,
            "duration_hours": round(duration_hours, 1),
            "dp_deviation": dp_deviation,
        })

    log.info(
        "[detect_anomalies] well=%d days=%d found=%d anomalies (excluded %d purge windows)",
        well_id, days, len(results), len(exclude_windows or []),
    )
    return results


# ──────────────────── Авто-создание масок ────────────────────


KUNGRAD_OFFSET = timedelta(hours=5)


def _detect_purge_events(well_id: int, days: int) -> list[dict]:
    """
    Загружает маркированные продувки из events для скважины.
    Группирует start→stop в сессии и возвращает маски.

    events.event_time хранится в локальном времени (Кунград, UTC+5).
    Возвращает dt_start/dt_end в **UTC** (для совместимости с pressure_raw).
    """
    # events хранятся в локальном времени — запрашиваем с запасом
    dt_end_local = datetime.utcnow() + KUNGRAD_OFFSET
    dt_start_local = dt_end_local - timedelta(days=days)

    with pg_engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT e.event_time, e.purge_phase, e.p_tube, e.p_line
                FROM events e
                JOIN wells w ON e.well = w.number::text
                WHERE e.event_type = 'purge'
                  AND e.purge_phase IN ('start', 'press', 'stop')
                  AND w.id = :well_id
                  AND e.event_time >= :dt_start
                ORDER BY e.event_time
            """),
            {"well_id": well_id, "dt_start": dt_start_local},
        ).fetchall()

    if not rows:
        return []

    # Группируем start → stop (press опционален)
    MAX_GAP = timedelta(hours=4)
    results = []
    current_start = None

    for event_time, phase, p_tube, p_line in rows:
        if phase == "start":
            if current_start is not None:
                results.append({
                    "dt_start": current_start - KUNGRAD_OFFSET,  # → UTC
                    "dt_end": current_start + timedelta(hours=1) - KUNGRAD_OFFSET,
                    "reason": "Продувка (незакрытая)",
                })
            current_start = event_time

        elif phase == "stop":
            if current_start is not None and (event_time - current_start) < MAX_GAP:
                results.append({
                    "dt_start": current_start - KUNGRAD_OFFSET,  # → UTC
                    "dt_end": event_time - KUNGRAD_OFFSET,       # → UTC
                    "reason": "Продувка",
                })
                current_start = None

    if current_start is not None:
        results.append({
            "dt_start": current_start - KUNGRAD_OFFSET,
            "dt_end": current_start + timedelta(hours=1) - KUNGRAD_OFFSET,
            "reason": "Продувка (незакрытая)",
        })

    log.info(
        "[_detect_purge_events] well=%d days=%d found=%d purges",
        well_id, days, len(results),
    )
    return results


def auto_create_masks(
    well_id: int,
    days: int = 7,
    source: str = "auto",
) -> dict:
    """
    Запускает все детекторы и создаёт записи PressureMask:
    1. detect_anomalies (ΔP — сбои датчиков)
    2. _detect_purge_events (продувки из маркеров событий)

    Не создаёт дубликаты (проверяет пересечение с существующими масками).
    Returns: {created: N, skipped_overlap: M, batch_id: str}
    """
    import uuid
    from backend.db import SessionLocal
    from backend.models.pressure_mask import PressureMask

    # 1. Продувки из маркеров событий (только для exclude_windows в ΔP-детекции)
    purge_events = _detect_purge_events(well_id, days=days)
    purge_windows = [(p["dt_start"], p["dt_end"]) for p in purge_events]

    # 2. ΔP аномалии (сбои датчиков), исключая окна маркированных продувок
    dp_anomalies = detect_anomalies(
        well_id, days=days, exclude_windows=purge_windows,
    )

    # Только sensor_fault — продувки НЕ создаются автоматически
    candidates = []

    for a in dp_anomalies:
        candidates.append({
            "dt_start": datetime.fromisoformat(a["dt_start"]),
            "dt_end": datetime.fromisoformat(a["dt_end"]),
            "problem_type": "sensor_fault",
            "affected_sensor": a["affected_sensor"],
            "correction_method": a.get("suggested_method", "delta_reconstruct"),
            "confidence": a.get("confidence"),
            "reason": f"ΔP deviation {a.get('dp_deviation', '?')} atm, "
                      f"duration {a.get('duration_hours', '?')}h",
        })

    if not candidates:
        return {"created": 0, "skipped_overlap": 0, "batch_id": None}

    batch_id = str(uuid.uuid4())[:8]
    db = SessionLocal()
    try:
        # Загрузить существующие активные маски для проверки пересечений
        existing = (
            db.query(PressureMask)
            .filter(
                PressureMask.well_id == well_id,
                PressureMask.is_active == True,
            )
            .all()
        )

        created = 0
        skipped = 0

        for c in candidates:
            dt_start = c["dt_start"]
            dt_end = c["dt_end"]

            # Проверка пересечения с существующими масками того же типа
            overlaps = False
            for ex in existing:
                if ex.dt_start < dt_end and ex.dt_end > dt_start:
                    overlaps = True
                    break

            if overlaps:
                skipped += 1
                continue

            m = PressureMask(
                well_id=well_id,
                problem_type=c["problem_type"],
                affected_sensor=c["affected_sensor"],
                correction_method=c["correction_method"],
                dt_start=dt_start,
                dt_end=dt_end,
                is_active=True,
                is_verified=c["problem_type"] == "purge",  # продувки из маркеров = verified
                source=source,
                detection_confidence=c.get("confidence"),
                batch_id=batch_id,
                reason=c["reason"],
            )
            db.add(m)
            existing.append(m)
            created += 1

        db.commit()

        log.info(
            "[auto_create_masks] well=%d created=%d skipped=%d batch=%s",
            well_id, created, skipped, batch_id,
        )
        return {
            "created": created,
            "skipped_overlap": skipped,
            "batch_id": batch_id if created > 0 else None,
        }
    finally:
        db.close()


# ──────────────────── Сводка масок за период ────────────────────


def get_mask_summary_for_period(
    well_id: int,
    dt_start: datetime,
    dt_end: datetime,
) -> dict:
    """Сводка масок за период для отчётов."""
    masks = load_active_masks(well_id, dt_start, dt_end)

    if not masks:
        return {
            "total_masks": 0,
            "by_type": {},
            "total_corrected_hours": 0,
        }

    by_type: dict[str, dict] = {}
    total_hours = 0.0

    for m in masks:
        ptype = m["problem_type"]
        duration_h = (m["dt_end"] - m["dt_start"]).total_seconds() / 3600

        if ptype not in by_type:
            by_type[ptype] = {"count": 0, "total_hours": 0.0}
        by_type[ptype]["count"] += 1
        by_type[ptype]["total_hours"] = round(by_type[ptype]["total_hours"] + duration_h, 1)
        total_hours += duration_h

    return {
        "total_masks": len(masks),
        "by_type": by_type,
        "total_corrected_hours": round(total_hours, 1),
    }
