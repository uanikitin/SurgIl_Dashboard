"""Ручной ввод показателей Наблюдения (архивные скважины).

Проверяем два инварианта:
  1. Ручной снапшот: незаполненная метрика остаётся None («неизвестно»)
     и доходит до отчёта как «---», а не как 0.
  2. Сенсорный снапшот (без флага is_manual) ведёт себя ТОЧНО как раньше —
     фича не должна менять уже собранные отчёты.

ТЗ: docs/tz/TZ_manual_observation_metrics.md
"""
from datetime import date

import backend.services.adaptation_report_service as S


MANUAL_SNAP = {
    "is_manual": True,
    "q_total_median": 12.5,
    "q_total_avg": 13.1,
    # остальные метрики оператор не заполнил
}

ADAPT = {
    "p_tube_median": 20.0, "p_line_median": 18.0, "dp_median": 2.0,
    "flow_median": 15.0, "flow_avg": 15.5, "utilization_pct": 90.0,
    "purge_count": 4, "reagent_count": 6, "downtime_hours": 12.0,
}


def _obs(snap):
    return S._stats_from_observation_snapshot(
        snap, date(2025, 1, 1), date(2025, 1, 31),
    )


# ─────────────────────────── ручной ввод ───────────────────────────

def test_manual_missing_metrics_stay_none():
    obs = _obs(MANUAL_SNAP)
    assert obs["flow_median"] == 12.5
    # Не заполнено ≠ ноль
    assert obs["purge_count"] is None
    assert obs["reagent_count"] is None
    assert obs["downtime_hours"] is None
    assert obs["working_hours"] is None


def test_manual_comparison_does_not_raise_and_keeps_none():
    cmp_ = S.build_comparison(_obs(MANUAL_SNAP), ADAPT)
    assert cmp_["delta_flow_median"] == 2.5
    # Дельта по незаполненной метрике не считается (и не падает в TypeError)
    assert cmp_["delta_purge_count"] is None
    assert cmp_["delta_dp"] is None


def test_manual_formatted_fields_render_dashes():
    fmt = S._add_formatted_fields(dict(_obs(MANUAL_SNAP)))
    assert fmt["purge_count_fmt"] == "---"
    assert fmt["downtime_hours_fmt"] == "---"
    assert fmt["flow_median_fmt"] == "12.50"


def test_manual_narratives_skip_missing_metrics():
    obs = _obs(MANUAL_SNAP)
    cmp_ = S.build_comparison(obs, ADAPT)
    lines = S.generate_conclusions(obs, ADAPT, cmp_)
    assert any("дебит" in ln.lower() for ln in lines)
    # Про продувки вывода нет — метрика не заполнена
    assert not any("продув" in ln.lower() for ln in lines)


def test_manual_block_formatter_marks_and_dashes():
    block = {
        "block_id": 1, "well_id": 1, "title": "B2 вручную",
        "comment": "", "params": {},
        "data_snapshot": {
            **MANUAL_SNAP, "is_b2": True,
            "date_from": "2025-01-01", "date_to": "2025-01-31", "days": 31,
        },
    }
    ob = S._format_observation_block(block, render_charts=False)
    assert ob["is_manual"] is True
    assert ob["purge_count"] == "---"
    assert ob["shutdown_hours_fmt"] == "---"


# ─────────────────── регресс: сенсорный путь не изменился ───────────────────

def test_sensor_snapshot_behaviour_unchanged():
    sensor = {"q_total_median": 12.5, "days": 31, "utilization_pct": 95.0}
    obs = _obs(sensor)
    assert obs["purge_count"] == 0
    assert obs["reagent_count"] == 0
    assert obs["downtime_hours"] == 0.0
    assert round(obs["working_hours"], 1) == 706.8

    cmp_ = S.build_comparison(obs, ADAPT)
    assert cmp_["delta_purge_count"] == 4

    block = {
        "block_id": 2, "well_id": 1, "title": "B2", "comment": "", "params": {},
        "data_snapshot": {
            **sensor, "is_b2": True, "shutdown_min_total": 120,
            "purge_count": 3, "date_from": "2025-01-01",
            "date_to": "2025-01-31",
        },
    }
    ob = S._format_observation_block(block, render_charts=False)
    assert ob["is_manual"] is False
    assert ob["purge_count"] == 3
    assert ob["shutdown_min_total"] == 120
    assert ob["shutdown_hours_fmt"] == "2.0"


def test_zero_delta_still_prints_zero_not_plus_zero():
    """Регресс формата: нулевая дельта печатается '0', а не '+0'."""
    out = S._format_comparison({"delta_purge_count": 0, "delta_reagent_count": 2})
    assert out["delta_purge_count_fmt"] == "0"
    assert out["delta_reagent_count_fmt"] == "+2"
    out_none = S._format_comparison({})
    assert out_none["delta_purge_count_fmt"] == "---"
