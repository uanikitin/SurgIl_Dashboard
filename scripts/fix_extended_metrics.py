#!/usr/bin/env python3
"""Обновляет существующие segment_analysis блоки, добавляя/пересчитывая extended_metrics.

Для каждого блока с kind='segment_analysis':
1. Вызываем API /api/segment-demo/analyze для пересчёта
2. Берём extended_metrics из ответа
3. Обновляем data_snapshot в БД

Требует запущенный сервер на localhost:8000.

Запуск:
  python scripts/fix_extended_metrics.py [--dry-run] [--base-url URL]
  python scripts/fix_extended_metrics.py --force  # пересчитать ВСЕ блоки
"""
import argparse
import json
import logging
import sys
import urllib.request

# Добавляем путь к backend
sys.path.insert(0, ".")

from sqlalchemy import text
from backend.db import SessionLocal

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
log = logging.getLogger(__name__)


def call_analyze_api(base_url: str, well_id: int, date_from: str, date_to: str) -> dict | None:
    """Вызывает API для получения extended_metrics."""
    url = f"{base_url}/api/segment-demo/analyze"
    payload = json.dumps({
        "well_id": well_id,
        "date_from": date_from[:10],
        "date_to": date_to[:10],
        "primary_series": "flow_rate",
        "sensitivity": 5,
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        log.warning("  API error %d: %s", e.code, body[:200])
        return None
    except Exception as e:
        log.warning("  Request error: %s", e)
        return None


def fix_block(db, base_url: str, block_id: int, well_id: int,
              date_from: str, date_to: str, snapshot: dict, dry_run: bool) -> bool:
    """Получает extended_metrics через API и обновляет блок."""

    # Вызываем API
    api_data = call_analyze_api(base_url, well_id, date_from, date_to)
    if not api_data:
        return False

    if not api_data.get("ok"):
        log.warning("  API вернул ok=False")
        return False

    extended_metrics = api_data.get("extended_metrics")
    if not extended_metrics or not extended_metrics.get("period_summary"):
        log.warning("  API не вернул extended_metrics")
        return False

    ps = extended_metrics["period_summary"]
    log.info("  → stability_score=%s, recovery_index=%.2f",
            ps.get("stability_score"), ps.get("recovery_index") or 0)

    if dry_run:
        log.info("  [DRY-RUN] Пропускаем запись в БД")
        return True

    # Обновляем snapshot
    snapshot["extended_metrics"] = extended_metrics

    # Записываем в БД
    db.execute(text("""
        UPDATE customer_report_block
        SET data_snapshot = CAST(:snap AS JSONB),
            updated_at = CURRENT_TIMESTAMP
        WHERE id = :bid
    """), {"bid": block_id, "snap": json.dumps(snapshot, default=str)})
    db.commit()
    log.info("  ✓ Блок %d обновлён", block_id)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                       help="Не записывать изменения в БД")
    parser.add_argument("--force", action="store_true",
                       help="Пересчитать ВСЕ блоки, даже с extended_metrics")
    parser.add_argument("--block-id", type=int,
                       help="Обновить только указанный блок")
    parser.add_argument("--base-url", default="http://localhost:8000",
                       help="URL сервера (default: http://localhost:8000)")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        # Находим segment_analysis блоки
        if args.force:
            sql = """
                SELECT id, well_id, data_snapshot
                FROM customer_report_block
                WHERE kind = 'segment_analysis'
                  AND data_snapshot IS NOT NULL
            """
        else:
            sql = """
                SELECT id, well_id, data_snapshot
                FROM customer_report_block
                WHERE kind = 'segment_analysis'
                  AND data_snapshot IS NOT NULL
                  AND (data_snapshot->'extended_metrics' IS NULL
                       OR data_snapshot->'extended_metrics' = 'null'::jsonb)
            """
        if args.block_id:
            sql += f" AND id = {args.block_id}"
        sql += " ORDER BY id"

        rows = db.execute(text(sql)).fetchall()
        mode = "ВСЕ блоки (--force)" if args.force else "блоки без extended_metrics"
        log.info("Найдено блоков (%s): %d", mode, len(rows))
        log.info("Base URL: %s", args.base_url)
        log.info("")

        fixed = 0
        for row in rows:
            block_id, well_id, snapshot = row
            if not isinstance(snapshot, dict):
                snapshot = json.loads(snapshot) if snapshot else {}

            date_from = snapshot.get("date_from") or ""
            date_to = snapshot.get("date_to") or ""

            if not date_from or not date_to:
                # Пробуем из period
                period = snapshot.get("period") or {}
                date_from = period.get("from") or date_from
                date_to = period.get("to") or date_to

            if not date_from or not date_to:
                log.warning("Блок %d: нет дат периода, пропускаем", block_id)
                continue

            log.info("Блок %d (well_id=%d, %s..%s):",
                    block_id, well_id, date_from[:10], date_to[:10])

            if fix_block(db, args.base_url, block_id, well_id,
                        date_from, date_to, snapshot, args.dry_run):
                fixed += 1

        log.info("")
        log.info("=" * 40)
        log.info("Обновлено блоков: %d / %d", fixed, len(rows))

    finally:
        db.close()


if __name__ == "__main__":
    main()
