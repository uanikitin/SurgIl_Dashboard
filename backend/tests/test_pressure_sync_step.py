"""
Регрессионный тест _step_sync_csv (P2).

БД и сеть не нужны. Использует monkeypatch LORA_ROOT на tmp_path
с фейковым sync_lora_csv.py.
"""
from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Fixture: подменяем LORA_ROOT на tmp_path с нужным sync_lora_csv.py
# ---------------------------------------------------------------------------

def _make_fake_sync(tmp_path: Path, script_body: str) -> None:
    """Записывает фейковый sync_lora_csv.py в tmp_path."""
    (tmp_path / "sync_lora_csv.py").write_text(textwrap.dedent(script_body))


def _run_step(tmp_path: Path, script_body: str) -> dict:
    """Пишет фейк-скрипт, подменяет LORA_ROOT, вызывает _step_sync_csv."""
    _make_fake_sync(tmp_path, script_body)

    import backend.services.pressure_pipeline as mod
    original_lora_root = mod.LORA_ROOT
    mod.LORA_ROOT = tmp_path
    try:
        return mod._step_sync_csv()
    finally:
        mod.LORA_ROOT = original_lora_root


# ---------------------------------------------------------------------------
# Ветка 1: stdout без 'Done:', exit(1) → error + stdout_tail + stderr_tail
# ---------------------------------------------------------------------------

def test_sync_no_done_line_returns_error(tmp_path: Path):
    script = """\
        import sys
        print("Starting sync...")
        print("Connecting to server...")
        sys.stderr.write("Connection error\\n")
        sys.exit(1)
    """
    result = _run_step(tmp_path, script)

    assert "error" in result, f"ожидали 'error' в result: {result}"
    assert "no Done line" in result["error"], (
        f"ожидали 'no Done line' в error, получили: {result['error']!r}"
    )
    assert "stdout_tail" in result, f"ожидали 'stdout_tail' в result: {result}"
    assert "stderr_tail" in result, f"ожидали 'stderr_tail' в result: {result}"


# ---------------------------------------------------------------------------
# Ветка 2: Done: downloaded=0, skipped=0, errors=0 → warning, нет error
# ---------------------------------------------------------------------------

def test_sync_zero_files_returns_warning(tmp_path: Path):
    script = """\
        print("Scanning server files...")
        print("Done: downloaded=0, skipped=0, errors=0")
    """
    result = _run_step(tmp_path, script)

    assert "error" not in result, f"не ожидали 'error', получили: {result}"
    assert result.get("warning") == "sync saw 0 files", (
        f"ожидали warning='sync saw 0 files', получили: {result.get('warning')!r}"
    )
    assert result.get("downloaded") == 0
    assert result.get("skipped") == 0
    assert result.get("errors") == 0


# ---------------------------------------------------------------------------
# Ветка 3: Done: downloaded=2, skipped=5, errors=0 → нормальный результат
# ---------------------------------------------------------------------------

def test_sync_success_parses_counts(tmp_path: Path):
    script = """\
        print("Downloading files from server...")
        print("Done: downloaded=2, skipped=5, errors=0")
    """
    result = _run_step(tmp_path, script)

    assert "error" not in result, f"не ожидали 'error', получили: {result}"
    assert "warning" not in result, f"не ожидали 'warning', получили: {result}"
    assert result == {"downloaded": 2, "skipped": 5, "errors": 0}, (
        f"неожиданный result: {result}"
    )
