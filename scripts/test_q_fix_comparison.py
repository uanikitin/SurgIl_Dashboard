#!/usr/bin/env python3
"""
Сравнение агрегации Q до и после фикса.
Показывает разницу в цифрах на реальных данных скважины.

Запуск: python scripts/test_q_fix_comparison.py [well_id] [days_back]
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta
import pandas as pd
import numpy as np

from backend.services.flow_rate.full_pipeline import compute_full_flow


def _working_mask(df: pd.DataFrame) -> pd.Series:
    """Копия маски из observation_data_service."""
    pt = df.get("p_tube", pd.Series(dtype=float))
    pl = df.get("p_line", pd.Series(dtype=float))
    valid_pt = pt.notna() & (pt > 0)
    valid_pl = pl.notna() & (pl > 0)
    positive_dp = pt > pl
    return valid_pt & valid_pl & positive_dp


def aggregate_OLD(df: pd.DataFrame) -> pd.DataFrame:
    """Старая логика: q_all = fillna(0) - включает idle."""
    if df.empty:
        return pd.DataFrame(columns=["date", "q_old", "working_pct"])

    work = df.copy()
    working = _working_mask(work)

    # СТАРАЯ логика
    if "flow_rate" in work.columns:
        q_all = work["flow_rate"].fillna(0.0)
    else:
        q_all = pd.Series(0.0, index=work.index)

    interim = pd.DataFrame({
        "q": q_all,
        "working": working.astype(float),
    }, index=work.index)

    resampled = interim.resample("1D").agg({"q": "mean", "working": "mean"})
    result = pd.DataFrame({
        "date": resampled.index.date,
        "q_old": resampled["q"],
        "working_pct": resampled["working"] * 100,
    })
    return result.reset_index(drop=True)


def aggregate_NEW(df: pd.DataFrame) -> pd.DataFrame:
    """Новая логика: q_all = where(working) - только рабочие строки."""
    if df.empty:
        return pd.DataFrame(columns=["date", "q_new"])

    work = df.copy()
    working = _working_mask(work)

    # НОВАЯ логика
    if "flow_rate" in work.columns:
        q_all = work["flow_rate"].where(working)
    else:
        q_all = pd.Series(np.nan, index=work.index)

    interim = pd.DataFrame({"q": q_all}, index=work.index)
    resampled = interim.resample("1D").agg({"q": "mean"})
    result = pd.DataFrame({
        "date": resampled.index.date,
        "q_new": resampled["q"],
    })
    return result.reset_index(drop=True)


def main():
    well_id = int(sys.argv[1]) if len(sys.argv) > 1 else 128
    days_back = int(sys.argv[2]) if len(sys.argv) > 2 else 7

    end_date = datetime.now()
    start_date = end_date - timedelta(days=days_back)

    print(f"=" * 70)
    print(f"Сравнение агрегации Q: скважина {well_id}, последние {days_back} дней")
    print(f"Период: {start_date.date()} — {end_date.date()}")
    print(f"=" * 70)

    result = compute_full_flow(
        well_id=well_id,
        dt_start=start_date,
        dt_end=end_date,
    )

    df = result["df"]
    if df is None or df.empty:
        print("Нет данных для анализа")
        return

    print(f"\nВсего минутных строк: {len(df)}")
    working = _working_mask(df)
    print(f"Рабочих строк: {working.sum()} ({working.mean()*100:.1f}%)")
    print(f"Idle строк: {(~working).sum()} ({(~working).mean()*100:.1f}%)")

    old = aggregate_OLD(df)
    new = aggregate_NEW(df)

    comparison = old.merge(new, on="date", how="outer")
    comparison["delta"] = comparison["q_new"] - comparison["q_old"]
    comparison["delta_pct"] = (comparison["delta"] / comparison["q_old"] * 100).round(2)

    print(f"\n{'Дата':<12} {'Q_OLD':>10} {'Q_NEW':>10} {'Δ':>10} {'Δ%':>8} {'Work%':>8}")
    print("-" * 60)

    for _, row in comparison.iterrows():
        q_old = f"{row['q_old']:.2f}" if pd.notna(row['q_old']) else "NaN"
        q_new = f"{row['q_new']:.2f}" if pd.notna(row['q_new']) else "NaN"
        delta = f"{row['delta']:.2f}" if pd.notna(row['delta']) else "-"
        delta_pct = f"{row['delta_pct']:.1f}%" if pd.notna(row['delta_pct']) else "-"
        work_pct = f"{row['working_pct']:.1f}%" if pd.notna(row.get('working_pct')) else "-"
        print(f"{row['date']}  {q_old:>10} {q_new:>10} {delta:>10} {delta_pct:>8} {work_pct:>8}")

    print("-" * 60)

    avg_delta_pct = comparison["delta_pct"].abs().mean()
    print(f"\nСреднее |Δ%|: {avg_delta_pct:.2f}%")

    if avg_delta_pct < 1:
        print("✅ Разница минимальна (<1%) — фикс безопасен")
    elif avg_delta_pct < 5:
        print("⚠️  Разница заметна (1-5%) — проверить визуально")
    else:
        print("❌ Разница значительна (>5%) — возможно влияние на отчёт")

    print(f"\n📋 Для отката: cp backend/services/observation_data_service.py.BACKUP_BEFORE_Q_FIX backend/services/observation_data_service.py")


if __name__ == "__main__":
    main()
