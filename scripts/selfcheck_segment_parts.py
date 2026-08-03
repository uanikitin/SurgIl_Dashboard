#!/usr/bin/env python3
"""PB-V2 Hardening — self-check для контракта segment_analysis parts/snapshot.

Запуск:
    python scripts/selfcheck_segment_parts.py

Проверяет:
  1) HTML PART_LABELS.segment_analysis == PDF SEGMENT_ANALYSIS_RENDER_PARTS
     + SEGMENT_ANALYSIS_PDF_EXCLUDED_PARTS.
  2) SEGMENT_ANALYSIS_RENDER_PARTS содержит ровно ожидаемый список.
  3) PAV parts не входят в PDF render parts и входят в excluded.
  4) dual_comparison не входит в render parts и входит в always-on.
  5) `_DEFAULT_SEGMENT_PARTS` импортирован из shared constant.
  6) Legacy snapshot без schema_version рендерится без ошибок.
  7) Snapshot с schema_version=1 рендерится штатно (без warning).
  8) Snapshot с schema_version=999 не падает + пишет log.warning.

Exit code 0 при успехе, 1 при первом FAIL.
"""
from __future__ import annotations

import logging
import re
import sys
from io import StringIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.constants.segment_parts import (  # noqa: E402
    SEGMENT_ANALYSIS_RENDER_PARTS,
    SEGMENT_ANALYSIS_PDF_EXCLUDED_PARTS,
    SEGMENT_ANALYSIS_ALWAYS_ON_PARTS,
    SEGMENT_SNAPSHOT_SCHEMA_VERSION_SUPPORTED,
)

EXPECTED_RENDER_PARTS = (
    "prefix_note",
    "q_segment_chart",
    "segments_table",
    "descriptions",
    "cp_descriptions",
    "description",
    "suffix_note",
)
EXPECTED_PAV_PARTS = ("pav_card", "signs_table")
EXPECTED_ALWAYS_ON = ("dual_comparison",)

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'[OK]  ' if cond else '[FAIL]'} {name}{(' — ' + detail) if detail else ''}")
    if not cond:
        failures.append(name)


def _parse_html_parts() -> list[str]:
    """Извлекает PART_LABELS.segment_analysis из HTML — источника правды."""
    html = (REPO_ROOT / "backend/templates/customer_daily.html").read_text(encoding="utf-8")
    m = re.search(r"segment_analysis:\s*\[(.*?)\],\s*\};\s*\/\/", html, re.S)
    if not m:
        raise RuntimeError("PART_LABELS.segment_analysis блок не найден в HTML")
    return re.findall(r"\[\s*'([^']+)'", m.group(1))


# ── Section 1: HTML ↔ PDF parts symmetry ─────────────────────────────
print("\n── Section 1: HTML ↔ PDF parts symmetry ──")
html_keys = set(_parse_html_parts())
pdf_render = set(SEGMENT_ANALYSIS_RENDER_PARTS)
pdf_excluded = set(SEGMENT_ANALYSIS_PDF_EXCLUDED_PARTS)
pdf_always = set(SEGMENT_ANALYSIS_ALWAYS_ON_PARTS)

union = pdf_render | pdf_excluded
check(
    "HTML PART_LABELS = render ∪ excluded",
    html_keys == union,
    detail=f"missing={sorted(html_keys - union)}  extra={sorted(union - html_keys)}",
)
check("render ∩ excluded == ∅", pdf_render.isdisjoint(pdf_excluded))
check("render ∩ always_on == ∅", pdf_render.isdisjoint(pdf_always))
check("excluded ∩ always_on == ∅", pdf_excluded.isdisjoint(pdf_always))
check("dual_comparison ∉ HTML PART_LABELS", "dual_comparison" not in html_keys,
      detail="dual_comparison не должен быть checkbox-частью")

# ── Section 2: explicit content checks ───────────────────────────────
print("\n── Section 2: explicit content of constants ──")
check(
    "SEGMENT_ANALYSIS_RENDER_PARTS == expected",
    tuple(SEGMENT_ANALYSIS_RENDER_PARTS) == EXPECTED_RENDER_PARTS,
    detail=str(SEGMENT_ANALYSIS_RENDER_PARTS),
)
check(
    "PAV parts in excluded",
    set(EXPECTED_PAV_PARTS).issubset(pdf_excluded),
    detail=str(pdf_excluded),
)
check(
    "PAV parts NOT in render",
    set(EXPECTED_PAV_PARTS).isdisjoint(pdf_render),
)
check(
    "dual_comparison in always-on, not in render",
    "dual_comparison" in pdf_always and "dual_comparison" not in pdf_render,
)
check(
    "SUPPORTED schema version == 1",
    SEGMENT_SNAPSHOT_SCHEMA_VERSION_SUPPORTED == 1,
)

# ── Section 3: _DEFAULT_SEGMENT_PARTS импортирован из shared constant ─
print("\n── Section 3: _DEFAULT_SEGMENT_PARTS wired to shared constant ──")
from backend.services import adaptation_report_service as ars  # noqa: E402
check(
    "_DEFAULT_SEGMENT_PARTS is shared SEGMENT_ANALYSIS_RENDER_PARTS",
    ars._DEFAULT_SEGMENT_PARTS is SEGMENT_ANALYSIS_RENDER_PARTS,
)

# ── Section 4: schema_version handling — formatter behaviour ─────────
print("\n── Section 4: schema_version handling ──")

# Минимально-валидный snapshot для formatter (ok=True + ровно 1 сегмент,
# чтобы пройти проверку has_data).
def _min_snap(*, schema_version=None) -> dict:
    snap = {
        "ok": True,
        "well_number": "T",
        "date_from": "2026-01-01", "date_to": "2026-01-02",
        "days_count": 2, "n_points": 2,
        "chart_data": {
            "dates": ["2026-01-01", "2026-01-02"],
            "q_total": [10.0, 10.0],
            "q_working": [11.0, 11.0],
            "shutdown_min": [0, 0],
        },
        "segments_extended": [
            {"num": 1, "start_idx": 0, "end_idx": 2,
             "start": "01.01.2026", "end": "02.01.2026",
             "days": 2, "type": "стаб.", "color": "#3b82f6",
             "mean_q": 10.0, "mean_q_working": 11.0,
             "mean_dp": 1.0, "mean_shutdown": 0.0, "working_pct": 100.0,
             "slope_total": 0.0, "intercept_total": 10.0,
             "slope_working": 0.0, "intercept_working": 11.0},
        ],
        "cp_marks": [], "shutdown_clusters": [],
        "dual_summary": {"primary_cp_count": 0, "working_cp_count": 0,
                          "common_count": 0, "common_dates": [],
                          "only_total_dates": [], "only_working_dates": []},
    }
    if schema_version is not None:
        snap["schema_version"] = schema_version
    return snap


def _capture_warnings(fn):
    """Run fn, capture log records emitted to the module logger."""
    buf = StringIO()
    h = logging.StreamHandler(buf)
    h.setLevel(logging.WARNING)
    target = logging.getLogger("backend.services.adaptation_report_service")
    target.addHandler(h)
    target.setLevel(logging.WARNING)
    try:
        result = fn()
    finally:
        target.removeHandler(h)
    return result, buf.getvalue()


def _run_formatter(snap):
    block = {"block_id": "selfcheck", "title": "t", "comment": "",
             "params": {}, "data_snapshot": snap,
             "prefix_note": "", "suffix_note": ""}
    return ars._format_segment_block(block, render_charts=False)


# 4a. Legacy snapshot — без schema_version
fmt, warns = _capture_warnings(lambda: _run_formatter(_min_snap()))
check("Legacy snapshot (no schema_version) renders", fmt.get("has_data") is True)
check("Legacy snapshot — no WARNING emitted",
      "schema_version" not in warns,
      detail="(warnings captured: " + repr(warns)[:120] + ")")

# 4b. schema_version=1 — штатно
fmt, warns = _capture_warnings(lambda: _run_formatter(_min_snap(schema_version=1)))
check("schema_version=1 renders", fmt.get("has_data") is True)
check("schema_version=1 — no WARNING emitted",
      "schema_version" not in warns)

# 4c. schema_version=999 — не падает + warning
fmt, warns = _capture_warnings(lambda: _run_formatter(_min_snap(schema_version=999)))
check("schema_version=999 renders (no exception)",
      fmt.get("has_data") is True)
check("schema_version=999 produces WARNING",
      "schema_version=999" in warns,
      detail="captured: " + repr(warns)[:160])

# 4d. schema_version=невалидное (str) — без падения, трактуется как 1
fmt, warns = _capture_warnings(
    lambda: _run_formatter({**_min_snap(), "schema_version": "junk"})
)
check("schema_version=junk renders without crash",
      fmt.get("has_data") is True)
check("schema_version=junk — no WARNING emitted (treated as 1)",
      "schema_version=" not in warns)

# ── Summary ──────────────────────────────────────────────────────────
print("\n── Summary ──")
if failures:
    print(f"FAIL ({len(failures)} check(s)):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("ALL OK — PB-V2 contract self-check passed.")
sys.exit(0)
