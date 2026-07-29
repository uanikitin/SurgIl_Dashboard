"""Сокращённый отчёт — отдельная сборка из снапшотов.

ЗАЧЕМ ОТДЕЛЬНО. Сокращённый вариант раньше собирался гейтами внутри
`adaptation_report.tex` — то есть правки короткого отчёта шли прямо в боевой
шаблон полного. Это дважды приводило к регрессиям и наследовало чужую
сквозную нумерацию (в документе появлялись дыры «1, 3, 4»).

Здесь короткий отчёт — САМОСТОЯТЕЛЬНЫЙ документ:
  • свой шаблон `brief_report.tex`, свой титул, свои колонтитулы;
  • своя сплошная нумерация глав и блоков;
  • полный отчёт не затрагивается ВООБЩЕ (другой файл, другой путь кода).

ЧТО ПЕРЕИСПОЛЬЗУЕТСЯ (не дублируем логику):
  • форматтеры блоков `_format_period_block_with_meta` / `_format_adaptation_block`
    из `adaptation_report_service` — они уже умеют `report_profile="brief"`;
  • партиал `_attached_blocks.tex` — единый рендер блоков (инвариант PARITY);
  • PNG-графики из снапшотов (`plotly_png_service`).

ИСТОЧНИК ДАННЫХ — только снапшоты (`customer_report_block.data_snapshot`).
Ничего не пересчитывается: цифры короткого отчёта тождественны полному.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

# Главы короткого отчёта в порядке следования. chapter — значение
# customer_report_block.params->>'chapter'; kinds — какие блоки главы берём.
# Порядок и состав меняются ТОЛЬКО здесь.
BRIEF_CHAPTERS: list[dict[str, Any]] = [
    {
        "key": "customer",
        "title_ru": "Анализ исходных данных",
        "title_en": "Source data analysis",
        "kinds": ("chapter_intro", "period_analysis", "baseline",
                  "comparison", "criteria_rose", "stability_rose", "segment_analysis"),
    },
    {
        "key": "observation",
        "title_ru": "Этап наблюдения",
        "title_en": "Observation stage",
        "kinds": ("observation_analysis", "observation_baseline", "observation_period",
                  "observation_segment", "segment_analysis", "pressure_spectrum",
                  "segment_comparison"),
    },
    {
        "key": "adaptation",
        "title_ru": "Этап адаптации",
        "title_en": "Adaptation stage",
        "kinds": ("adaptation_period_analysis", "optimal_window", "reagent_irv_summary",
                  "segment_analysis", "pressure_spectrum", "adaptation_effectiveness",
                  "adaptation_comparison"),
    },
]

# Блоки, которые в сокращённом отчёте не выводим ни в одной главе.
# Решение заказчика: «Сопоставление данных можно убрать».
BRIEF_SKIP_KINDS = frozenset({"sensor_customer_comparison"})


def load_chapter_blocks(db: Session, well_id: int, chapter: str,
                        kinds: tuple[str, ...]) -> list[dict]:
    """Блоки одной главы: только помеченные «в отчёт», в порядке пользователя."""
    rows = db.execute(text("""
        SELECT id, kind, title, params, data_snapshot, comment, sort_order
        FROM customer_report_block
        WHERE well_id = :wid
          AND COALESCE(params->>'chapter', '') = :ch
          AND in_report IS TRUE
          AND kind = ANY(:kinds)
        ORDER BY sort_order, id
    """), {"wid": well_id, "ch": chapter, "kinds": list(kinds)}).fetchall()
    out: list[dict] = []
    for r in rows:
        if r.kind in BRIEF_SKIP_KINDS:
            continue
        p_ = r.params or {}
        snap = r.data_snapshot or {}
        out.append({
            "block_id": r.id, "well_id": well_id, "kind": r.kind,
            "title": r.title or "", "params": p_, "data_snapshot": snap,
            "comment": r.comment or "",
            # parts (тумблеры вывода) — как в основном пути сборки
            "parts": p_.get("parts") or snap.get("parts") or {},
        })
    return out


def load_period_reports(db: Session, well_id: int) -> list[dict]:
    """Сохранённые отчёты за период (глава «Периоды») — хронологически."""
    rows = db.execute(text("""
        SELECT id, title, period_start, period_end
        FROM period_report
        WHERE well_id = :wid AND status = 'approved'
        ORDER BY period_start
    """), {"wid": well_id}).fetchall()
    return [{"id": r.id, "title": r.title or "",
             "period_start": r.period_start, "period_end": r.period_end} for r in rows]


def load_period_blocks(db: Session, well_id: int, report_id: int) -> list[dict]:
    """Блоки одного периодного отчёта (привязка через params.period_report_id)."""
    rows = db.execute(text("""
        SELECT id, kind, title, params, data_snapshot, comment, sort_order
        FROM customer_report_block
        WHERE well_id = :wid
          AND params->>'period_report_id' = :rid
          AND in_report IS TRUE
        ORDER BY sort_order, id
    """), {"wid": well_id, "rid": str(report_id)}).fetchall()
    return [{"block_id": r.id, "well_id": well_id, "kind": r.kind,
             "title": r.title or "", "params": r.params or {},
             "data_snapshot": r.data_snapshot or {}, "comment": r.comment or "",
             "parts": (r.params or {}).get("parts")
                      or (r.data_snapshot or {}).get("parts") or {}}
            for r in rows if r.kind not in BRIEF_SKIP_KINDS]


def collect_brief_data(db: Session, well_id: int, *, report_lang: str = "ru",
                       brief_segments: bool = True,
                       period_report_ids: list[int] | None = None) -> dict[str, Any]:
    """Собрать данные короткого отчёта: главы + периоды, всё из снапшотов."""
    from backend.services.adaptation_report_service import (
        _format_period_block_with_meta, _format_adaptation_block,
    )

    def _fmt(blocks: list[dict]) -> list[dict]:
        out = []
        for b in blocks:
            if not brief_segments and b["kind"] == "segment_analysis":
                continue
            try:
                if b["kind"] in ("period_full_analysis", "reagent_irv_summary",
                                 "adaptation_effectiveness", "pressure_spectrum",
                                 "segment_analysis", "period_comparison"):
                    fb = _format_period_block_with_meta(
                        b, render_charts=True, report_profile="brief",
                        report_lang=report_lang, brief_segments=brief_segments)
                else:
                    # ВНИМАНИЕ: у _format_adaptation_block нет report_profile —
                    # сокращение его блоков делают гейты в _attached_blocks.tex.
                    fb = _format_adaptation_block(
                        b, render_charts=True, report_lang=report_lang)
                if fb:
                    out.append(fb)
            except Exception:
                log.exception("brief: не удалось отформатировать блок %s (%s)",
                              b.get("block_id"), b.get("kind"))
        return out

    chapters = []
    for ch in BRIEF_CHAPTERS:
        blocks = load_chapter_blocks(db, well_id, ch["key"], ch["kinds"])
        if not blocks:
            continue
        chapters.append({
            "key": ch["key"],
            "title": ch["title_en"] if report_lang == "en" else ch["title_ru"],
            "blocks": _fmt(blocks),
        })

    periods = []
    for pr in load_period_reports(db, well_id):
        if period_report_ids and pr["id"] not in period_report_ids:
            continue
        blocks = load_period_blocks(db, well_id, pr["id"])
        if not blocks:
            continue
        _pe = str(pr["period_end"] or "")
        periods.append({"id": pr["id"], "title": pr["title"],
                        "period_start": pr["period_start"], "period_end": pr["period_end"],
                        # год для строки «______ г» на титуле периода
                        "year": _pe[:4] if len(_pe) >= 4 else "",
                        "blocks": _fmt(blocks)})

    return {"chapters": chapters, "periods": periods}


def build_brief_pdf(db: Session, well_id: int, *, report_lang: str = "ru",
                    brief_segments: bool = True,
                    period_report_ids: list[int] | None = None) -> Path:
    """Собрать PDF сокращённого отчёта. Возвращает путь к готовому файлу.

    Отдельный путь: свой шаблон, своя компиляция. Полный отчёт не затрагивается.
    """
    from datetime import datetime
    from backend.models.wells import Well
    from backend.services.daily_report_service import (
        _get_latex_env, _compile_latex, _tex_escape, _ensure_dirs,
    )
    from backend.services.adaptation_report_service import KUNGRAD_OFFSET
    import backend.services.plotly_png_service as _pps
    from backend.settings import settings as _settings

    _ensure_dirs()
    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        raise ValueError(f"Скважина id={well_id} не найдена")

    data = collect_brief_data(db, well_id, report_lang=report_lang,
                              brief_segments=brief_segments,
                              period_report_ids=period_report_ids)

    # PNG-графики Plotly — тем же путём, что и полный отчёт: сырой payload
    # блоков из БД + временный каталог. chapter=None → без фильтра по главе,
    # снимаем графики всех нужных видов (block_id уникальны, коллизий нет).
    import tempfile
    from backend.routers.customer_daily import _list_blocks_payload

    plotly_charts: dict = {}
    _tmp = tempfile.TemporaryDirectory(prefix="brief_charts_")
    try:
        payload = _list_blocks_payload(db, well_id)
        _kinds = list(dict.fromkeys(
            _pps.ADAPTATION_KINDS + _pps.OBSERVATION_KINDS + _pps.PERIOD_KINDS))
        plotly_charts = _pps.render_chart_pngs(
            payload, _tmp.name, chapter=None, kinds=_kinds, scale=3,
            profile="brief", lang=report_lang) or {}
    except Exception:
        log.exception("brief: рендер PNG не удался — собираем без Plotly-графиков")

    now_kungrad = datetime.utcnow() + KUNGRAD_OFFSET

    # Титул — как в полном отчёте: УТВЕРЖДАЮ, подпись и печать, то же название.
    _img = Path(__file__).resolve().parent.parent / "static" / "img"
    _field = getattr(_settings, "REPORT_FIELD_NAME", "") or ""
    _periods = data["periods"]
    _p_start = str(_periods[0]["period_start"]) if _periods else ""
    _p_end = str(_periods[-1]["period_end"]) if _periods else ""
    cover = {
        "field": _tex_escape(_field),
        "field_upper": _tex_escape(_field.upper()),
        "signatory_name": _tex_escape(getattr(_settings, "REPORT_SIGNATORY_NAME", "") or ""),
        "signatory_title": _tex_escape(getattr(_settings, "REPORT_SIGNATORY_TITLE", "") or ""),
        "period_start": _p_start,
        "period_end": _p_end,
        "year": _p_end[:4] if len(_p_end) >= 4 else now_kungrad.strftime("%Y"),
        "seal_path": str(_img / "unitool_seal.png"),
        "sign_path": str(_img / "verba_signature.png"),
    }

    ctx = {
        "well": {"id": well.id, "number": str(well.number),
                 "name": _tex_escape(well.name or "")},
        "cover": cover,
        "field_name": _tex_escape(_field),
        "generated_at": now_kungrad.strftime("%d.%m.%Y %H:%M"),
        "report_lang": report_lang,
        "report_profile": "brief",
        "brief_segments": brief_segments,
        "chapters": data["chapters"],
        "periods": data["periods"],
        "plotly_charts": plotly_charts,
    }

    env = _get_latex_env()
    latex_source = env.get_template("brief_report.tex").render(**ctx)
    try:
        # PNG живут во временном каталоге — компилируем ДО его удаления.
        return Path(_compile_latex(latex_source, f"brief_report_{well_id}_{report_lang}"))
    finally:
        _tmp.cleanup()
