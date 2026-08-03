#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Отчёт по скважинам: первое/последнее событие, длительность периода, этапы.

Запуск (из корня проекта, при активном venv):
    python scripts/report_well_events.py

Берёт DATABASE_URL из .env (или из переменной окружения).
Формирует:
  - reports/well_events_report.xlsx  (2 листа: «Скважины», «Этапы»)
  - печатает сводку в консоль.

Этап (этапы) = записи well_status: Наблюдение / Адаптация / Оптимизация /
Освоение / Не обслуживается / Простой / Другое.
«Есть этапы» = да, если есть хотя бы один рабочий этап
(Наблюдение / Адаптация / Оптимизация / Освоение).
"""

import os
import sys
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]

# ── DATABASE_URL из .env ────────────────────────────────────────────────────
def load_db_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    print("❌ DATABASE_URL не найден (ни в окружении, ни в .env)")
    sys.exit(1)


def normalize_url(url: str) -> str:
    # psycopg.connect не понимает префикс +psycopg
    return url.replace("postgresql+psycopg://", "postgresql://").replace(
        "postgresql+psycopg2://", "postgresql://"
    )


WORK_STAGES = {"Наблюдение", "Адаптация", "Оптимизация", "Освоение"}


def human_duration(delta) -> str:
    if delta is None:
        return ""
    secs = delta.total_seconds()
    days = int(secs // 86400)
    hours = int((secs % 86400) // 3600)
    return f"{days} дн {hours} ч"


def main():
    try:
        import psycopg
    except ImportError:
        print("❌ Нужен пакет psycopg. Установите: pip install 'psycopg[binary]'")
        sys.exit(1)

    url = normalize_url(load_db_url())
    print(f"→ Подключение к БД…")
    conn = psycopg.connect(url)
    cur = conn.cursor()

    # 1) агрегаты по событиям (первое/последнее время + кол-во)
    cur.execute(
        """
        SELECT well, MIN(event_time), MAX(event_time), COUNT(*)
        FROM events
        WHERE well IS NOT NULL AND well <> ''
        GROUP BY well
        """
    )
    agg = {r[0]: {"first_t": r[1], "last_t": r[2], "cnt": r[3]} for r in cur.fetchall()}

    # 2) тип первого события
    cur.execute(
        """
        SELECT DISTINCT ON (well) well, event_type, event_time
        FROM events
        WHERE well IS NOT NULL AND well <> ''
        ORDER BY well, event_time ASC
        """
    )
    for well, et, _ in cur.fetchall():
        agg.setdefault(well, {})["first_type"] = et

    # 3) тип последнего события
    cur.execute(
        """
        SELECT DISTINCT ON (well) well, event_type, event_time
        FROM events
        WHERE well IS NOT NULL AND well <> ''
        ORDER BY well, event_time DESC
        """
    )
    for well, et, _ in cur.fetchall():
        agg.setdefault(well, {})["last_type"] = et

    # 4) скважины (number/name) — для связки с этапами
    cur.execute("SELECT id, number, name, current_status FROM wells")
    wells = cur.fetchall()
    num_to_well = {}     # str(number) -> (id, name, current_status)
    id_to_num = {}
    for wid, number, name, cur_status in wells:
        key = str(number) if number is not None else (name or f"id{wid}")
        num_to_well[key] = (wid, name, cur_status)
        id_to_num[wid] = key

    # 5) этапы (well_status)
    cur.execute(
        """
        SELECT ws.well_id, ws.status, ws.dt_start, ws.dt_end, ws.note
        FROM well_status ws
        ORDER BY ws.well_id, ws.dt_start
        """
    )
    stages_by_well = {}  # well key -> list of dict
    for wid, status, dt_start, dt_end, note in cur.fetchall():
        key = id_to_num.get(wid, f"id{wid}")
        stages_by_well.setdefault(key, []).append(
            {
                "status": status,
                "dt_start": dt_start,
                "dt_end": dt_end,
                "note": note,
            }
        )

    cur.close()
    conn.close()

    # ── собираем строки отчёта ──────────────────────────────────────────────
    now = datetime.now(timezone.utc)
    all_keys = sorted(
        set(agg.keys()) | set(stages_by_well.keys()),
        key=lambda k: (0, int(k)) if k.isdigit() else (1, k),
    )

    summary_rows = []
    stage_rows = []

    for key in all_keys:
        a = agg.get(key, {})
        first_t = a.get("first_t")
        last_t = a.get("last_t")
        dur = (last_t - first_t) if (first_t and last_t) else None

        stages = stages_by_well.get(key, [])
        work_stages = [s for s in stages if s["status"] in WORK_STAGES]
        has_stages = "да" if work_stages else "нет"
        stage_list = "; ".join(s["status"] for s in stages)

        winfo = num_to_well.get(key, (None, None, None))

        summary_rows.append(
            {
                "Скважина": key,
                "Кол-во событий": a.get("cnt", 0),
                "Первое событие": first_t.strftime("%Y-%m-%d %H:%M") if first_t else "",
                "Тип первого": a.get("first_type", ""),
                "Последнее событие": last_t.strftime("%Y-%m-%d %H:%M") if last_t else "",
                "Тип последнего": a.get("last_type", ""),
                "Длительность периода": human_duration(dur),
                "Этапов (всего)": len(stages),
                "Есть этапы": has_stages,
                "Список этапов": stage_list,
                "Текущий статус": winfo[2] or "",
            }
        )

        for s in stages:
            ds, de = s["dt_start"], s["dt_end"]
            sdur = ((de or now) - ds) if ds else None
            stage_rows.append(
                {
                    "Скважина": key,
                    "Этап": s["status"],
                    "Начало": ds.strftime("%Y-%m-%d %H:%M") if ds else "",
                    "Окончание": de.strftime("%Y-%m-%d %H:%M") if de else "(активен)",
                    "Длительность": human_duration(sdur),
                    "Примечание": s["note"] or "",
                }
            )

    # ── консольный вывод ────────────────────────────────────────────────────
    print(f"\n=== СВОДКА ПО СКВАЖИНАМ (на {now.strftime('%Y-%m-%d %H:%M UTC')}) ===\n")
    for r in summary_rows:
        print(
            f"Скв {r['Скважина']:>5} | событий {r['Кол-во событий']:>4} | "
            f"перв. {r['Первое событие']} ({r['Тип первого']}) → "
            f"посл. {r['Последнее событие']} ({r['Тип последнего']}) | "
            f"период {r['Длительность периода']} | "
            f"этапы: {r['Есть этапы']} [{r['Список этапов']}]"
        )

    # ── xlsx ────────────────────────────────────────────────────────────────
    out_dir = ROOT / "reports"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"well_events_report_{now.strftime('%Y%m%d')}.xlsx"
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment

        wb = Workbook()
        ws1 = wb.active
        ws1.title = "Скважины"
        cols1 = list(summary_rows[0].keys()) if summary_rows else []
        ws1.append(cols1)
        for r in summary_rows:
            ws1.append([r[c] for c in cols1])

        ws2 = wb.create_sheet("Этапы")
        cols2 = ["Скважина", "Этап", "Начало", "Окончание", "Длительность", "Примечание"]
        ws2.append(cols2)
        for r in stage_rows:
            ws2.append([r[c] for c in cols2])

        # оформление
        hdr_fill = PatternFill("solid", fgColor="1F4E78")
        hdr_font = Font(bold=True, color="FFFFFF")
        for ws in (ws1, ws2):
            for cell in ws[1]:
                cell.fill = hdr_fill
                cell.font = hdr_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.freeze_panes = "A2"
            for col in ws.columns:
                width = max((len(str(c.value)) for c in col if c.value), default=10)
                ws.column_dimensions[col[0].column_letter].width = min(width + 2, 50)

        wb.save(out_path)
        print(f"\n✅ Excel сохранён: {out_path}")
    except ImportError:
        import csv

        csv_path = out_dir / f"well_events_report_{now.strftime('%Y%m%d')}.csv"
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
            w.writeheader()
            w.writerows(summary_rows)
        print(f"\n⚠️ openpyxl не установлен — сохранил CSV: {csv_path}")
        print("   Для xlsx: pip install openpyxl")


if __name__ == "__main__":
    main()
