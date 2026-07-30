#!/usr/bin/env python3
"""Сборка списка ЦЕЛЬНЫХ предложений, которые код склеивает из кусков.

Зачем: в каталоге строк (scripts/i18n_extract.py) треть Python-литералов —
обрывки вида 'Этап ', 'продолжался', 'сут. (с', 'по'. Переводить их по
отдельности нельзя: в английском другой порядок слов, склейка тем же кодом
даст мусор. Такие места надо переводить ЦЕЛЫМ предложением с подстановками.

Скрипт находит выражения, которые собирают текст:
  • f-строки            (ast.JoinedStr)
  • конкатенацию строк  ('текст ' + var + ' текст')
  • '%'-форматирование  ('текст %s' % val)
  • str.format()        ('текст {}'.format(val))
и восстанавливает по ним шаблон предложения: значения заменяются на {…}.

На выходе — csv: шаблон RU, место в коде, пустая колонка EN.
Это и есть точный объём работы «переписать генераторы».

Запуск:
    python scripts/i18n_sentences.py --out docs/tz/i18n_sentences.csv
"""
from __future__ import annotations

import argparse
import ast
import csv
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PY_FILES = [
    "backend/services/adaptation_report_service.py",
    "backend/services/customer_daily_service.py",
    "backend/services/comparison_service.py",
    "backend/services/observation_chapter_renderer.py",
    "backend/services/reagent_effectiveness_service.py",
]

CYR = re.compile(r"[А-Яа-яЁё]")
LOG_CALLS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}


def has_cyr(s: str) -> bool:
    return len(CYR.findall(s)) >= 2


def _ph(node: ast.AST) -> str:
    """Подстановку показываем осмысленно: {well.number}, {qty}, {…}."""
    try:
        src = ast.unparse(node)
    except Exception:  # noqa: BLE001
        return "{…}"
    src = re.sub(r"\s+", "", src)
    if len(src) > 28:
        src = src[:25] + "…"
    return "{" + src + "}"


def render(node: ast.AST) -> str | None:
    """Восстановить шаблон предложения из выражения-склейки."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                parts.append(_ph(v.value))
            else:
                parts.append("{…}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = render(node.left), render(node.right)
        if left is None:
            left = _ph(node.left)
        if right is None:
            right = _ph(node.right)
        return left + right
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left = render(node.left)
        if left is None:
            return None
        # '%s' → {…}: конкретные значения не важны, важна форма предложения
        return re.sub(r"%[-+ #0-9.]*[sdfgr]", "{…}", left)
    if isinstance(node, ast.Call):
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr == "format":
            base = render(fn.value)
            if base is not None:
                return re.sub(r"\{[^}]*\}", "{…}", base)
    return None


class Collector(ast.NodeVisitor):
    def __init__(self, rel: str):
        self.rel = rel
        self.out: list[tuple[str, int, str]] = []
        self._skip: set[int] = set()

    def visit_Call(self, node):
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if name in LOG_CALLS:
            for sub in ast.walk(node):
                self._skip.add(id(sub))
            return
        self.generic_visit(node)

    def _try(self, node) -> None:
        if id(node) in self._skip:
            return
        tpl = render(node)
        if tpl and has_cyr(tpl) and ("{" in tpl):
            self.out.append((self.rel, node.lineno, tpl))

    def visit_JoinedStr(self, node):
        self._try(node)          # вложенные f-строки уже внутри шаблона

    def visit_BinOp(self, node):
        self._try(node)
        # не спускаемся внутрь: иначе одно предложение попадёт кусками


def collect(rel: str) -> list[tuple[str, int, str]]:
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    c = Collector(rel)
    c.visit(tree)
    return c.out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/tz/i18n_sentences.csv")
    args = ap.parse_args()

    rows: list[tuple[str, int, str]] = []
    for f in PY_FILES:
        rows += collect(f)

    uniq: dict[str, str] = {}
    per_file: dict[str, int] = {}
    for rel, ln, tpl in rows:
        tpl = re.sub(r"\s+", " ", tpl).strip()
        if not tpl or tpl in uniq:
            continue
        uniq[tpl] = f"{rel}:{ln}"
        per_file[rel] = per_file.get(rel, 0) + 1

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["id", "источник", "RU (шаблон предложения)", "EN"])
        for i, (tpl, where) in enumerate(sorted(uniq.items(), key=lambda kv: kv[1]), 1):
            w.writerow([i, where, tpl, ""])

    print(f"файл: {out}")
    print(f"  цельных предложений-шаблонов: {len(uniq)}")
    for f, n in sorted(per_file.items(), key=lambda kv: -kv[1]):
        print(f"    {n:4d}  {f.split('/')[-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
