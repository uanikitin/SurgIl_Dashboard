"""Shared LaTeX utilities — xelatex binary discovery and execution."""
from __future__ import annotations

import logging
import shutil
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)
_cached_path: str | None = None

# Таймаут компиляции (сек). Обычный документ ~10-30с, 120с — с запасом.
XELATEX_TIMEOUT_S = 120


def run_xelatex(
    tex_path: str | Path,
    output_dir: str | Path,
    job_name: str,
    max_retries: int = 2,
    retry_delay: float = 1.0,
) -> subprocess.CompletedProcess:
    """
    Run xelatex with retry logic for transient failures (SIGSEGV, etc.).

    ВАЖНО: используем subprocess.call с выводом в файлы, БЕЗ cwd.
    Это позволяет Python использовать posix_spawn вместо fork+exec.
    В многопоточном сервере (uvicorn) fork+exec вызывает SIGSEGV
    на teardown PROJ/sqlite в forked child ДО exec.

    Parameters
    ----------
    tex_path : path to .tex file
    output_dir : output directory for PDF
    job_name : base name for output files
    max_retries : number of retry attempts for transient failures
    retry_delay : seconds to wait between retries

    Returns
    -------
    CompletedProcess on success

    Raises
    ------
    subprocess.CalledProcessError if all retries fail
    """
    tex_abs = str(Path(tex_path).resolve())
    out_dir_abs = str(Path(output_dir).resolve())
    pdf_path = Path(output_dir) / f"{job_name}.pdf"
    log_path = Path(output_dir) / f"{job_name}.log"

    cmd = [
        find_xelatex(),
        "-interaction=nonstopmode",
        "-halt-on-error",
        f"-output-directory={out_dir_abs}",
        f"-jobname={job_name}",
        tex_abs,
    ]

    # Фиксированные пути для out/err — как в daily_report_service.py
    out_file = Path(output_dir) / f"{job_name}.xelatex.out"
    err_file = Path(output_dir) / f"{job_name}.xelatex.err"

    def _run_once() -> tuple[int, str, str]:
        """Run xelatex once, return (rc, stdout, stderr)."""
        with open(out_file, 'wb') as _o, open(err_file, 'wb') as _e:
            try:
                # ВАЖНО: close_fds=False + отсутствие cwd= позволяют Python
                # использовать posix_spawn вместо fork+exec. Это критично:
                # в многопоточном сервере с PROJ/sqlite fork вызывает SIGSEGV
                # в child ДО exec (cleanup sqlite в atfork handler).
                # xelatex — доверенный бинарник, наследование fd безопасно.
                rc = subprocess.call(
                    cmd,
                    stdout=_o,
                    stderr=_e,
                    timeout=XELATEX_TIMEOUT_S,
                    close_fds=False,  # Для posix_spawn
                )
            except subprocess.TimeoutExpired:
                log.error("[xelatex] timeout after %ds (%s)", XELATEX_TIMEOUT_S, job_name)
                rc = -1

        def _read(f: Path) -> str:
            try:
                return f.read_text(encoding='utf-8', errors='ignore') if f.exists() else ''
            except OSError:
                return ''

        return rc, _read(out_file), _read(err_file)

    last_rc = 0
    last_stdout = ''
    last_stderr = ''

    for attempt in range(max_retries + 1):
        rc, stdout, stderr = _run_once()
        last_rc, last_stdout, last_stderr = rc, stdout, stderr

        if rc == 0:
            # Успех
            return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

        # PDF может быть создан даже при warnings (nonstopmode)
        if pdf_path.exists():
            log.warning("[xelatex] rc=%d but PDF exists, treating as success", rc)
            return subprocess.CompletedProcess(cmd, 0, stdout, stderr)

        # Проверяем: xelatex не стартовал (SIGSEGV до exec)?
        # Признак: нет вывода И нет .log-файла
        no_output = not stdout.strip() and not stderr.strip()
        no_log = not log_path.exists()

        if no_output and no_log and attempt < max_retries:
            log.warning(
                "[xelatex] attempt %d/%d: не стартовал (rc=%s, вывода нет) — повтор через %.1fs",
                attempt + 1, max_retries + 1, rc, retry_delay
            )
            time.sleep(retry_delay)
            continue

        # Обычная ошибка компиляции или последняя попытка
        if attempt < max_retries:
            log.warning(
                "[xelatex] attempt %d/%d failed (rc=%s), retrying in %.1fs...",
                attempt + 1, max_retries + 1, rc, retry_delay
            )
            time.sleep(retry_delay)
        else:
            break

    # Все попытки исчерпаны
    raise subprocess.CalledProcessError(
        returncode=last_rc,
        cmd=cmd,
        output=last_stdout + last_stderr,
    )


def find_xelatex() -> str:
    """Find xelatex binary: system PATH, then TinyTeX user install."""
    global _cached_path
    if _cached_path:
        return _cached_path

    path = shutil.which("xelatex")
    if path:
        _cached_path = path
        return path

    # Search known TinyTeX / MacTeX locations
    candidates = [
        Path.home() / ".TinyTeX" / "bin" / "x86_64-linux" / "xelatex",
        Path("/opt/render/project/src/.tinytex/bin/x86_64-linux/xelatex"),
        # macOS MacTeX
        Path("/Library/TeX/texbin/xelatex"),
        Path("/usr/local/texlive/2024/bin/universal-darwin/xelatex"),
        Path("/usr/local/texlive/2025/bin/universal-darwin/xelatex"),
        # macOS TinyTeX
        Path.home() / "Library" / "TinyTeX" / "bin" / "universal-darwin" / "xelatex",
    ]
    for tinytex in candidates:
        if tinytex.exists():
            _cached_path = str(tinytex)
            return _cached_path

    raise FileNotFoundError(
        "xelatex not found. Install texlive-xetex or TinyTeX."
    )
