#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Парсинг исторического журнала «Сургил Сводка работ.xlsx» → CSV для загрузки в events.

Фаза 1: только CSV. В БД ничего не пишет.

    python scripts/import_works_xlsx.py --xlsx "<путь>" --out-dir backend/generated/import

Результат:
    works_events.csv    — строки, готовые к загрузке в events
    works_rejected.csv  — строки, которые не удалось разобрать (с причиной)

Особенности исходника (проверено на файле от 2026-08-01):
  * лист = номер скважины (в колонке «№ скважины» тот же номер, конфликтов нет);
  * колонки съезжают (лист 61 без «Рзтр», листы 140/43/94 меняют Рзтр↔Ршл),
    поэтому индексы колонок определяются ПО ЗАГОЛОВКУ;
  * колонки tшл/Qг/Q жидкости/Рсеп/tсеп/Т накопл./V газа пустые во всём файле;
  * ~39 строк: оператор вписал в ячейку «Время» давление с двоеточием
    («Ртр 53:15» → Excel понял как 53 ч 15 мин). Настоящее время берём из примечания.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import re
import sys
from pathlib import Path

import openpyxl

# ---------------------------------------------------------------- реагенты
# Ключ — как написано в Excel (после strip), значение — имя в reagent_catalog.
# Подтверждено пользователем 2026-08-01 + прямые указания в примечаниях
# («вброс Суперфом», «вброс Ойлфом», «вброс Ликвид», «вброс SW-OF», «вброс fs 1251»).
REAGENT_MAP = {
    "SF": "Super Foam",
    "OF": "Oil Foam",
    "Oil Foam": "Oil Foam",
    "LF": "Liquid Foam",
    "Liquid Foam": "Liquid Foam",
    "SW": "SW-OF",
    "FS-1251": "1251",
    "1251": "1251",
    "FS-1259": "1259",
    "1259": "1259",
    "1253C": "1253",
    "TS": "TS",
    "BT-10": "BT-10",
    "ВТ-10": "BT-10",          # кириллические В и Т
    "Sand Stick": "Sand Stick",
    "Send Stick": "Sand Stick",
    "CO2": "CO2",
    "Chicko": "Chico",         # id15 слит с id13, каноническое имя — Chico
    "Chiko": "Chico",
    "CH": "Chico",
    "F": "Fluro",
    # разобрано с пользователем 2026-08-01, зеркалит таблицу reagent_alias
    "1257": "1257",
    "1233": "1233",
    "HA-FWF": "HA-FWF",
    "Antifreez": "Antifreeze",
    "SC-21": "1257",
    "SC21": "1257",
    "Skick-A": "SW-OF",
    "Slick-A": "SW-OF",
    "Slick stik A": "SW-OF",
    "Liquid Stick": "Liquid Foam",
    "лил фом": "Oil Foam",
    "ТХ": "TS",
    "HS": "1233",
}

# ------------------------------------------------------------- операторы
# Колонка 19 Excel → telegram user_id из таблицы users.
# Сопоставлено по полю users.full_name; неразрешённые имена дают user_id=0
# (имя всё равно сохраняется в description).
OPERATOR_MAP = {
    "Кыдырбай": 6238913206,        # users.full_name = '𝐾𝑖𝑑𝑖𝑟𝑏𝑎𝑦 𝐽𝑎𝑦𝑙𝑖𝑏𝑎𝑒𝑣𝑖𝑐ℎ'
    "Хайрулла": 7392840491,        # users.full_name = 'Хайрулла' (@Xayrulla85)
    "Серик": 6730772526,           # @skarakaev
    "Серик Каракаев": 6730772526,
    "Сабит": -1,                   # уволен, телеграм-аккаунта нет: синтетический id
}
# Общий чат бригады — тот же, в который пишет бот.
IMPORT_CHAT_ID = -4833184749

# Одна строка журнала = несколько вбросов. Разносим по минуте, чтобы события
# не слипались. Ключ — (лист, строка Excel).
COMBINED_INJECTIONS = {
    # «Вброс следующих стиков: 1-SF; 3-Chicko; 5-Slick Stick»
    ("54", 9): [("Super Foam", 1.0), ("Chico", 3.0), ("SW-OF", 5.0)],
}

# Вид работ в журнале записан «Вброс пенообразователя», но ни реагента, ни
# количества нет, а примечание описывает другое событие. Согласовано с
# пользователем 2026-08-01: 131:684-686 — полный цикл продувки.
RECLASSIFY = {
    ("120", 184): ("pressure", None),   # «Ртр 47,05 Ршл 46,70 19:52»
    ("131", 684): ("purge", "start"),   # «продувка вр 18:27»
    ("131", 685): ("purge", "press"),   # «набор статика 18:50»
    ("131", 686): ("purge", "stop"),    # «пуск в линию 19:50»
}

# ------------------------------------------------------------- виды работ
# Excel → (event_type, purge_phase)
WORK_MAP = {
    "Вброс пенообразователя": ("reagent", None),
    "Замер устьевых параметров скважины и Вброс пенообразователя": ("reagent", None),
    "Замер устьевых параметров скважины": ("pressure", None),
    "Продувка скважины": ("purge", "start"),
    "Продувки скважины": ("purge", "start"),
    "Набор давления": ("purge", "press"),
    "Пуск в линию": ("purge", "stop"),
    "Пуск скважины в линию": ("purge", "stop"),
    "Перезагрузка манометра": ("other", None),
    "Перезагрузка монометра": ("other", None),
    "Установка оборудования": ("equip", None),
    "Установка манометров": ("equip", None),
    "Установка электронных манометров": ("equip", None),
    "Монтаж и опрессовка оборудования": ("equip", None),
    "Демонтаж оборудования": ("equip", None),
    "Демоньаж оборудования": ("equip", None),
    "Демонтаж манометров": ("equip", None),
    "Замена штуцера": ("other", None),
    "Продувка штуцера": ("other", None),
}

HEADER_KEYS = (
    ("Дата", "d"),
    ("Время", "t"),
    ("№ скв", "w"),
    ("Наименование проделанных", "work"),
    ("Ртр", "p_tube"),
    ("Рзтр", "p_ann"),
    ("Ршл", "p_line"),
    ("Примечание", "note"),
    ("Кол-во", "qty"),
    ("Наименование пено", "reagent"),
)
OPERATOR_COL = 18  # 0-based, колонка 19: «Оператор» (заголовок есть не на всех листах)

FIELDS = [
    "src_sheet", "src_row", "well", "event_time", "event_type", "purge_phase",
    "reagent_raw", "reagent", "reagent_status", "qty", "p_tube", "p_line",
    "description", "operator", "user_id", "chat_id", "note_raw",
    "time_source", "p_source",
]

# «40,53» / «40.53» / «40:53» после метки давления
_P_LABEL = re.compile(r"(Ртр|Ршл|Рзтр)\s*[:\-]?\s*(\d{1,3})\s*[.,:]\s*(\d{1,2})", re.I)
_TIME = re.compile(r"(?<!\d)([01]?\d|2[0-3])\s*[:.]\s*([0-5]\d)(?!\d)")
# фрагменты вида «Ртр 56:58» — их нельзя принимать за время
_P_FRAGMENT = re.compile(r"(Ртр|Ршл|Рзтр)\s*[:\-]?\s*\d{1,3}\s*[.,:]\s*\d{1,2}", re.I)


def col_index(header_row) -> dict:
    """Индексы колонок по заголовку — исходник местами меняет их порядок."""
    idx = {}
    for j, raw in enumerate(header_row):
        h = "" if raw is None else str(raw).strip()
        if not h:
            continue
        for prefix, key in HEADER_KEYS:
            if h.startswith(prefix) and key not in idx:
                idx[key] = j
    return idx


def to_float(value):
    """Число из ячейки. '-', '≈5', пусто → None."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    s = str(value).strip().replace(",", ".")
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def time_from_note(note: str):
    """Время из примечания. Сначала выкидываем фрагменты «Ртр 56:58»."""
    if not note:
        return None
    cleaned = _P_FRAGMENT.sub(" ", note)
    m = _TIME.search(cleaned)
    if not m:
        return None
    return dt.time(int(m.group(1)), int(m.group(2)))


def pressures_from_note(note: str) -> dict:
    """Ртр/Ршл/Рзтр из текста примечания (для строк с испорченными ячейками)."""
    out = {}
    if not note:
        return out
    for label, whole, frac in _P_LABEL.findall(note):
        key = {"ртр": "p_tube", "ршл": "p_line", "рзтр": "p_ann"}[label.lower()]
        out.setdefault(key, float(f"{whole}.{frac}"))
    return out


def parse_time(cell, note: str):
    """
    Возвращает (time | None, source).
    datetime/timedelta в ячейке = испорченное значение (туда попало давление),
    настоящее время ищем в примечании.
    """
    if isinstance(cell, dt.time):
        return cell, "cell"
    if cell is None:
        t = time_from_note(note)
        return (t, "note") if t else (None, "missing")
    if isinstance(cell, (dt.datetime, dt.timedelta)):
        t = time_from_note(note)
        return (t, "note_after_broken_cell") if t else (None, "broken_cell")
    s = str(cell).strip()
    m = _TIME.fullmatch(s)
    if m:
        return dt.time(int(m.group(1)), int(m.group(2))), "cell"
    t = time_from_note(note)
    if t:
        return t, "note"
    m = _TIME.search(s)                      # «22:50-23:22» → начало интервала
    if m:
        return dt.time(int(m.group(1)), int(m.group(2))), "cell_range_start"
    return None, "unparsable"


def classify_work(work: str, note: str):
    """(event_type, purge_phase) или (None, None), если распознать нельзя."""
    if work:
        key = str(work).strip()
        if key in WORK_MAP:
            return WORK_MAP[key]
        return None, None
    text = (note or "").lower()
    if any(w in text for w in ("демонтаж", "установ", "снято", "шлюз", "манометр")):
        return "equip", None
    if text:
        return "other", None
    return None, None


def build_description(note, operator, p_ann_raw, extra) -> str:
    parts = []
    if note:
        parts.append(" ".join(str(note).split()))
    if p_ann_raw not in (None, "", "-"):
        parts.append(f"Рзтр: {p_ann_raw}")
    if operator:
        parts.append(f"Оператор: {operator}")
    parts.extend(extra)
    return " | ".join(parts)


def parse(xlsx_path: Path):
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    rows, rejected = [], []

    for ws in wb.worksheets:
        ws.reset_dimensions()
        sheet_rows = list(ws.iter_rows(values_only=True))
        if not sheet_rows:
            continue
        idx = col_index(sheet_rows[0])
        if "work" not in idx or "d" not in idx:
            continue                                   # служебный лист

        well = ws.title.strip()
        for row_no, raw in enumerate(sheet_rows[1:], start=2):
            row = list(raw) + [None] * 25
            get = lambda k: row[idx[k]] if k in idx else None

            note = get("note")
            note = str(note).strip() if note is not None else ""
            date_cell, time_cell, work = get("d"), get("t"), get("work")

            if date_cell is None and time_cell is None and work is None and not note:
                continue                               # пустая строка с заливкой

            def reject(reason):
                rejected.append({
                    "src_sheet": ws.title, "src_row": row_no, "well": well,
                    "reason": reason,
                    "date": str(date_cell), "time": repr(time_cell),
                    "work": str(work), "note": note.replace("\n", " "),
                    "reagent_raw": str(get("reagent")), "qty": str(get("qty")),
                })

            if not isinstance(date_cell, dt.datetime):
                reject(f"дата не распознана: {date_cell!r}")
                continue

            event_type, purge_phase = classify_work(work, note)
            if event_type is None:
                reject(f"вид работ не распознан: {work!r}")
                continue
            if (ws.title, row_no) in RECLASSIFY:
                event_type, purge_phase = RECLASSIFY[(ws.title, row_no)]

            time_val, time_source = parse_time(time_cell, note)
            extra_desc = []
            if time_val is None:
                # решение пользователя 2026-08-01: такие строки всё равно грузим,
                # время ставим на начало суток и помечаем это в description
                time_val, time_source = dt.time(0, 0), f"lost_{time_source}"
                extra_desc.append("время в исходнике утрачено, проставлено 00:00")

            # давления: испорченная ячейка времени = в строке были опечатки,
            # поэтому значения перепроверяем по тексту примечания
            p_tube, p_line = to_float(get("p_tube")), to_float(get("p_line"))
            p_source, notes_extra = "cell", extra_desc
            if time_source.endswith("broken_cell") or p_tube is None or p_line is None:
                from_note = pressures_from_note(note)
                for key, current in (("p_tube", p_tube), ("p_line", p_line)):
                    fixed = from_note.get(key)
                    if fixed is None:
                        continue
                    if current is None:
                        if key == "p_tube":
                            p_tube = fixed
                        else:
                            p_line = fixed
                        p_source = "note"
                    elif abs(fixed - current) > 0.005:
                        notes_extra.append(f"{key} в ячейке {current}, в примечании {fixed}")
                        if key == "p_tube":
                            p_tube = fixed
                        else:
                            p_line = fixed
                        p_source = "note_fixed"

            reagent_raw = get("reagent")
            if isinstance(reagent_raw, float):
                reagent_raw = str(int(reagent_raw))
            reagent_raw = str(reagent_raw).strip() if reagent_raw is not None else ""

            if not reagent_raw:
                reagent, reagent_status = "", ""
            elif reagent_raw in REAGENT_MAP:
                reagent, reagent_status = REAGENT_MAP[reagent_raw], "ok"
            else:
                reagent, reagent_status = "", "UNKNOWN"

            operator = row[OPERATOR_COL] if len(row) > OPERATOR_COL else None
            operator = str(operator).strip() if operator else ""

            qty = to_float(get("qty"))
            if reagent and qty is None:
                qty = 1.0          # «если не стоит количество, значит 1»

            event_dt = dt.datetime.combine(date_cell.date(), time_val)
            base = {
                "src_sheet": ws.title,
                "src_row": row_no,
                "well": well,
                "event_time": event_dt.isoformat(sep=" "),
                "event_type": event_type,
                "purge_phase": purge_phase or "",
                "reagent_raw": reagent_raw,
                "reagent": reagent,
                "reagent_status": reagent_status,
                "qty": qty if qty is not None else "",
                "p_tube": p_tube if p_tube is not None else "",
                "p_line": p_line if p_line is not None else "",
                "description": build_description(note, operator, get("p_ann"), notes_extra),
                "operator": operator,
                "user_id": OPERATOR_MAP.get(operator, 0),
                "chat_id": IMPORT_CHAT_ID,
                "note_raw": note.replace("\n", " "),
                "time_source": time_source,
                "p_source": p_source,
            }

            combo = COMBINED_INJECTIONS.get((ws.title, row_no))
            if combo:
                for shift, (name, amount) in enumerate(combo):
                    part = dict(base)
                    part["event_type"], part["purge_phase"] = "reagent", ""
                    part["reagent"], part["qty"], part["reagent_status"] = name, amount, "ok"
                    part["event_time"] = (event_dt + dt.timedelta(minutes=shift)).isoformat(sep=" ")
                    rows.append(part)
                continue

            # вид работ не «вброс», но проставлены реагент и количество —
            # вброс всё равно должен попасть в учёт отдельным событием
            if reagent and event_type != "reagent":
                injection = dict(base)
                injection["event_type"], injection["purge_phase"] = "reagent", ""
                injection["description"] = build_description(
                    note, operator, get("p_ann"),
                    notes_extra + [f"вброс выделен из записи «{str(work).strip()}»"])
                base["reagent"], base["qty"], base["reagent_status"] = "", "", ""
                rows.append(base)
                rows.append(injection)
                continue

            rows.append(base)

    return rows, rejected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--xlsx", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows, rejected = parse(Path(args.xlsx))
    rows.sort(key=lambda r: (int(r["well"]) if r["well"].isdigit() else 0, r["event_time"]))

    events_csv = out_dir / "works_events.csv"
    with events_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, delimiter=";")
        w.writeheader()
        w.writerows(rows)

    rejected_csv = out_dir / "works_rejected.csv"
    with rejected_csv.open("w", encoding="utf-8-sig", newline="") as f:
        cols = ["src_sheet", "src_row", "well", "reason", "date", "time", "work",
                "note", "reagent_raw", "qty"]
        w = csv.DictWriter(f, fieldnames=cols, delimiter=";")
        w.writeheader()
        w.writerows(rejected)

    print(f"разобрано:  {len(rows)}  → {events_csv}")
    print(f"отклонено:  {len(rejected)}  → {rejected_csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
