#!/usr/bin/env python3
"""Извлечение каталога русских фраз отчёта для перевода (RU→EN).

Зачем: текст отчёта лежит В ДВУХ местах — литералами в LaTeX-шаблонах и
строками в Python-генераторах (они отдают готовый latex_content). Перевести
только шаблоны недостаточно: получится английский каркас с русским телом.
Скрипт собирает ОБА источника в один каталог, который вычитывается один раз
и дальше подключается и в .tex, и в Python.

Что НЕ попадает в каталог (осознанно):
  • docstring'и и комментарии — не печатаются;
  • сообщения логов (log.*, logging.*, warnings.warn) — не для заказчика;
  • имена полей/ключи словарей в квадратных скобках — это доступ к данным;
  • строки короче 2 букв.

Колонка seen: фраза найдена в тексте уже собранного PDF (см. --pdf) —
значит она точно печатается, её переводить в первую очередь.

Запуск:
    python scripts/i18n_extract.py --out docs/tz/i18n_report_catalog.csv \
        --pdf /path/brief_ru.pdf --pdf /path/full_ru.pdf
"""
from __future__ import annotations

import argparse
import ast
import csv
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Источники текста отчёта. Порядок = приоритет в каталоге.
TEX_FILES = [
    "backend/templates/latex/_attached_blocks.tex",
    "backend/templates/latex/adaptation_report.tex",
]
PY_FILES = [
    "backend/services/adaptation_report_service.py",
    "backend/services/customer_daily_service.py",
    "backend/services/comparison_service.py",
    "backend/services/observation_chapter_renderer.py",
    "backend/services/reagent_effectiveness_service.py",
]

CYR = re.compile(r"[А-Яа-яЁё]")
# Функции, чьи аргументы — не пользовательский текст.
LOG_CALLS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}


def has_cyr(s: str) -> bool:
    return len(CYR.findall(s)) >= 2


# ─────────────────────────── Python ───────────────────────────

class PyStrings(ast.NodeVisitor):
    """Собирает строковые литералы с кириллицей, кроме логов и докстрингов."""

    def __init__(self, path: str):
        self.path = path
        self.found: list[tuple[int, str]] = []
        self._skip: set[int] = set()   # id() узлов-докстрингов и логов

    def _mark_docstring(self, node) -> None:
        body = getattr(node, "body", None)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            self._skip.add(id(body[0].value))

    def visit_Module(self, node):
        self._mark_docstring(node); self.generic_visit(node)

    def visit_FunctionDef(self, node):
        self._mark_docstring(node); self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node):
        self._mark_docstring(node); self.generic_visit(node)

    def visit_ClassDef(self, node):
        self._mark_docstring(node); self.generic_visit(node)

    def visit_Call(self, node):
        fn = node.func
        name = getattr(fn, "attr", None) or getattr(fn, "id", None)
        if name in LOG_CALLS:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    self._skip.add(id(sub))
        self.generic_visit(node)

    def visit_Constant(self, node):
        if isinstance(node.value, str) and id(node) not in self._skip and has_cyr(node.value):
            self.found.append((node.lineno, node.value))
        self.generic_visit(node)


def extract_py(rel: str) -> list[tuple[str, int, str]]:
    src = (ROOT / rel).read_text(encoding="utf-8")
    tree = ast.parse(src)
    v = PyStrings(rel)
    v.visit(tree)
    return [(rel, ln, s) for ln, s in v.found]


# ─────────────────────────── LaTeX ───────────────────────────

# Строку .tex чистим от разметки, оставляя человеческий текст.
TEX_STRIP = [
    (re.compile(r"\\VAR\{[^}]*\}"), " "),        # подстановки значений
    (re.compile(r"\\BLOCK\{[^}]*\}"), " "),      # управляющие конструкции
    (re.compile(r"\\[a-zA-Z]+\*?"), " "),        # команды LaTeX
    (re.compile(r"[{}$&%~^_\\]"), " "),
]


def _clean_tex(line: str) -> str:
    txt = line
    for rx, rep in TEX_STRIP:
        txt = rx.sub(rep, txt)
    return re.sub(r"\s+", " ", txt).strip()


def extract_tex(rel: str) -> list[tuple[str, int, str]]:
    """Абзац .tex переносится по строкам — склеиваем его обратно в одну фразу.

    Иначе в каталог попадают обрывки («...расширенные метрики»), которые
    невозможно перевести: переводчик не видит начала предложения.
    """
    out: list[tuple[str, int, str]] = []
    in_dict = False
    buf: list[str] = []
    buf_ln = 0

    def flush() -> None:
        nonlocal buf, buf_ln
        if buf:
            txt = re.sub(r"\s+", " ", " ".join(buf)).strip(" .,;:")
            if has_cyr(txt) and len(txt) > 2:
                out.append((rel, buf_ln, txt))
        buf = []

    for ln, raw in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        # словарь _T уже локализован — берём пары ключ-значение отдельной веткой
        if line.startswith("\\BLOCK{ set _T = {"):
            flush(); in_dict = True
        if in_dict:
            m = re.match(r"\s*'([a-z0-9_]+)':\s*'(.*?)',?\s*$", line)
            if m and has_cyr(m.group(2)):
                out.append((rel, ln, m.group(2)))
            if line.startswith("} }"):
                in_dict = False
            continue
        # границы абзаца: пустая строка, комментарий, управляющая конструкция
        if (not line or line.startswith("%#") or line.startswith("%%")
                or line.startswith("\\BLOCK{") or line.startswith("\\end{")
                or line.startswith("\\begin{") or line == "}"):
            flush()
            continue
        txt = _clean_tex(line)
        if not has_cyr(txt):
            flush()
            continue
        if not buf:
            buf_ln = ln
        buf.append(txt)
    flush()
    return out


# ─────────────────────────── PDF (пометка «печатается») ───────────────────────────

def pdf_text(paths: list[str]) -> str:
    try:
        import fitz  # PyMuPDF
    except ImportError:
        print("PyMuPDF не установлен — колонка seen будет пустой", file=sys.stderr)
        return ""
    chunks = []
    for p in paths:
        try:
            chunks.append("\n".join(pg.get_text() for pg in fitz.open(p)))
        except Exception as e:  # noqa: BLE001
            print(f"не смог прочитать {p}: {e}", file=sys.stderr)
    return "\n".join(chunks)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/tz/i18n_report_catalog.csv")
    ap.add_argument("--pdf", action="append", default=[],
                    help="собранный русский PDF — пометить реально печатаемые фразы")
    args = ap.parse_args()

    rows: list[tuple[str, int, str]] = []
    for f in TEX_FILES:
        rows += extract_tex(f)
    for f in PY_FILES:
        rows += extract_py(f)

    printed = pdf_text(args.pdf)

    # Дедупликация по тексту фразы; храним первое место встречи и общее число.
    seen: dict[str, dict] = {}
    for rel, ln, txt in rows:
        txt = txt.strip()
        if not txt or not has_cyr(txt):
            continue
        rec = seen.setdefault(txt, {"where": f"{rel}:{ln}", "n": 0,
                                    "kind": "tex" if rel.endswith(".tex") else "py"})
        rec["n"] += 1

    def is_printed(phrase: str) -> str:
        if not printed:
            return ""
        probe = phrase.strip()[:40]
        return "да" if probe and probe in printed else ""

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["id", "источник", "тип", "печатается", "RU", "EN"])
        for i, (txt, rec) in enumerate(
                sorted(seen.items(), key=lambda kv: (kv[1]["kind"], kv[1]["where"])), 1):
            w.writerow([i, rec["where"], rec["kind"], is_printed(txt), txt, ""])

    n_print = sum(1 for t in seen if is_printed(t))
    print(f"каталог: {out_path}")
    print(f"  всего уникальных фраз: {len(seen)}")
    print(f"  из них печатается в PDF: {n_print}")
    print(f"  из .tex: {sum(1 for r in seen.values() if r['kind']=='tex')}"
          f" · из Python: {sum(1 for r in seen.values() if r['kind']=='py')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
