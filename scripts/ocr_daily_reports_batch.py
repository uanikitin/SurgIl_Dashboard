"""
Батч-оцифровка скан-PDF суточных сводок (только скважины) → месячные Excel
в формате, совместимом с parsing_day_report_UZKOR.py.

Вход: корневая папка с подпапками-месяцами (например '2025 (1)/08.25').
Каждая папка месяца содержит подпапки-дни (DD.MM.YY) с PDF
«Daily information for operation regime of gasproducing wells ...».

Выход (рядом, в --out-dir): «Суточная сводка <Месяц> 2025г (OCR).xlsx»
(лист на день) + «<Месяц>_flags.csv» — спорные ячейки на ручную проверку.

Vision (номер скважины/штуцер/дебит) требует ANTHROPIC_API_KEY.
Запуск:
    python scripts/ocr_daily_reports_batch.py "/.../2025 (1)" -m 08.25 09.25 10.25 11.25 12.25 -o /.../ocr_out
"""
import argparse
import csv
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _load_env_key():
    """Подтянуть ANTHROPIC_API_KEY из .env проекта, если не задан в окружении."""
    if os.getenv("ANTHROPIC_API_KEY"):
        return
    env = Path(__file__).resolve().parents[1] / ".env"
    if not env.exists():
        return
    for line in env.read_text("utf-8").splitlines():
        line = line.strip()
        if line.startswith("ANTHROPIC_API_KEY") and "=" in line:
            os.environ["ANTHROPIC_API_KEY"] = line.split("=", 1)[1].strip().strip('"').strip("'")
            break
from backend.utils.ocr_day_report_pdf import (  # noqa: E402
    extract_blocks, write_day_sheet, _date_from_name,
)

log = logging.getLogger("ocr_batch")

RU_MONTH = {1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель", 5: "Май", 6: "Июнь",
            7: "Июль", 8: "Август", 9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь"}

WELLS_GLOB = "*operation regime of gasproducing*"


def find_day_pdfs(month_dir: Path):
    """[(date, pdf_path)] отсортировано по дате."""
    out = []
    for pdf in month_dir.rglob(WELLS_GLOB + ".pdf"):
        d = _date_from_name(pdf.name)
        if d:
            out.append((d, pdf))
    return sorted(out, key=lambda x: x[0])


def process_day(d, pdf, use_vision):
    try:
        blocks = extract_blocks(str(pdf), use_vision=use_vision)
        return d, blocks, None
    except Exception as e:  # noqa: BLE001
        return d, None, str(e)


def process_month(month_dir: Path, out_dir: Path, use_vision: bool, workers: int):
    days = find_day_pdfs(month_dir)
    if not days:
        log.warning("в %s не найдено скважинных PDF", month_dir)
        return
    mon = days[0][0].month
    year = days[0][0].year
    log.info("Месяц %s: %d дней", month_dir.name, len(days))

    results = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(process_day, d, pdf, use_vision): d for d, pdf in days}
        done = 0
        for fut in as_completed(futs):
            d, blocks, err = fut.result()
            done += 1
            if err:
                log.error("  %s: ОШИБКА %s", d, err)
            else:
                results[d] = blocks
                log.info("  [%d/%d] %s ✓", done, len(days), d)

    # сборка месячного workbook в порядке дат
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    all_flags = []
    for d, _ in days:
        if d not in results:
            continue
        ws = wb.create_sheet(title=d.strftime("%d.%m.%y"))
        flags = write_day_sheet(ws, results[d], d)
        all_flags.extend(flags)

    out_dir.mkdir(parents=True, exist_ok=True)
    xlsx = out_dir / f"Суточная сводка {RU_MONTH[mon]} {year}г (OCR).xlsx"
    wb.save(xlsx)
    log.info("→ %s (%d листов)", xlsx.name, len(wb.sheetnames))

    flags_csv = out_dir / f"{RU_MONTH[mon]}_flags.csv"
    with open(flags_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["date", "well", "field", "raw_value"])
        w.writerows(all_flags)
    log.info("→ %s (%d спорных ячеек)", flags_csv.name, len(all_flags))


def main(argv=None):
    p = argparse.ArgumentParser(description="Батч-OCR суточных сводок (скважины) → месячные Excel")
    p.add_argument("root", help="корневая папка с подпапками-месяцами")
    p.add_argument("-m", "--months", nargs="+", required=True, help="имена папок месяцев, напр. 08.25 12.25")
    p.add_argument("-o", "--out-dir", required=True)
    p.add_argument("--no-vision", action="store_true")
    p.add_argument("-w", "--workers", type=int, default=6)
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(levelname)s: %(message)s")
    if not a.no_vision:
        _load_env_key()
        if not os.getenv("ANTHROPIC_API_KEY"):
            log.error("ANTHROPIC_API_KEY не найден (ни в окружении, ни в .env). "
                      "Добавь ключ или запусти с --no-vision.")
            return 2
    root = Path(a.root)
    for m in a.months:
        process_month(root / m, Path(a.out_dir), not a.no_vision, a.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
