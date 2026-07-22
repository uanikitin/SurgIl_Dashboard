"""Кэш скомпилированных PDF по главам отчёта об адаптации/оптимизации.

Ускоряет финальную сборку сводного PDF: вместо пересчёта аналитики +
Chromium-скриншотов (plotly_png_service) + xelatex для КАЖДОЙ главы при
каждой сборке итогового документа — переиспользуем уже скомпилированный
PDF главы, если относящиеся к ней блоки (customer_report_block) не
менялись с момента последней сборки этой главы.

Инвалидация — по `customer_report_block.updated_at` (единственный сигнал,
согласовано в ТЗ) + по параметрам запроса, влияющим на главу (даты этапов
и т.п.). Правки исходных данных датчиков/масок давления задним числом
НЕ инвалидируют кэш автоматически — тот же принцип, что и заморозка
`data_snapshot` блоков (снапшот = параметры, пересчёт по явному запросу).
Единственный способ форсировать пересборку — снять галочку «использовать
кэш» в UI (тогда собирается всё заново, как раньше).

При неоднозначности маршрутизации блок → глава — считаем кэш невалидным
(bias к пересборке, а не к использованию протухшего кэша).

Хранение: backend/generated/pdf/chapters/{well_id}/{key}.pdf + {key}.json (meta).
"""
from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

CACHE_ROOT = Path(__file__).resolve().parent.parent / "generated" / "pdf" / "chapters"

# Правила маршрутизации блок → глава, зеркалят routing в
# adaptation_report_service.collect_report_data (ветки fast_block_only и
# основной цикл по kind/params.chapter/params.source). Не исчерпывающие —
# намеренно консервативные (см. докстринг модуля).
_CHAPTER_BLOCK_RULES: dict[str, dict] = {
    "observation": {
        "always_kind": "observation_analysis",
        "explicit_kinds": (
            "segment_analysis", "segment_comparison",
            "sensor_customer_comparison", "pressure_spectrum", "param_correlation",
        ),
        "explicit_source": "observation",
        "default_kinds": (),
    },
    "adaptation": {
        "always_kind": None,
        "explicit_kinds": (
            "segment_analysis", "segment_comparison",
            "sensor_customer_comparison", "pressure_spectrum", "param_correlation",
        ),
        "explicit_source": None,
        "default_kinds": (
            "adaptation_period_analysis", "adaptation_comparison", "optimal_window",
            "reagent_irv_summary", "adaptation_effectiveness",
        ),
    },
    "works": {
        "always_kind": "works_analysis",
        "explicit_kinds": (
            "segment_analysis", "segment_comparison",
            "sensor_customer_comparison", "pressure_spectrum", "param_correlation",
        ),
        "explicit_source": None,
        "default_kinds": (),
    },
}

# Поля запроса (тела CustomDatesRequest), от которых реально зависит
# содержимое главы — служат params-подписью кэша. Главы без блочной
# привязки (well_info/customer_data/charts_compare/comparison) валидны
# пока подпись совпадает (well_info/works — подпись пустая, инвалидация
# только вручную/через блоки).
_PARAMS_KEYS_BY_CHAPTER: dict[str, tuple[str, ...]] = {
    "well_info": (),
    "customer_data": ("customer_periods",),
    "observation": ("obs_from", "obs_to", "obs_description", "dp_threshold"),
    "adaptation": (
        "adapt_from", "adapt_to", "adapt_description",
        "optimal_mode", "optimal_window_days", "optimal_from", "optimal_to",
        "dp_threshold", "with_reagent",
    ),
    "charts_compare": (
        "obs_from", "obs_to", "adapt_from", "adapt_to",
        "optimal_mode", "optimal_window_days", "optimal_from", "optimal_to",
        "dp_threshold",
    ),
    "comparison": (
        "obs_from", "obs_to", "adapt_from", "adapt_to",
        "optimal_mode", "optimal_window_days", "optimal_from", "optimal_to",
        "dp_threshold",
    ),
    "works": (),
}

# 7 канонических «глав группы A» — сквозная нумерация в мастер-документе.
GROUP_A_CHAPTERS: tuple[str, ...] = (
    "well_info", "customer_data", "observation",
    "adaptation", "charts_compare", "comparison", "works",
)


def _safe_rollback(db: Session) -> None:
    """Откат ТОЛЬКО после упавшего SQL: транзакция уже aborted, без rollback
    все последующие запросы сессии падают (InFailedSqlTransaction)."""
    try:
        db.rollback()
    except Exception:
        log.exception("rollback failed")


def _jsonify(v):
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [_jsonify(x) for x in v]
    if isinstance(v, dict):
        return {k: _jsonify(x) for k, x in v.items()}
    return v


def _well_dir(well_id: int) -> Path:
    return CACHE_ROOT / str(well_id)


def chapter_paths(well_id: int, chapter: str) -> tuple[Path, Path]:
    d = _well_dir(well_id)
    return d / f"{chapter}.pdf", d / f"{chapter}.json"


def period_paths(well_id: int, report_id: int) -> tuple[Path, Path]:
    d = _well_dir(well_id)
    key = f"period_{report_id}"
    return d / f"{key}.pdf", d / f"{key}.json"


def params_signature(chapter: str, req: dict) -> dict:
    keys = _PARAMS_KEYS_BY_CHAPTER.get(chapter, ())
    return {k: _jsonify(req.get(k)) for k in keys}


def max_block_updated_at(db: Session, well_id: int, chapter: str) -> str | None:
    """MAX(updated_at) среди блоков этой главы (приближение маршрутизации,
    см. докстринг модуля). None — блоков нет/глава без блочной привязки
    (well_info/customer_data/charts_compare/comparison)."""
    rules = _CHAPTER_BLOCK_RULES.get(chapter)
    if not rules:
        return None
    # Ветвление по правилам — в Python, а не в SQL: NULL-параметры и сравнение
    # с пустым массивом внутри запроса дают psycopg AmbiguousParameter
    # («could not determine data type of parameter»).
    conds: list[str] = []
    params: dict = {"wid": well_id, "chapter": chapter}
    if rules["always_kind"]:
        conds.append("kind = :always_kind")
        params["always_kind"] = rules["always_kind"]
    if rules["explicit_kinds"]:
        conds.append("(kind = ANY(:explicit_kinds) AND params->>'chapter' = :chapter)")
        params["explicit_kinds"] = list(rules["explicit_kinds"])
        if rules["explicit_source"]:
            conds.append("(kind = ANY(:explicit_kinds) AND params->>'source' = :explicit_source)")
            params["explicit_source"] = rules["explicit_source"]
    if rules["default_kinds"]:
        conds.append(
            "(kind = ANY(:default_kinds)"
            " AND COALESCE(NULLIF(params->>'chapter', ''), :chapter) = :chapter)"
        )
        params["default_kinds"] = list(rules["default_kinds"])
    if not conds:
        return None
    row = db.execute(text(
        "SELECT MAX(updated_at) FROM customer_report_block"
        " WHERE well_id = :wid AND (" + " OR ".join(conds) + ")"
    ), params).fetchone()
    val = row[0] if row else None
    return val.isoformat() if val else None


def _read_meta(meta_path: Path) -> dict | None:
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def is_chapter_cache_valid(db: Session, well_id: int, chapter: str, req: dict) -> bool:
    pdf_path, meta_path = chapter_paths(well_id, chapter)
    if not pdf_path.exists() or not meta_path.exists():
        return False
    meta = _read_meta(meta_path)
    if meta is None:
        return False
    if meta.get("params_sig") != params_signature(chapter, req):
        return False
    try:
        cur_max = max_block_updated_at(db, well_id, chapter)
    except Exception:
        log.exception("max_block_updated_at failed for well %s chapter %s — bias к инвалидации", well_id, chapter)
        _safe_rollback(db)
        return False
    stored_max = meta.get("max_block_updated_at")
    if cur_max is not None and (stored_max is None or cur_max > stored_max):
        return False
    return True


def save_chapter_pdf(db: Session, well_id: int, chapter: str, src_pdf_path: Path, req: dict) -> None:
    pdf_path, meta_path = chapter_paths(well_id, chapter)
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = pdf_path.with_suffix(".pdf.tmp")
    shutil.copyfile(src_pdf_path, tmp_pdf)
    tmp_pdf.replace(pdf_path)  # атомарная замена (защита от гонки параллельных сборок)
    try:
        cur_max = max_block_updated_at(db, well_id, chapter)
    except Exception:
        log.exception("max_block_updated_at failed on save для well %s chapter %s", well_id, chapter)
        _safe_rollback(db)
        cur_max = None
    meta = {
        "built_at": datetime.utcnow().isoformat(),
        "params_sig": params_signature(chapter, req),
        "max_block_updated_at": cur_max,
    }
    tmp_meta = meta_path.with_suffix(".json.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp_meta.replace(meta_path)


def get_chapter_pdf_path(well_id: int, chapter: str) -> Path | None:
    pdf_path, _ = chapter_paths(well_id, chapter)
    return pdf_path if pdf_path.exists() else None


def is_period_cache_valid(db: Session, well_id: int, report_id: int,
                          expected_no: int | None = None) -> bool:
    pdf_path, meta_path = period_paths(well_id, report_id)
    if not pdf_path.exists() or not meta_path.exists():
        return False
    meta = _read_meta(meta_path)
    if meta is None:
        return False
    # «Отчёт №N» зашит в титул PDF при сборке; N зависит от НАБОРА выбранных
    # периодов (хронологический порядок). Удалили/добавили период — номера
    # сдвинулись → кэш с другим номером невалиден.
    if expected_no is not None and meta.get("report_no") != expected_no:
        return False
    from backend.models.period_report import PeriodReport
    pr = db.get(PeriodReport, report_id)
    if not pr:
        return False
    if meta.get("period_report_updated_at") != pr.updated_at.isoformat():
        return False
    try:
        row = db.execute(text("""
            SELECT MAX(updated_at) FROM customer_report_block
            WHERE well_id = :wid AND params->>'period_report_id' = :pid
        """), {"wid": well_id, "pid": str(report_id)}).fetchone()
        cur_max = row[0].isoformat() if row and row[0] else None
    except Exception:
        log.exception("period block max_updated_at failed for well %s report %s", well_id, report_id)
        _safe_rollback(db)
        return False
    stored_max = meta.get("max_block_updated_at")
    if cur_max is not None and (stored_max is None or cur_max > stored_max):
        return False
    return True


def save_period_pdf(db: Session, well_id: int, report_id: int, src_pdf_path: Path,
                    report_no: int | None = None) -> None:
    pdf_path, meta_path = period_paths(well_id, report_id)
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = pdf_path.with_suffix(".pdf.tmp")
    shutil.copyfile(src_pdf_path, tmp_pdf)
    tmp_pdf.replace(pdf_path)
    from backend.models.period_report import PeriodReport
    pr = db.get(PeriodReport, report_id)
    try:
        row = db.execute(text("""
            SELECT MAX(updated_at) FROM customer_report_block
            WHERE well_id = :wid AND params->>'period_report_id' = :pid
        """), {"wid": well_id, "pid": str(report_id)}).fetchone()
        cur_max = row[0].isoformat() if row and row[0] else None
    except Exception:
        log.exception("period block max_updated_at failed on save для well %s report %s", well_id, report_id)
        _safe_rollback(db)
        cur_max = None
    meta = {
        "built_at": datetime.utcnow().isoformat(),
        "period_report_updated_at": pr.updated_at.isoformat() if pr else None,
        "max_block_updated_at": cur_max,
        "report_no": report_no,
    }
    tmp_meta = meta_path.with_suffix(".json.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp_meta.replace(meta_path)


def get_period_pdf_path(well_id: int, report_id: int) -> Path | None:
    pdf_path, _ = period_paths(well_id, report_id)
    return pdf_path if pdf_path.exists() else None
