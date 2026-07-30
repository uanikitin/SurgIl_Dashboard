"""
Смок-тесты для backend/services/chapter_pdf_cache.py.

БД не нужна: мокаем Session (db.execute(...).fetchone() / db.get(...)).
Файловая система — через tmp_path (CACHE_ROOT патчится на tmp_path).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import backend.services.chapter_pdf_cache as cpc


def _fake_db(max_updated_at: datetime | None) -> MagicMock:
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = (max_updated_at,)
    return db


def _make_src_pdf(tmp_path: Path) -> Path:
    p = tmp_path / "src.pdf"
    p.write_bytes(b"%PDF-1.4 fake")
    return p


# ---------------------------------------------------------------------------
# Главы (chapter_paths / is_chapter_cache_valid / save_chapter_pdf)
# ---------------------------------------------------------------------------

def test_chapter_cache_missing_is_invalid(tmp_path, monkeypatch):
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    db = _fake_db(None)
    assert cpc.is_chapter_cache_valid(db, well_id=1, chapter="observation", req={}) is False


def test_save_then_valid_with_same_params_and_no_newer_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    src = _make_src_pdf(tmp_path)
    req = {"obs_from": datetime(2026, 1, 1), "obs_to": datetime(2026, 1, 10)}

    block_ts = datetime(2026, 1, 5, 12, 0, 0)
    db = _fake_db(block_ts)
    cpc.save_chapter_pdf(db, well_id=1, chapter="observation", src_pdf_path=src, req=req)

    pdf_path = cpc.get_chapter_pdf_path(1, "observation")
    assert pdf_path is not None and pdf_path.exists(), "PDF главы не сохранён"

    # Тот же max(updated_at) → кэш валиден
    db2 = _fake_db(block_ts)
    assert cpc.is_chapter_cache_valid(db2, well_id=1, chapter="observation", req=req) is True


def test_cache_invalid_after_newer_block_update(tmp_path, monkeypatch):
    """Блок главы обновился ПОСЛЕ сборки кэша → is_chapter_cache_valid=False."""
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    src = _make_src_pdf(tmp_path)
    req = {"obs_from": datetime(2026, 1, 1), "obs_to": datetime(2026, 1, 10)}

    built_ts = datetime(2026, 1, 5, 12, 0, 0)
    db_at_build = _fake_db(built_ts)
    cpc.save_chapter_pdf(db_at_build, well_id=1, chapter="observation", src_pdf_path=src, req=req)

    # Блок поменялся после сборки (updated_at позже built_ts)
    newer_ts = built_ts + timedelta(hours=1)
    db_after_edit = _fake_db(newer_ts)
    assert cpc.is_chapter_cache_valid(db_after_edit, well_id=1, chapter="observation", req=req) is False


def test_cache_invalid_after_params_change(tmp_path, monkeypatch):
    """Даты этапа наблюдения изменились в форме → кэш невалиден, даже если блоки не менялись."""
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    src = _make_src_pdf(tmp_path)
    req_a = {"obs_from": datetime(2026, 1, 1), "obs_to": datetime(2026, 1, 10)}
    req_b = {"obs_from": datetime(2026, 2, 1), "obs_to": datetime(2026, 2, 10)}

    ts = datetime(2026, 1, 5, 12, 0, 0)
    db = _fake_db(ts)
    cpc.save_chapter_pdf(db, well_id=1, chapter="observation", src_pdf_path=src, req=req_a)

    db2 = _fake_db(ts)
    assert cpc.is_chapter_cache_valid(db2, well_id=1, chapter="observation", req=req_b) is False


def test_max_block_updated_at_none_for_chapter_without_block_tie(tmp_path, monkeypatch):
    """well_info/customer_data/charts_compare/comparison не завязаны на блоки —
    max_block_updated_at всегда None (SQL не выполняется)."""
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    db = MagicMock()
    assert cpc.max_block_updated_at(db, well_id=1, chapter="well_info") is None
    db.execute.assert_not_called()


# ---------------------------------------------------------------------------
# Период-отчёты (period_paths / is_period_cache_valid / save_period_pdf)
# ---------------------------------------------------------------------------

def _fake_period_db(pr_updated_at: datetime, block_max: datetime | None) -> MagicMock:
    db = MagicMock()
    db.get.return_value = SimpleNamespace(updated_at=pr_updated_at)
    db.execute.return_value.fetchone.return_value = (block_max,)
    return db


def test_period_cache_missing_is_invalid(tmp_path, monkeypatch):
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    db = _fake_period_db(datetime(2026, 1, 1), None)
    assert cpc.is_period_cache_valid(db, well_id=1, report_id=42) is False


def test_period_save_then_valid(tmp_path, monkeypatch):
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    src = _make_src_pdf(tmp_path)
    pr_updated = datetime(2026, 1, 1, 10, 0, 0)
    block_ts = datetime(2026, 1, 2, 0, 0, 0)

    db = _fake_period_db(pr_updated, block_ts)
    cpc.save_period_pdf(db, well_id=1, report_id=42, src_pdf_path=src)

    assert cpc.get_period_pdf_path(1, 42) is not None

    db2 = _fake_period_db(pr_updated, block_ts)
    assert cpc.is_period_cache_valid(db2, well_id=1, report_id=42) is True


def test_period_cache_invalid_on_report_no_shift(tmp_path, monkeypatch):
    """Набор периодов изменился → «Отчёт №N» сдвинулся → кэш с другим номером невалиден."""
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    src = _make_src_pdf(tmp_path)
    pr_updated = datetime(2026, 1, 1, 10, 0, 0)
    block_ts = datetime(2026, 1, 2, 0, 0, 0)

    db = _fake_period_db(pr_updated, block_ts)
    cpc.save_period_pdf(db, well_id=1, report_id=42, src_pdf_path=src, report_no=4)

    db2 = _fake_period_db(pr_updated, block_ts)
    assert cpc.is_period_cache_valid(db2, well_id=1, report_id=42, expected_no=4) is True
    assert cpc.is_period_cache_valid(db2, well_id=1, report_id=42, expected_no=3) is False


def test_period_cache_invalid_after_report_updated(tmp_path, monkeypatch):
    """PeriodReport.updated_at изменился (переименование/смена дат) → невалиден."""
    monkeypatch.setattr(cpc, "CACHE_ROOT", tmp_path)
    src = _make_src_pdf(tmp_path)
    pr_updated = datetime(2026, 1, 1, 10, 0, 0)
    block_ts = datetime(2026, 1, 2, 0, 0, 0)

    db = _fake_period_db(pr_updated, block_ts)
    cpc.save_period_pdf(db, well_id=1, report_id=42, src_pdf_path=src)

    db2 = _fake_period_db(pr_updated + timedelta(minutes=1), block_ts)
    assert cpc.is_period_cache_valid(db2, well_id=1, report_id=42) is False
