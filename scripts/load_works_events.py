#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Загрузка разобранного журнала работ (works_events.csv) в таблицу events.

    python scripts/load_works_events.py --csv backend/generated/import/works_events.csv --dry-run
    python scripts/load_works_events.py --csv backend/generated/import/works_events.csv --load

Всё в одной транзакции. Контрольные проверки выполняются ДО коммита,
при любом расхождении — ROLLBACK.

Откат после загрузки: импортированные строки отличаются от ботовских тем,
что created_at сильно позже event_time (бот пишет их почти одновременно):

    DELETE FROM events WHERE created_at >= '<время загрузки>';
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import create_engine, text

EVENT_TYPES = {"reagent", "purge", "pressure", "equip", "other"}
PURGE_PHASES = {"start", "press", "stop"}

INSERT = text("""
    insert into events
        (chat_id, user_id, well, event_type, reagent, qty,
         p_tube, p_line, event_time, description, purge_phase)
    values
        (:chat_id, :user_id, :well, :event_type, :reagent, :qty,
         :p_tube, :p_line, :event_time, :description, :purge_phase)
""")


def db_url() -> str:
    for line in open(".env", encoding="utf-8"):
        if line.strip().startswith("DATABASE_URL"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError("DATABASE_URL не найден в .env")


def num(value):
    return float(value) if value not in ("", None) else None


def txt(value):
    return value if value not in ("", None) else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--load", action="store_true")
    args = ap.parse_args()

    with Path(args.csv).open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f, delimiter=";"))

    # проверки самого CSV — до того, как трогать БД
    bad = [r for r in rows if r["event_type"] not in EVENT_TYPES]
    if bad:
        print(f"в CSV недопустимый event_type: {ues({r['event_type'] for r in bad})}")
        return 1
    bad = [r for r in rows if r["purge_phase"] and r["purge_phase"] not in PURGE_PHASES]
    if bad:
        print(f"в CSV недопустимый purge_phase: {ues({r['purge_phase'] for r in bad})}")
        return 1

    per_well = Counter(r["well"] for r in rows)
    fail = []
    engine = create_engine(db_url())

    try:
        with engine.begin() as c:
            catalog = {r[0] for r in c.execute(text("select name from reagent_catalog"))}
            unknown = {r["reagent"] for r in rows if r["reagent"]} - catalog
            if unknown:
                raise RuntimeError(f"реагенты вне каталога: {sorted(unknown)}")

            before = c.execute(text("select count(*) from events")).scalar()

            c.execute(INSERT, [{
                "chat_id": int(r["chat_id"]),
                "user_id": int(r["user_id"]),
                "well": r["well"],
                "event_type": r["event_type"],
                "reagent": txt(r["reagent"]),
                "qty": num(r["qty"]),
                "p_tube": num(r["p_tube"]),
                "p_line": num(r["p_line"]),
                "event_time": r["event_time"],
                "description": txt(r["description"]),
                "purge_phase": txt(r["purge_phase"]),
            } for r in rows])

            # ----------------------------------------------------- проверки
            after = c.execute(text("select count(*) from events")).scalar()
            if after != before + len(rows):
                fail.append(f"строк в events {before} → {after}, ожидалось {before + len(rows)}")

            lo = min(r["event_time"] for r in rows)
            hi = max(r["event_time"] for r in rows)
            in_db = dict(c.execute(text("""
                select well, count(*) from events
                where event_time between :a and :b and created_at > now() - interval '5 minutes'
                group by well"""), {"a": lo, "b": hi}).fetchall())
            for well, n in per_well.items():
                if in_db.get(well) != n:
                    fail.append(f"скв. {well}: в БД {in_db.get(well)}, в CSV {n}")

            bad_type = c.execute(text(
                "select count(*) from events where not (event_type = any(:t))"
            ), {"t": sorted(EVENT_TYPES)}).scalar()
            if bad_type:
                fail.append(f"строк с недопустимым event_type: {bad_type}")

            # спот-чек: пять строк CSV должны найтись в БД целиком
            for r in rows[::len(rows) // 5][:5]:
                found = c.execute(text("""
                    select count(*) from events
                    where well=:w and event_time=:t and event_type=:e
                      and reagent is not distinct from :r
                      and p_tube is not distinct from :pt
                """), {"w": r["well"], "t": r["event_time"], "e": r["event_type"],
                       "r": txt(r["reagent"]), "pt": num(r["p_tube"])}).scalar()
                if not found:
                    fail.append(f"спот-чек не нашёл строку {r['src_sheet']}:{r['src_row']}")

            if fail:
                raise RuntimeError("проверки не прошли")

            print(f"строк к загрузке: {len(rows)}")
            print(f"events: {before} → {after}")
            print(f"скважин: {len(per_well)}")
            print("проверки: OK")

            if args.dry_run:
                raise _DryRun()
            print("COMMIT")

    except _DryRun:
        print("DRY-RUN — транзакция откачена, в БД ничего не записано")
        return 0
    except Exception as exc:
        print("ROLLBACK —", exc)
        for f in fail:
            print("  -", f)
        return 1

    return 0


class _DryRun(Exception):
    """Штатный откат в режиме --dry-run."""


def ues(values) -> str:
    return ", ".join(sorted(str(v) for v in values))


if __name__ == "__main__":
    sys.exit(main())
