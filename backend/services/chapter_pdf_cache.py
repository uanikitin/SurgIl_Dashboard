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

import hashlib
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

CACHE_ROOT = Path(__file__).resolve().parent.parent / "generated" / "pdf" / "chapters"

# ── Сигнатура рендер-слоя (инвалидация кэша при правках шаблона/кода) ──
# Инвалидация по updated_at блоков НЕ ловит правки шаблона/кода рендера: у
# шаблонных глав (well_info и т.п.) блоков нет → их кэш валиден вечно, и
# \includepdf вклеивает старый PDF без новых разделов. Поэтому в мету пишем
# сигнатуру рендер-слоя; при её изменении глава пересобирается.
#
# В хэш входят: (1) LaTeX-шаблоны отчёта; (2) содержимое Python-модулей
# рендер-слоя (данные/снапшот → LaTeX/PNG главы) — правишь любой из них →
# кэш инвалидируется АВТОМАТИЧЕСКИ (не надо помнить про бамп версии).
# Все services/*_renderer.py подхватываются глобом — новые рендереры
# добавлять в список не нужно.
#
# RENDER_VERSION — ручной бэкстоп: бампить, если правишь рендер-логику в файле,
# которого НЕТ в списке ниже (редко). Обычные правки рендера — покрыты авто-хэшем.
RENDER_VERSION = "1"
_BACKEND_DIR = Path(__file__).resolve().parent.parent           # .../backend
_TEMPLATES_DIR = _BACKEND_DIR / "templates" / "latex"
# Корневой шаблон отчёта + включаемый им (Jinja \BLOCK{ include }) _attached_blocks.
_RENDER_TEMPLATES = ("adaptation_report.tex", "_attached_blocks.tex")
# Python-модули рендер-слоя (пути относительно backend/). *_renderer.py — глобом.
_RENDER_CODE_FILES = (
    "routers/adaptation_report.py",
    "services/adaptation_report_service.py",
    "services/customer_daily_service.py",
    "services/plotly_png_service.py",
    "services/comparison_service.py",
    "services/reagent_effectiveness_service.py",
    "services/segment_analysis_service.py",
    "services/segment_descriptions.py",
    "services/observation_snapshot_service.py",
)


def _render_source_entries() -> list[tuple[str, Path]]:
    """(rel-ключ, путь) всех исходников рендер-слоя. rel-ключ стабилен между
    машинами (в хэш идёт он, не абсолютный путь). Сортировка → детерминизм."""
    entries: dict[str, Path] = {}
    for name in _RENDER_TEMPLATES:
        entries[f"templates/latex/{name}"] = _TEMPLATES_DIR / name
    for rel in _RENDER_CODE_FILES:
        entries[rel] = _BACKEND_DIR / rel
    for p in _BACKEND_DIR.glob("services/*_renderer.py"):
        entries[f"services/{p.name}"] = p
    return sorted(entries.items())


def render_signature() -> str:
    """Хэш рендер-слоя: RENDER_VERSION + содержимое LaTeX-шаблонов + Python-модулей
    рендера. Меняется при правке любого из них → кэш глав/периодов инвалидируется."""
    h = hashlib.md5()
    h.update(RENDER_VERSION.encode())
    for rel, path in _render_source_entries():
        h.update(rel.encode())
        try:
            h.update(path.read_bytes())
        except Exception:
            h.update(b"<missing>")
    return h.hexdigest()[:16]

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
    "well_info": ("report_profile", "brief_segments", "report_lang"),
    "customer_data": ("customer_periods", "report_profile", "brief_segments", "report_lang"),
    "observation": ("obs_from", "obs_to", "obs_description", "dp_threshold",
                    "obs_conclusion_enabled", "obs_conclusion_text",
                    "report_profile", "brief_segments", "report_lang"),
    "adaptation": (
        "adapt_from", "adapt_to", "adapt_description",
        "optimal_mode", "optimal_window_days", "optimal_from", "optimal_to",
        "dp_threshold", "with_reagent", "report_profile", "brief_segments", "report_lang",
    ),
    "charts_compare": (
        "obs_from", "obs_to", "adapt_from", "adapt_to",
        "optimal_mode", "optimal_window_days", "optimal_from", "optimal_to",
        "dp_threshold", "report_profile", "brief_segments", "report_lang",
    ),
    "comparison": (
        "obs_from", "obs_to", "adapt_from", "adapt_to",
        "optimal_mode", "optimal_window_days", "optimal_from", "optimal_to",
        "dp_threshold", "report_profile", "brief_segments", "report_lang",
    ),
    "works": ("report_profile", "brief_segments", "report_lang"),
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


def chapter_paths(well_id: int, chapter: str, profile: str = "full",
                  brief_segments: bool = True, lang: str = "ru") -> tuple[Path, Path]:
    """Путь кэша главы. Суффиксы profile/lang — КРИТИЧНЫ.

    Без них полный, краткий RU и краткий EN пишут в ОДИН файл `<chapter>.pdf`,
    а params_sig у них разный → каждая следующая сборка считает кэш невалидным
    и пересобирает всё заново. Сборка трёх документов подряд превращалась в три
    холодных прохода (~400 с каждый вместо 15 с). Схема суффиксов — как в
    period_paths: для ("full", "ru") имя прежнее, накопленный кэш не теряется."""
    d = _well_dir(well_id)
    key = chapter if profile == "full" else f"{chapter}_{profile}"
    if profile != "full" and not brief_segments:
        key += "_noseg"
    if lang != "ru":
        key += f"_{lang}"
    return d / f"{key}.pdf", d / f"{key}.json"


def period_paths(well_id: int, report_id: int, profile: str = "full",
                  brief_segments: bool = True, lang: str = "ru") -> tuple[Path, Path]:
    d = _well_dir(well_id)
    # Суффикс только для не-"full" — не инвалидирует уже накопленный кэш полных отчётов.
    key = f"period_{report_id}" if profile == "full" else f"period_{report_id}_{profile}"
    # brief_segments=False меняет контент раздела «Сегментный анализ» только в
    # profile != "full" — доп. суффикс, иначе коллизия с дефолтом (True).
    if profile != "full" and not brief_segments:
        key += "_noseg"
    # Суффикс языка только для не-"ru" — не инвалидирует накопленный русский кэш.
    if lang != "ru":
        key += f"_{lang}"
    return d / f"{key}.pdf", d / f"{key}.json"


def params_signature(chapter: str, req: dict) -> dict:
    # cycle_id — во ВСЕХ главах: он фильтрует блоки на входе сборки, поэтому
    # кэш главы, собранной для другого цикла, валидным считать нельзя.
    keys = _PARAMS_KEYS_BY_CHAPTER.get(chapter, ()) + ("cycle_id",)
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


def _pdf_is_readable(path: Path) -> bool:
    """Файл кэша — действительно читаемый PDF, а не обрезок.

    ЗАЧЕМ: существования файла недостаточно. Если сборка главы оборвалась
    (перезапуск сервера, падение xelatex до записи), на диске остаётся
    неполный PDF, а мета-файл рядом продолжает совпадать по сигнатурам —
    кэш считается валидным. Общая сборка подключает такой файл через
    \\includepdf и падает с «Unable to load picture» / «File ended
    prematurely», причём КАЖДЫЙ раз, пока сигнатура не изменится: главы по
    отдельности собираются, а полный отчёт — нет (скв.103, 2026-08-04).
    Проверка дешёвая: заголовок и наличие завершающего %%EOF.
    """
    try:
        size = path.stat().st_size
        if size < 1024:
            return False
        with path.open("rb") as f:
            if f.read(5) != b"%PDF-":
                return False
            f.seek(max(0, size - 2048))
            return b"%%EOF" in f.read()
    except OSError:
        return False


def is_chapter_cache_valid(db: Session, well_id: int, chapter: str, req: dict,
                           profile: str = "full", brief_segments: bool = True,
                           lang: str = "ru") -> bool:
    pdf_path, meta_path = chapter_paths(well_id, chapter, profile, brief_segments, lang)
    if not pdf_path.exists() or not meta_path.exists():
        return False
    if not _pdf_is_readable(pdf_path):
        log.warning("Кэш главы %s скв.%s повреждён (%s) — пересобираем",
                    chapter, well_id, pdf_path)
        return False
    meta = _read_meta(meta_path)
    if meta is None:
        return False
    # Шаблон/код рендера изменился (или мета старого формата без render_sig) →
    # пересобрать, иначе новые разделы шаблона не попадут в PDF.
    if meta.get("render_sig") != render_signature():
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


def save_chapter_pdf(db: Session, well_id: int, chapter: str, src_pdf_path: Path, req: dict,
                     profile: str = "full", brief_segments: bool = True,
                     lang: str = "ru") -> None:
    pdf_path, meta_path = chapter_paths(well_id, chapter, profile, brief_segments, lang)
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
        "render_sig": render_signature(),
    }
    tmp_meta = meta_path.with_suffix(".json.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp_meta.replace(meta_path)


def get_chapter_pdf_path(well_id: int, chapter: str, profile: str = "full",
                         brief_segments: bool = True, lang: str = "ru") -> Path | None:
    pdf_path, _ = chapter_paths(well_id, chapter, profile, brief_segments, lang)
    return pdf_path if pdf_path.exists() else None


def is_period_cache_valid(db: Session, well_id: int, report_id: int,
                          expected_no: int | None = None,
                          profile: str = "full",
                          brief_segments: bool = True,
                          lang: str = "ru") -> bool:
    pdf_path, meta_path = period_paths(well_id, report_id, profile, brief_segments, lang)
    if not pdf_path.exists() or not meta_path.exists():
        return False
    if not _pdf_is_readable(pdf_path):
        log.warning("Кэш периода %s скв.%s повреждён (%s) — пересобираем",
                    report_id, well_id, pdf_path)
        return False
    meta = _read_meta(meta_path)
    if meta is None:
        return False
    # Шаблон/код рендера изменился (или мета старого формата) → пересобрать.
    if meta.get("render_sig") != render_signature():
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
                    report_no: int | None = None,
                    profile: str = "full",
                    brief_segments: bool = True,
                    lang: str = "ru") -> None:
    pdf_path, meta_path = period_paths(well_id, report_id, profile, brief_segments, lang)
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
        "render_sig": render_signature(),
    }
    tmp_meta = meta_path.with_suffix(".json.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    tmp_meta.replace(meta_path)


def get_period_pdf_path(well_id: int, report_id: int, profile: str = "full",
                        brief_segments: bool = True, lang: str = "ru") -> Path | None:
    # profile/lang обязательны к передаче наравне с is_period_cache_valid/save_period_pdf —
    # иначе для profile="brief"/lang="en" здесь читался бы файл full/ru-кэша (см. period_paths).
    pdf_path, _ = period_paths(well_id, report_id, profile, brief_segments, lang)
    return pdf_path if pdf_path.exists() else None
