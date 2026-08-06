"""
Роутер отчёта об адаптации скважины.

Страница /adaptation-report — интерактивная настройка и просмотр PDF в iframe.
Данные редактируются (периоды этапов), PDF генерируется по кнопке.
"""
from __future__ import annotations

import logging
import tempfile
import time as time_module
from datetime import date, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.db import SessionLocal
from backend.deps import get_current_user
from backend.models.wells import Well
from backend.services.adaptation_report_service import (
    collect_report_data,
    collect_stage_stats,
    validate_stages,
    suggest_stages_from_events,
    compute_monthly_stats,
    _add_formatted_fields,
    _format_comparison,
    _fmt_num,
    DEFAULT_ADAPT_DURATION_DAYS,
)
from backend.services import customer_baseline_service as bsvc
from backend.models.wells import Well as _Well
from backend.config.status_registry import STATUS_BY_LABEL

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/adaptation-report", tags=["adaptation-report"])
pages_router = APIRouter(tags=["adaptation-report-pages"])

templates = Jinja2Templates(directory="backend/templates")
templates.env.globals["time"] = lambda: int(time_module.time())


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _json_safe(obj):
    """Преобразовать Python-значения в JSON-совместимые."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, datetime):
        return obj.isoformat(timespec="minutes")
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, float):
        import math
        if math.isnan(obj) or math.isinf(obj):
            return None
        return round(obj, 4)
    return obj


# ═══════════════════════════════════════════════════════════════════
#  API-эндпоинты
# ═══════════════════════════════════════════════════════════════════

# ─────── Persistent UI state (Этап D, sticky workspace) ───────
#
# Таблица создаётся IF NOT EXISTS при первом обращении (как well_daily).
# state — JSONB с любыми полями формы (даты, описания, активный tab).

_STATE_TABLE_INITIALIZED = False


def _ensure_state_table(db: Session) -> None:
    global _STATE_TABLE_INITIALIZED
    if _STATE_TABLE_INITIALIZED:
        return
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS adaptation_report_state (
            well_id    INTEGER PRIMARY KEY REFERENCES wells(id) ON DELETE CASCADE,
            state      JSONB   NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))
    db.commit()
    _STATE_TABLE_INITIALIZED = True


_OBSCONC_TABLE_INITIALIZED = False


def _ensure_obsconc_table(db: Session) -> None:
    """Таблица persist завершающего текста наблюдения. Отдельная (НЕ в
    adaptation_report_state, который клиент перезаписывает целиком → гонка).
    Создаётся в рантайме, как adaptation_report_state (без alembic)."""
    global _OBSCONC_TABLE_INITIALIZED
    if _OBSCONC_TABLE_INITIALIZED:
        return
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS observation_conclusion (
            well_id    INTEGER PRIMARY KEY REFERENCES wells(id) ON DELETE CASCADE,
            enabled    BOOLEAN NOT NULL DEFAULT TRUE,
            body       TEXT,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))
    db.commit()
    _OBSCONC_TABLE_INITIALIZED = True


def _tex_multiline(s: str) -> str:
    """Экранировать текст + сохранить переносы для LaTeX: пустая строка → абзац
    (LaTeX сам разбивает), одиночный перенос внутри абзаца → `\\\\` (перенос
    строки). Без этого многострочный текст (напр. нумерованный список выводов)
    сливается в один абзац. Паритет с HTML, где `\\n`→`<br>`."""
    from backend.services.daily_report_service import _tex_escape as _esc
    import re
    esc = _esc(s or "")
    paras = re.split(r"\n[ \t]*\n", esc)          # абзацы по пустой строке
    out = []
    for p in paras:
        p = p.strip("\n")
        if not p.strip():
            continue
        out.append(re.sub(r"\n", r" \\\\ ", p))   # одиночный перенос → \\
    return "\n\n".join(out)


def save_obs_conclusion(db: Session, well_id: int, enabled, body) -> None:
    """Сохранить завершающий текст наблюдения (единый источник для сервера)."""
    _ensure_obsconc_table(db)
    db.execute(text("""
        INSERT INTO observation_conclusion (well_id, enabled, body, updated_at)
        VALUES (:wid, :en, :body, CURRENT_TIMESTAMP)
        ON CONFLICT (well_id) DO UPDATE
        SET enabled = EXCLUDED.enabled, body = EXCLUDED.body,
            updated_at = CURRENT_TIMESTAMP
    """), {"wid": well_id, "en": bool(enabled), "body": body})
    db.commit()


def load_obs_conclusion(db: Session, well_id: int):
    """(enabled, body) из БД или (None, None) если не сохранён."""
    try:
        _ensure_obsconc_table(db)
        row = db.execute(text(
            "SELECT enabled, body FROM observation_conclusion WHERE well_id = :wid"
        ), {"wid": well_id}).fetchone()
    except Exception:
        log.exception("load_obs_conclusion failed for well %s", well_id)
        return None, None
    if not row:
        return None, None
    return bool(row[0]), row[1]


class _ObsConclusionBody(BaseModel):
    enabled: bool = True
    text: str | None = None


@router.get("/obs-conclusion/{well_id}")
def api_get_obs_conclusion(well_id: int, db: Session = Depends(get_db)):
    """Сохранённый завершающий текст наблюдения (для восстановления после
    перезагрузки страницы — единый источник с PDF-сборкой)."""
    en, body = load_obs_conclusion(db, well_id)
    return {"well_id": well_id, "enabled": en, "text": body}


@router.put("/obs-conclusion/{well_id}")
def api_put_obs_conclusion(well_id: int, body: _ObsConclusionBody,
                           db: Session = Depends(get_db)):
    """Сохранить завершающий текст наблюдения (вызывается wizard при правке)."""
    save_obs_conclusion(db, well_id, body.enabled, body.text)
    return {"ok": True, "well_id": well_id}


@router.get("/state/{well_id}")
def api_get_state(well_id: int, db: Session = Depends(get_db)):
    _ensure_state_table(db)
    row = db.execute(text("""
        SELECT state, updated_at FROM adaptation_report_state
        WHERE well_id = :wid
    """), {"wid": well_id}).fetchone()
    if not row:
        return {"well_id": well_id, "state": {}, "updated_at": None}
    return {
        "well_id": well_id,
        "state": row[0] or {},
        "updated_at": row[1].isoformat(timespec="seconds") if row[1] else None,
    }


class _StateBody(BaseModel):
    state: dict


@router.put("/state/{well_id}")
def api_put_state(well_id: int, body: _StateBody, db: Session = Depends(get_db)):
    _ensure_state_table(db)
    import json as _json
    db.execute(text("""
        INSERT INTO adaptation_report_state (well_id, state, updated_at)
        VALUES (:wid, CAST(:state AS JSONB), CURRENT_TIMESTAMP)
        ON CONFLICT (well_id) DO UPDATE
        SET state = EXCLUDED.state, updated_at = CURRENT_TIMESTAMP
    """), {"wid": well_id, "state": _json.dumps(body.state, default=str)})
    db.commit()
    return {"ok": True, "well_id": well_id}


@router.delete("/state/{well_id}")
def api_delete_state(well_id: int, db: Session = Depends(get_db)):
    _ensure_state_table(db)
    res = db.execute(
        text("DELETE FROM adaptation_report_state WHERE well_id = :wid"),
        {"wid": well_id},
    )
    db.commit()
    return {"ok": True, "deleted": res.rowcount > 0}


@router.get("/wells")
def list_wells(db: Session = Depends(get_db)):
    """Список ВСЕХ скважин для выпадающего списка.

    Возвращает все скважины с пометкой наличия этапов (obs_count, adapt_count).
    Для скважин без этапов даты можно задать вручную.
    """
    rows = db.execute(text("""
        SELECT w.id, w.number, w.name,
               COUNT(*) FILTER (WHERE ws.status = 'Наблюдение') AS obs_cnt,
               COUNT(*) FILTER (WHERE ws.status = 'Адаптация') AS adapt_cnt
        FROM wells w
        LEFT JOIN well_status ws ON ws.well_id = w.id
        GROUP BY w.id, w.number, w.name
        ORDER BY w.number
    """)).fetchall()

    return {
        "wells": [
            {
                "id": r[0],
                "number": r[1],
                "name": r[2] or f"Скв {r[1]}",
                "obs_count": int(r[3] or 0),
                "adapt_count": int(r[4] or 0),
            }
            for r in rows
        ]
    }


def _to_static_url(abs_path: str | None) -> str | None:
    """Преобразовать абсолютный путь в TEMP_DIR в URL для статики."""
    if not abs_path:
        return None
    p = Path(abs_path)
    # TEMP_DIR = backend/static/generated/temp/ → URL /static/generated/temp/...
    parts = p.parts
    if "static" in parts:
        idx = parts.index("static")
        rel = "/".join(parts[idx + 1:])
        return f"/static/{rel}"
    return None


def _attach_chart_urls(data: dict) -> dict:
    """Заменить абсолютные пути графиков на /static/ URL."""
    for stage_key in ("observation", "adaptation", "optimal_regime"):
        stage = data.get(stage_key) or {}
        if not stage:
            continue
        for k in (
            "pressure_chart_path", "dp_chart_path",
            "flow_chart_path", "combined_chart_path",
        ):
            if k in stage:
                stage[k] = _to_static_url(stage.get(k))
    return data


@router.get("/stage-data")
def get_stage_data(
    well_id: int = Query(...),
    with_charts: bool = Query(False, description="Render PNG charts"),
    with_reagent: bool = Query(False, description="Include reagent effectiveness"),
    adapt_days: int = Query(
        DEFAULT_ADAPT_DURATION_DAYS,
        description="Длительность адаптации для events-подсказки",
    ),
    db: Session = Depends(get_db),
):
    """Вернуть всё что нужно для предзаполнения формы:

    - `stages_from_status`: даты из well_status (если есть)
    - `stages_from_events`: подсказка по событиям (установка оборуд. + вбросы)
    - `source_used`: какой источник использован по умолчанию
      ('status' | 'events' | 'manual')
    - `observation`/`adaptation`/`comparison` — статистика (если получилось)

    Источник по умолчанию: status > events > manual (пусто).
    Фронт может переключить выбор пользователя.
    """
    # 1. Попробовать автодетект из well_status
    v = validate_stages(db, well_id)
    def _iso(dt):
        if dt is None:
            return None
        if isinstance(dt, datetime):
            return dt.isoformat(timespec="minutes")
        return dt.isoformat()

    stages_from_status = None
    if v.ok:
        stages_from_status = {
            "obs_from": _iso(v.obs_from),
            "obs_to": _iso(v.obs_to),
            "adapt_from": _iso(v.adapt_from),
            "adapt_to": _iso(v.adapt_to),
            "warnings": v.warnings,
        }

    # 2. Подсказка по событиям (всегда считаем)
    ev = suggest_stages_from_events(db, well_id, default_adapt_days=adapt_days)
    stages_from_events = None
    if ev.get("obs_from") or ev.get("adapt_from"):
        stages_from_events = {
            "obs_from": _iso(ev.get("obs_from")),
            "obs_to": _iso(ev.get("obs_to")),
            "adapt_from": _iso(ev.get("adapt_from")),
            "adapt_to": _iso(ev.get("adapt_to")),
            "rationale": ev.get("rationale", {}),
            "default_adapt_days": ev.get("default_adapt_days"),
        }

    # 3. Выбор дефолтного источника
    if stages_from_status:
        source_used = "status"
    elif stages_from_events and stages_from_events.get("adapt_from"):
        source_used = "events"
    else:
        source_used = "manual"

    # 4. Собираем статистику по выбранному источнику (если даты есть)
    if source_used == "status":
        data = collect_report_data(
            db, well_id,
            render_charts=with_charts,
            include_reagent_effectiveness=with_reagent,
        )
    elif source_used == "events":
        data = collect_report_data(
            db, well_id,
            obs_from=ev.get("obs_from"), obs_to=ev.get("obs_to"),
            adapt_from=ev.get("adapt_from"), adapt_to=ev.get("adapt_to"),
            render_charts=with_charts,
            include_reagent_effectiveness=with_reagent,
        )
    else:
        # Нет источника — только well-инфо
        well = db.query(Well).filter(Well.id == well_id).first()
        data = {"ok": False, "error": "Нет данных для автодетекта этапов"}
        if well:
            row = db.execute(text("""
                SELECT choke_diam_mm, horizon FROM well_construction
                WHERE well_no = :wno
                ORDER BY data_as_of DESC NULLS LAST LIMIT 1
            """), {"wno": str(well.number)}).fetchone()
            data["well"] = {
                "id": well.id,
                "number": str(well.number),
                "name": well.name,
                "horizon": str(row[1]) if row and row[1] else None,
                "choke_mm": float(row[0]) if row and row[0] else None,
                "lat": float(well.lat) if well.lat else None,
                "lon": float(well.lon) if well.lon else None,
            }

    if data.get("ok"):
        _attach_chart_urls(data)

    # Добавляем метаинформацию об источниках
    data["stages_from_status"] = stages_from_status
    data["stages_from_events"] = stages_from_events
    data["source_used"] = source_used
    data["all_stages"] = _load_all_stages(db, well_id)

    return _json_safe(data)


def _load_all_stages(db: Session, well_id: int) -> list[dict]:
    """История этапов из well_status (для отображения плиток в UI)."""
    rows = db.execute(text("""
        SELECT (dt_start AT TIME ZONE 'Asia/Tashkent')::timestamp AS dt_from,
               (dt_end   AT TIME ZONE 'Asia/Tashkent')::timestamp AS dt_to,
               status,
               note
        FROM well_status
        WHERE well_id = :wid
        ORDER BY dt_start ASC
    """), {"wid": well_id}).fetchall()

    today = datetime.now()
    out: list[dict] = []
    for r in rows:
        dt_from, dt_to, status, note = r[0], r[1], r[2], r[3]
        is_open = dt_to is None
        end_for_calc = dt_to or today
        duration_days = None
        if dt_from is not None:
            delta = end_for_calc - dt_from
            duration_days = round(delta.total_seconds() / 86400.0, 1)
        color = (STATUS_BY_LABEL.get(status) or {}).get("color") or "#6c757d"
        out.append({
            "status": status,
            "color": color,
            "dt_from": dt_from,
            "dt_to": dt_to,
            "is_open": is_open,
            "duration_days": duration_days,
            "note": (note or "").strip() or None,
        })
    return out


class CustomDatesRequest(BaseModel):
    well_id: int
    obs_from: datetime
    obs_to: datetime
    adapt_from: datetime
    adapt_to: datetime
    with_charts: bool = True
    with_reagent: bool = True
    obs_description: str | None = None
    obs_conclusion_enabled: bool = True
    obs_conclusion_text: str | None = None
    adapt_description: str | None = None
    # Оптимальный режим
    optimal_mode: str = "auto"           # "auto" | "manual" | "off"
    optimal_window_days: int = 3
    optimal_from: datetime | None = None
    optimal_to: datetime | None = None
    # Глава «Анализ исходных данных»
    include_customer_chapter: bool = False
    customer_periods: list[dict] = []
    # Toggle разделов PDF — ключи: well_info, customer_data,
    # observation, adaptation, charts_compare, comparison.
    # Если ключ не передан → True (включён по умолчанию).
    sections: dict[str, bool] | None = None
    # Порог простоя ΔP (атм). Точка считается простоем если
    # (p_tube - p_line) < dp_threshold ИЛИ purge_flag.
    # Дефолт 0.1; диапазон 0.0..1.0.
    dp_threshold: float = 0.1
    # ── Режимы превью (главы / отдельный блок) ──
    # only_chapter — рендерить ТОЛЬКО одну главу (well_info | customer_data |
    # observation | adaptation | charts_compare | comparison). Все остальные
    # \BLOCK{ if include_sections.* } будут False, шаблон их пропустит.
    only_chapter: str | None = None
    # only_block_id — отфильтровать observation_blocks/adaptation_blocks до
    # одного блока с этим customer_report_block.id. Используется вместе с
    # only_chapter="observation"/"adaptation" для превью одной плитки.
    only_block_id: int | None = None
    # Номер раздела «Отчёт за период» в PDF (заголовок «N. Отчёт за период»,
    # подразделы «N.1…», рисунки «N.x»). Дефолт '3' (в .tex). Настраивается из UI.
    period_section_no: str | None = None
    # Изоляция отчётов: PDF главы «Отчёт за период» собирает блоки ТОЛЬКО этого
    # сохранённого отчёта (params.period_report_id). None → все period-блоки.
    period_report_id: int | None = None
    # Общий отчёт (Step 7): список сохранённых отчётов за период для сборки в один
    # документ (раздел «Отчёты за периоды», подразделы по каждому, хронологически).
    # Пусто/None → period-раздел не выводится. Имеет приоритет над period_report_id.
    period_report_ids: list[int] | None = None
    # Цикл обслуживания (заход на скважину). Цикл открывается Наблюдением и
    # владеет своими блоками всех глав. None → все блоки скважины (как раньше).
    cycle_id: int | None = None
    # Кэширование PDF по главам (ускорение финальной сборки): при полной сборке
    # (only_chapter=None) главы, чей PDF уже закэширован и не устарел (см.
    # chapter_pdf_cache), подключаются через \includepdf вместо пересчёта.
    # По умолчанию включено; UI даёт чекбокс для принудительной полной пересборки.
    use_cached_chapters: bool = True
    # Профиль сборки: "full" — полный отчёт (дефолт), "brief" — сокращённый
    # (2 стр. на главу; скрытие контента — гейтами в adaptation_report.tex).
    report_profile: str = "full"
    # Сегментный анализ в сокращённом отчёте (report_profile="brief"):
    # подробности, включается по желанию. В full-профиле не влияет ни на что.
    brief_segments: bool = True
    # Язык отчёта: "ru" (по умолчанию) | "en". Неизвестное значение → "ru".
    # Прокидывается тем же маршрутом, что report_profile (см. GLOSSARY_report_en.md).
    report_lang: str = "ru"
    # Порядковый номер периодного отчёта («Отчёт №N» на титуле) — проставляется
    # при внутренней пересборке одного периода в рамках общей сборки (см.
    # _build_full_report_cached). Для обычного превью (Шаг 8) не используется.
    period_report_no: int | None = None

    @field_validator("obs_from", "obs_to", "adapt_from", "adapt_to", mode="before")
    @classmethod
    def _parse_date_str(cls, v):
        """Parse date string without time (e.g. '2026-02-02') as datetime."""
        if v is None:
            return v
        if isinstance(v, datetime):
            return v
        if isinstance(v, date):
            return datetime.combine(v, datetime.min.time())
        if isinstance(v, str):
            # Try ISO datetime first
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
                try:
                    return datetime.strptime(v, fmt)
                except ValueError:
                    continue
        return v  # Let Pydantic raise validation error

    @field_validator("optimal_from", "optimal_to", mode="before")
    @classmethod
    def _parse_optional_date_str(cls, v):
        """Parse optional date string without time as datetime."""
        if v is None:
            return v
        if isinstance(v, datetime):
            return v
        if isinstance(v, date):
            return datetime.combine(v, datetime.min.time())
        if isinstance(v, str):
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
                try:
                    return datetime.strptime(v, fmt)
                except ValueError:
                    continue
        return v


@router.post("/compute")
def compute_with_custom_dates(
    req: CustomDatesRequest,
    db: Session = Depends(get_db),
):
    """Пересчитать статистику с явно заданными датами.

    По умолчанию рендерит графики и считает эффективность реагентов.
    """
    data = collect_report_data(
        db, req.well_id,
        obs_from=req.obs_from, obs_to=req.obs_to,
        adapt_from=req.adapt_from, adapt_to=req.adapt_to,
        render_charts=req.with_charts,
        include_reagent_effectiveness=req.with_reagent,
        obs_description_override=req.obs_description,
        adapt_description_override=req.adapt_description,
        optimal_mode=req.optimal_mode,
        optimal_window_days=req.optimal_window_days,
        optimal_from=req.optimal_from,
        optimal_to=req.optimal_to,
        include_customer_chapter=req.include_customer_chapter,
        customer_periods=req.customer_periods,
        dp_threshold=req.dp_threshold,
    )
    if data.get("ok") and req.with_charts:
        _attach_chart_urls(data)
    return _json_safe(data)


# ═══════════════════════════════════════════════════════════════════
#  Customer baseline endpoints (для главы «Анализ исходных данных»)
# ═══════════════════════════════════════════════════════════════════

def _is_admin(request: Request) -> bool:
    return bool(request.session.get("is_admin", False))


@router.get("/observation-intro")
def api_observation_intro(
    well_id: int = Query(...),
    obs_from: str | None = Query(None),
    obs_to: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Данные §3.1 (период/описание) и §3.2 (список датчиков) для HTML-превью главы
    «Наблюдение». Источник тот же, что у PDF (_build_observation_intro) → паритет.
    Даты не заданы → авто-детект этапа наблюдения (validate_stages)."""
    from datetime import datetime as _dt
    from backend.services.adaptation_report_service import _build_observation_intro

    def _parse(s):
        if not s:
            return None
        try:
            return _dt.fromisoformat(str(s).replace("Z", "").split("+")[0])
        except Exception:
            return None

    of, ot = _parse(obs_from), _parse(obs_to)
    if of is None or ot is None:
        v = validate_stages(db, well_id)
        if getattr(v, "ok", False):
            of = of or v.obs_from
            ot = ot or v.obs_to
    if of is None or ot is None:
        return {"ok": False, "error": "no_dates"}
    try:
        return {"ok": True, "intro": _build_observation_intro(db, well_id, of, ot)}
    except Exception:
        log.exception("observation-intro failed for well %s", well_id)
        return {"ok": False, "error": "build_failed"}


@router.get("/baselines")
def api_baselines_list(
    well_id: int = Query(...),
    cycle_id: int | None = Query(None, description="Фильтр по циклу обслуживания"),
    db: Session = Depends(get_db),
):
    """Список baseline-ов для скважины (cycle_id — только этого захода)."""
    return {
        "well_id": well_id,
        "baselines": bsvc.list_baselines(db, well_id, cycle_id=cycle_id),
    }


class PeriodAnalysisRequest(BaseModel):
    well_id: int
    period_from: date
    period_to: date
    description: str | None = None
    # Ширина окна для поиска наилучшего подпериода (detect_optimal_windows).
    # По умолчанию 3 сут.; 0 или None — модуль best_window не считается.
    window_days: int = 3


@router.post("/source-analysis")
def api_source_analysis(
    req: PeriodAnalysisRequest,
    db: Session = Depends(get_db),
):
    """Полный анализ периода по данным заказчика (well_daily) + доп. блоки
    по нашим данным (pressure_raw/events): измерения по датчикам, продувки,
    вбросы реагента, наиболее эффективное окно.
    """
    well = db.query(_Well).filter(_Well.id == req.well_id).first()
    if not well:
        raise HTTPException(404, "Скважина не найдена")
    data = bsvc.compute_period_analysis(
        db, str(well.number), req.period_from, req.period_to, req.description,
        well_id=req.well_id,
        window_days=req.window_days,
    )
    # Добавим сравнение с baseline-ами
    baselines = bsvc.list_baselines(db, req.well_id)
    data["baselines_comparison"] = bsvc.compare_to_baselines(data, baselines)
    data["well"] = {"id": well.id, "number": str(well.number), "name": well.name}
    return _json_safe(data)


class BaselineCreateRequest(BaseModel):
    well_id: int
    name: str
    period_from: date
    period_to: date
    source: str = "customer"
    notes: str | None = None
    is_pinned: bool = False
    precomputed_stats: dict | None = None  # для source='observation'
    cycle_id: int | None = None            # цикл исследования (шаг 1 мастера)
    # Значения введены оператором вручную (архивные скважины без данных
    # манометров). Метрики приходят в precomputed_stats; незаполненные
    # остаются None и НЕ подставляются нулём.
    is_manual: bool = False


@router.post("/baselines")
def api_baseline_create(
    req: BaselineCreateRequest,
    request: Request,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Создать baseline (только админ)."""
    if not _is_admin(request):
        raise HTTPException(403, "Сохранение baseline доступно только администратору")
    try:
        bl = bsvc.save_baseline(
            db,
            well_id=req.well_id,
            name=req.name.strip() or "Базовый",
            period_from=req.period_from,
            period_to=req.period_to,
            source=req.source,
            notes=req.notes,
            created_by=current_user,
            is_pinned=req.is_pinned,
            precomputed_stats=req.precomputed_stats,
            cycle_id=req.cycle_id,
            is_manual=req.is_manual,
        )
        return {"ok": True, "baseline": bl}
    except ValueError as e:
        raise HTTPException(400, str(e))


class ObservationBaselineRequest(BaseModel):
    well_id: int
    obs_from: datetime
    obs_to: datetime
    name: str = "Этап наблюдения"
    notes: str | None = None
    is_pinned: bool = True
    cycle_id: int | None = None            # цикл исследования (шаг 1 мастера)


@router.post("/baselines/observation")
def api_baseline_observation(
    req: ObservationBaselineRequest,
    request: Request,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Зафиксировать baseline по этапу наблюдения (НАШИ данные через
    pressure_raw → flow_rate pipeline). Источник = 'observation'.

    В отличие от /baselines (source='customer' по сводке заказчика),
    этот baseline считается из реальных датчиков LoRa за период наблюдения.
    """
    if not _is_admin(request):
        raise HTTPException(403, "Сохранение baseline доступно только администратору")
    try:
        bl = bsvc.save_observation_baseline(
            db,
            well_id=req.well_id,
            name=req.name.strip() or "Этап наблюдения",
            obs_from=req.obs_from,
            obs_to=req.obs_to,
            notes=req.notes,
            created_by=current_user,
            is_pinned=req.is_pinned,
            cycle_id=req.cycle_id,
        )
        return {"ok": True, "baseline": bl}
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class BaselineUpdateRequest(BaseModel):
    name: str | None = None
    notes: str | None = None
    is_pinned: bool | None = None


@router.patch("/baselines/{baseline_id}")
def api_baseline_update(
    baseline_id: int,
    req: BaselineUpdateRequest,
    request: Request,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Обновить метаданные baseline (только админ)."""
    if not _is_admin(request):
        raise HTTPException(403, "Изменение baseline доступно только администратору")
    bl = bsvc.update_baseline(
        db, baseline_id,
        name=req.name, notes=req.notes, is_pinned=req.is_pinned,
    )
    if not bl:
        raise HTTPException(404, "Baseline не найден")
    return {"ok": True, "baseline": bl}


@router.delete("/baselines/{baseline_id}")
def api_baseline_delete(
    baseline_id: int,
    request: Request,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Удалить baseline (только админ)."""
    if not _is_admin(request):
        raise HTTPException(403, "Удаление baseline доступно только администратору")
    if not bsvc.delete_baseline(db, baseline_id):
        raise HTTPException(404, "Baseline не найден")
    return {"ok": True}


class ResolvePeriodRequest(BaseModel):
    anchor: date
    preset: str  # week | month | calendar | custom
    n_days: int | None = None
    direction: str = "before"  # before | after
    include_anchor: bool = False


@router.get("/our-segment")
def api_our_segment(
    well_id: int = Query(...),
    date_from: date = Query(...),
    date_to: date = Query(...),
    db: Session = Depends(get_db),
):
    """Наши данные после масок (pressure_raw → clean → masks) за произвольный период.

    Используется в шаге 4 для наложения наших данных на выбранный участок
    данных заказчика.

    Возвращает chart_data (массив часовых точек) + сводные статистики
    (Q ср/мед/cum, ΔP мед, P_tube/P_line мед, working/downtime hours).
    """
    well = db.query(_Well).filter(_Well.id == well_id).first()
    if not well:
        raise HTTPException(404, "Скважина не найдена")
    if date_from > date_to:
        raise HTTPException(400, "date_from > date_to")
    # Штуцер: читаем из well_construction по номеру скважины (как в compute_monthly_stats),
    # т.к. у Well нет поля choke_mm — оно в well_construction.choke_diam_mm
    try:
        row = db.execute(text("""
            SELECT choke_diam_mm FROM well_construction
            WHERE well_no = :wno
            ORDER BY data_as_of DESC NULLS LAST LIMIT 1
        """), {"wno": str(well.number)}).fetchone()
        choke_mm = float(row[0]) if row and row[0] else None
        if choke_mm is not None and choke_mm <= 0:
            choke_mm = None
    except Exception:
        choke_mm = None
    stats = collect_stage_stats(
        db, well, choke_mm, date_from, date_to,
        render_charts=False, chart_tag="",
    )
    cd = stats.get("chart_data") or []
    return {
        "ok": True,
        "well_id": well_id,
        "well_number": str(well.number),
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "duration_days": stats.get("duration_days"),
        "duration_label": stats.get("duration_label"),
        "chart_data": cd,
        "events_for_chart": stats.get("events_for_chart") or [],
        "stats": {
            "p_tube_median": stats.get("p_tube_median"),
            "p_line_median": stats.get("p_line_median"),
            "dp_median":     stats.get("dp_median"),
            "flow_median":   stats.get("flow_median"),
            "flow_avg":      stats.get("flow_avg"),
            "flow_cumulative": stats.get("flow_cumulative"),
            "hours_with_data": stats.get("hours_with_data"),
            "working_hours":   stats.get("working_hours"),
            "downtime_hours":  stats.get("downtime_hours"),
            "utilization_pct": stats.get("utilization_pct"),
            "purge_count":     stats.get("purge_count"),
        },
    }


@router.post("/resolve-period")
def api_resolve_period(req: ResolvePeriodRequest):
    """Разрешить (anchor, preset) → (period_from, period_to). Чистая функция."""
    try:
        pf, pt = bsvc.resolve_period(
            req.anchor, req.preset,
            n_days=req.n_days,
            direction=req.direction,
            include_anchor=req.include_anchor,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"period_from": pf.isoformat(), "period_to": pt.isoformat(),
            "days": (pt - pf).days + 1}


@router.get("/monthly-stats")
def get_monthly_stats(
    well_id: int = Query(...),
    months_back: int = Query(24, description="Глубина истории в месяцах"),
    db: Session = Depends(get_db),
):
    """Помесячная статистика скважины (Q mean/median/min/max, тренд, события)."""
    months = compute_monthly_stats(db, well_id, months_back=months_back)
    return {"well_id": well_id, "months": _json_safe(months)}


@router.get("/timeline")
def api_timeline(
    well_id: int = Query(...),
    db: Session = Depends(get_db),
):
    """Временная шкала скважины для конструктора периода на вкладке «Исходные данные».

    Возвращает диапазоны и опорные точки, нужные UI для отрисовки таймлайна:
    - customer_data: первый/последний день в well_daily + кол-во дней
    - our_data: первый/последний час в pressure_hourly
    - stages: все записи well_status (наблюдение / адаптация / оптимизация / ...) с датами и цветами
    - today: текущая дата (анкер «сегодня»)
    """
    well = db.query(_Well).filter(_Well.id == well_id).first()
    if not well:
        raise HTTPException(404, "Скважина не найдена")

    # Берём well.number через прямой SQL — не через ORM. ORM может вернуть
    # Decimal('30') или 30.0; events.well/well_daily.well — VARCHAR '30'.
    # str(Decimal('30')) даёт '30' но Numeric может давать '30.00' → не совпадёт.
    wn_row = db.execute(text(
        "SELECT number FROM wells WHERE id = :wid"
    ), {"wid": well_id}).fetchone()
    well_number_raw = wn_row[0] if wn_row else well.number
    # Нормализация: '30.0' → '30', '30.00' → '30'
    try:
        wn_str = str(int(float(well_number_raw)))
    except Exception:
        wn_str = str(well_number_raw).strip()

    errors: list[dict] = []

    def _rollback_on_error(step: str, exc: Exception) -> None:
        """Каждое исключение делает транзакцию aborted в Postgres —
        rollback нужен ДО любого следующего запроса, иначе каскад из
        InFailedSqlTransaction. Все sub-queries здесь независимы.
        """
        log.exception("timeline: %s failed", step)
        errors.append({"step": step, "error": str(exc)})
        try:
            db.rollback()
        except Exception:
            pass

    # Диапазон well_daily (данные заказчика)
    customer = {"first_date": None, "last_date": None, "days_count": 0}
    try:
        from backend.services import customer_daily_service as csvc
        csvc.ensure_table(db)
        row = db.execute(text("""
            SELECT MIN(date), MAX(date), COUNT(*)
            FROM well_daily WHERE well = :wn
        """), {"wn": wn_str}).fetchone()
        if row and row[0]:
            customer = {
                "first_date": row[0].isoformat(),
                "last_date": row[1].isoformat(),
                "days_count": int(row[2] or 0),
            }
    except Exception as e:
        _rollback_on_error("well_daily", e)

    # Диапазон pressure_raw (наши датчики). Используем pressure_raw, а не
    # pressure_hourly — потому что pressure_hourly это агрегаты, которые
    # могут быть пустыми, даже если raw полный. Все рабочие модули
    # (daily_report, adaptation, flow_rate) читают из pressure_raw.
    our = {"first_date": None, "last_date": None, "rows": 0}
    try:
        from backend.services.adaptation_report_service import KUNGRAD_OFFSET
        row = db.execute(text("""
            SELECT MIN(measured_at), MAX(measured_at), COUNT(*)
            FROM pressure_raw WHERE well_id = :wid
        """), {"wid": well_id}).fetchone()
        if row and row[0]:
            # measured_at — UTC; для отображения переводим в локальное Asia/Tashkent
            our = {
                "first_date": (row[0] + KUNGRAD_OFFSET).date().isoformat(),
                "last_date":  (row[1] + KUNGRAD_OFFSET).date().isoformat(),
                "rows":       int(row[2] or 0),
            }
    except Exception as e:
        _rollback_on_error("pressure_raw", e)

    # Этапы из well_status (все записи, не только последние).
    # Пробуем сначала с AT TIME ZONE (если dt_start TIMESTAMPTZ), при ошибке
    # fallback на простой SELECT (если поле уже timestamp without tz).
    stages: list[dict] = []
    try:
        try:
            rows = db.execute(text("""
                SELECT status,
                       (dt_start AT TIME ZONE 'Asia/Tashkent')::timestamp,
                       (dt_end   AT TIME ZONE 'Asia/Tashkent')::timestamp,
                       note
                FROM well_status
                WHERE well_id = :wid
                ORDER BY dt_start
            """), {"wid": well_id}).fetchall()
        except Exception as e_tz:
            log.warning("timeline well_status tz cast failed, fallback: %s", e_tz)
            try:
                db.rollback()
            except Exception:
                pass
            rows = db.execute(text("""
                SELECT status, dt_start, dt_end, note
                FROM well_status
                WHERE well_id = :wid
                ORDER BY dt_start
            """), {"wid": well_id}).fetchall()
        for r in rows:
            label = r[0]
            color = STATUS_BY_LABEL.get(label, {}).get("color") or "#6b7280"
            stages.append({
                "label": label,
                "dt_start": r[1].isoformat() if r[1] else None,
                "dt_end":   r[2].isoformat() if r[2] else None,
                "color":    color,
                "note":     r[3] or "",
                "source":   "status",
            })
    except Exception as e:
        _rollback_on_error("well_status", e)

    # Ключевые события из events (для отображения как маркеры на шкале)
    events: list[dict] = []
    equip_first = None
    reagent_first = None
    try:
        # Установка оборудования (первый equip)
        row = db.execute(text("""
            SELECT MIN(event_time) FROM events
            WHERE well = :wno AND event_type = 'equip'
        """), {"wno": wn_str}).fetchone()
        if row and row[0]:
            equip_first = row[0]
            events.append({
                "kind":  "equip",
                "label": "Установка оборудования",
                "dt":    equip_first.isoformat() if hasattr(equip_first, 'isoformat') else str(equip_first),
                "color": "#0288d1",
                "icon":  "🔧",
            })
        # Первый вброс реагента
        row = db.execute(text("""
            SELECT MIN(event_time) FROM events
            WHERE well = :wno AND event_type = 'reagent'
        """), {"wno": wn_str}).fetchone()
        if row and row[0]:
            reagent_first = row[0]
            events.append({
                "kind":  "reagent_first",
                "label": "Первый вброс",
                "dt":    reagent_first.isoformat() if hasattr(reagent_first, 'isoformat') else str(reagent_first),
                "color": "#2e7d32",
                "icon":  "💧",
            })
    except Exception as e:
        _rollback_on_error("events", e)

    # Виртуальные этапы из событий — если в well_status пусто.
    # Логика как в suggest_stages_from_events (упрощённая):
    #   Наблюдение: equip_first .. (reagent_first - 1 день)
    #   Адаптация:  reagent_first .. today
    if not stages and equip_first:
        if reagent_first:
            obs_to = reagent_first
            obs_color = STATUS_BY_LABEL.get("Наблюдение", {}).get("color") or "#1565c0"
            stages.append({
                "label":    "Наблюдение (по событиям)",
                "dt_start": equip_first.isoformat() if hasattr(equip_first, 'isoformat') else str(equip_first),
                "dt_end":   obs_to.isoformat() if hasattr(obs_to, 'isoformat') else str(obs_to),
                "color":    obs_color,
                "note":     "Виртуальный этап: well_status пуст, восстановлено из events",
                "source":   "events",
            })
            adapt_color = STATUS_BY_LABEL.get("Адаптация", {}).get("color") or "#f57c00"
            stages.append({
                "label":    "Адаптация (по событиям)",
                "dt_start": reagent_first.isoformat() if hasattr(reagent_first, 'isoformat') else str(reagent_first),
                "dt_end":   None,
                "color":    adapt_color,
                "note":     "Виртуальный этап: well_status пуст, восстановлено из events",
                "source":   "events",
            })
        else:
            obs_color = STATUS_BY_LABEL.get("Наблюдение", {}).get("color") or "#1565c0"
            stages.append({
                "label":    "Наблюдение (по событиям)",
                "dt_start": equip_first.isoformat() if hasattr(equip_first, 'isoformat') else str(equip_first),
                "dt_end":   None,
                "color":    obs_color,
                "note":     "Виртуальный этап: well_status пуст, события вбросов не найдены",
                "source":   "events",
            })

    return {
        "ok": True,
        "well_id": well_id,
        "well_number": wn_str,
        "well_number_raw": str(well_number_raw),
        "today": date.today().isoformat(),
        "customer_data": customer,
        "our_data": our,
        "stages": stages,
        "events": events,
        "errors": errors,
    }


_SECTION_KEYS = (
    "well_info", "customer_data", "observation",
    "adaptation", "charts_compare", "comparison",
    # Глава «Отчёт за период» (chapter='period') — самостоятельный раздел,
    # гейт include_sections.period в .tex. Панель «Периоды» (Шаг 8) шлёт
    # only_chapter='period' → рендерится только эта секция.
    "period",
    # Глава «Стабильность в период работ» (chapter='works') — самостоятельный
    # раздел. Гейт в .tex — наличие works_blocks (аналог period).
    "works",
)


def _normalize_sections(
    sections: dict[str, bool] | None,
    only_chapter: str | None = None,
) -> dict[str, bool]:
    """Пользовательский dict → полный dict с дефолтами True для всех 6 глав.

    Помимо 6 канонических chapter-level ключей пропускает любые ATOM-ключи
    (`well_summary_table`, `obs_combined_chart`, ...), сохраняя их булевы
    значения. Это нужно для атомарной сборки PDF в шаге 7 wizard-а: каждая
    галочка → отдельный ключ → LaTeX-гейт `\\BLOCK{ if include_sections.KEY }`.
    Незаполненные ключи трактуются как True (блок включён по умолчанию).

    Параметр only_chapter (режим превью одной главы): если задан и совпадает
    с одним из канонических ключей — все 6 глав = False, только выбранная True.
    Атомарные ATOM-ключи передаются как есть (нужны для гейтов внутри главы).
    """
    src = sections or {}
    if only_chapter and only_chapter in _SECTION_KEYS:
        out: dict[str, bool] = {k: False for k in _SECTION_KEYS}
        out[only_chapter] = True
        # ATOM-флаги (например, gating подразделов §3) пропускаем как есть —
        # чтобы превью главы повторяло те же подгалочки, что и финальный PDF.
        for k, v in src.items():
            if k not in out:
                out[k] = bool(v)
        return out
    # charts_compare — удалённый артефакт старой версии: даёт ВТОРУЮ §5
    # («5. Графики этапов (сравнение)» вдобавок к «5. Сравнительный анализ»,
    # оба нумеруются 5 в sec-словаре). Форсируем OFF даже если старый
    # сохранённый вариант отчёта хранит charts_compare=True.
    out = {k: bool(src.get(k, k != "charts_compare")) for k in _SECTION_KEYS}
    out["charts_compare"] = False
    # comparison (§5 «Сравнительный анализ этапов») — убран из общего отчёта
    # по требованию: раздел оказывался орфаном после блока подписей в конце.
    # Форсируем OFF в сборке; standalone-превью главы (only_chapter='comparison')
    # не затрагивается — тот путь идёт через ветку only_chapter выше.
    out["comparison"] = False
    # Дополнительно: пропускаем все остальные ключи, не входящие в дефолтную
    # 6-ку — это атомарные блок-флаги от UI шага 7. Не валидируем имена, чтобы
    # каталог можно было расширять только в JS + LaTeX без правок здесь.
    for k, v in src.items():
        if k not in out:
            out[k] = bool(v)
    return out


def _build_pdf_response(
    db, well_id: int, *,
    obs_from=None, obs_to=None, adapt_from=None, adapt_to=None,
    obs_description=None, adapt_description=None,
    obs_conclusion_enabled: bool = True,
    obs_conclusion_text: str | None = None,
    optimal_mode="auto", optimal_window_days=3,
    optimal_from=None, optimal_to=None,
    include_customer_chapter=False, customer_periods=None,
    sections=None,
    with_charts: bool = True,
    with_reagent: bool = True,
    only_chapter: str | None = None,
    only_block_id: int | None = None,
    period_section_no: str | None = None,
    period_report_id: int | None = None,
    period_report_ids: list[int] | None = None,
    cycle_id: int | None = None,
    use_cached_chapters: bool = False,
    report_profile: str = "full",
    brief_segments: bool = True,
    report_lang: str = "ru",
    period_report_no: int | None = None,
    _cache_req: dict | None = None,
):
    """Общая реализация генерации preview-PDF.

    Режимы превью:
      • only_chapter — компилировать ТОЛЬКО одну главу из 6 канонических.
        Через include_sections все остальные ставятся False, шаблон их
        пропустит. xelatex всё равно проходит весь файл, но контента
        других глав в нём нет → секунды вместо десятков секунд.
      • only_block_id — отфильтровать observation_blocks/adaptation_blocks
        до ровно одной плитки. Используется вместе с only_chapter для
        превью отдельного блока на странице наблюдения/адаптации.

    Кэш глав (only_chapter=None, use_cached_chapters=True): вместо полного
    пересчёта делегирует сборку в _build_full_report_cached (см. ниже) —
    главы подключаются готовыми PDF через \\includepdf, если кэш валиден
    (backend/services/chapter_pdf_cache.py).
    """
    from datetime import datetime as _dt
    from backend.services.daily_report_service import (
        _ensure_dirs, _get_latex_env, _compile_latex, _tex_escape,
    )
    from backend.services.adaptation_report_service import KUNGRAD_OFFSET

    # Неизвестное значение профиля → трактуем как "full" (без исключения).
    if report_profile not in ("full", "brief"):
        report_profile = "full"
    # Неизвестное значение языка → трактуем как "ru" (без исключения).
    if report_lang not in ("ru", "en"):
        report_lang = "ru"

    # Единый источник завершающего текста наблюдения — БД (observation_conclusion).
    # Сохранён на эндпоинте preview_pdf_post; здесь читаем и перекрываем param,
    # чтобы ЛЮБАЯ серверная сборка (кэш/сборный/фон) брала один и тот же текст.
    # Fallback на param — только пока запись в БД ещё не создана.
    _db_en, _db_txt = load_obs_conclusion(db, well_id)
    if _db_txt is not None:
        obs_conclusion_text = _db_txt
    if _db_en is not None:
        obs_conclusion_enabled = _db_en

    # Сборочный путь — ВСЕГДА при only_chapter=None: только он даёт периодам
    # их титульные листы (утверждённый макет). use_cached_chapters теперь
    # означает лишь «можно переиспользовать кэш», а не «другая структура».
    if only_chapter is None:
        return _build_full_report_cached(
            db, well_id,
            obs_from=obs_from, obs_to=obs_to, adapt_from=adapt_from, adapt_to=adapt_to,
            obs_description=obs_description, adapt_description=adapt_description,
            obs_conclusion_enabled=obs_conclusion_enabled,
            obs_conclusion_text=obs_conclusion_text,
            optimal_mode=optimal_mode, optimal_window_days=optimal_window_days,
            optimal_from=optimal_from, optimal_to=optimal_to,
            include_customer_chapter=include_customer_chapter, customer_periods=customer_periods,
            sections=sections, with_charts=with_charts, with_reagent=with_reagent,
            period_report_ids=period_report_ids,
            report_profile=report_profile,
            brief_segments=brief_segments,
            report_lang=report_lang,
            force_rebuild=not use_cached_chapters,
        )

    _ensure_dirs()

    # Подпись параметров для кэша главы (chapter_pdf_cache) — только те поля,
    # что реально влияют на контент. _cache_req приходит непустым, когда этот
    # вызов сделан изнутри _build_full_report_cached (там уже есть готовый
    # req); иначе (обычный клик «превью главы» в мастере) строим его из
    # аргументов этого вызова.
    _req_for_cache = _cache_req or {
        "obs_from": obs_from, "obs_to": obs_to,
        "adapt_from": adapt_from, "adapt_to": adapt_to,
        "obs_description": obs_description, "adapt_description": adapt_description,
        "obs_conclusion_enabled": obs_conclusion_enabled,
        "obs_conclusion_text": obs_conclusion_text,
        "optimal_mode": optimal_mode, "optimal_window_days": optimal_window_days,
        "optimal_from": optimal_from, "optimal_to": optimal_to,
        "with_reagent": with_reagent,
        "customer_periods": customer_periods,
        "report_profile": report_profile,
        "brief_segments": brief_segments,
        "report_lang": report_lang,
    }

    # Список сохранённых отчётов за период для общего документа. Приоритет —
    # period_report_ids (Step 7); иначе единичный period_report_id (Step 8).
    resolved_period_ids = (
        [pid for pid in period_report_ids if pid is not None]
        if period_report_ids
        else ([period_report_id] if period_report_id else [])
    )

    # Эфемерный каталог для PNG главы 2 (плитки заказчика, сравнения,
    # розы). Автоматически удаляется на выходе из with — PNG живут только
    # на время одной сборки PDF и не накапливаются в static/generated/temp.
    # См. TZ §0 п.1: «snapshot — единственное хранимое представление,
    # PNG генерируются on-the-fly per request».
    chapter2_tmp = tempfile.TemporaryDirectory(prefix="adapt_ch2_")
    chapter2_dir = Path(chapter2_tmp.name)

    try:
        data = collect_report_data(
            db, well_id,
            obs_from=obs_from, obs_to=obs_to,
            adapt_from=adapt_from, adapt_to=adapt_to,
            render_charts=with_charts,
            include_reagent_effectiveness=with_reagent,
            obs_description_override=obs_description,
            adapt_description_override=adapt_description,
            optimal_mode=optimal_mode,
            optimal_window_days=optimal_window_days,
            optimal_from=optimal_from,
            optimal_to=optimal_to,
            include_customer_chapter=include_customer_chapter,
            customer_periods=customer_periods,
            # Гейты быстрого превью — пропускают тяжёлые расчёты глав, которые
            # не идут в результирующий PDF.
            fast_chapter_only=only_chapter,
            fast_block_only=(only_block_id is not None),
            chart_dir=chapter2_dir,
            # Все period-блоки (всех отчётов); фильтр/группировка по
            # resolved_period_ids выполняется в _finalize_pdf_response.
            period_report_id=None,
            # Цикл обслуживания: блоки чужих заходов на скважину в отчёт не идут.
            cycle_id=cycle_id,
            report_profile=report_profile,
            brief_segments=brief_segments,
            report_lang=report_lang,
        )
        if not data.get("ok"):
            raise HTTPException(status_code=400, detail=data.get("error"))

        # ─── Plotly → PNG: те же графики, что в HTML ───────────────────
        # Рендерим Plotly-графики через headless-браузер (plotly_png_service).
        # Фолбэк на matplotlib если упало — сборка не должна падать.
        if with_charts:
            try:
                from backend.services import plotly_png_service as _pps
                from backend.routers.customer_daily import _list_blocks_payload
                payload = _list_blocks_payload(db, well_id)
                # Синтетический блок B2 (§3.3): рисуем его графики Plotly в формате
                # observation_analysis (id prev-b2{id}-obs-*), как в §3.4, вместо
                # matplotlib. Добавляем только в payload рендера, не в observation_blocks.
                _b2 = data.get("b2_tile")
                if _b2 and _b2.get("id"):
                    try:
                        from backend.services.block_chart_renderer import build_observation_chart_payload
                        _cp = build_observation_chart_payload(
                            well_id, _b2.get("period_from"), _b2.get("period_to"),
                        )
                        if _cp and _cp.get("dates"):
                            payload.setdefault("blocks", []).append({
                                "id": f"b2{_b2['id']}",
                                "kind": "observation_analysis",
                                "title": "B2",
                                "in_report": True,
                                "params": {"chapter": "observation", "parts": {}},
                                "data_snapshot": {"chart": _cp},
                            })
                    except Exception:
                        log.exception("b2 plotly block build failed")
                # Снимаем графики обеих глав (Адаптация + Наблюдение).
                # При полной сборке only_chapter=None → фильтр по главе отключён,
                # снимаются все блоки нужных видов (block_id уникальны, коллизий нет).
                # При изоляции главы only_chapter ограничивает выборку.
                # ВАЖНО: блоки главы «Заказчик» хранят params.chapter='customer',
                # а section-key only_chapter='customer_data'. Фильтр захвата в
                # plotly_png_service сравнивает строки строго (ch===CH), поэтому
                # без нормализации роза нестабильности (stability_rose, chapter=
                # 'customer') отсекается и её Plotly-график не попадает в PDF
                # (в HTML он есть — нарушение parity). Приводим к namespace блоков.
                _chart_chapter = "customer" if only_chapter == "customer_data" else only_chapter
                _kinds = list(dict.fromkeys(
                    _pps.ADAPTATION_KINDS + _pps.OBSERVATION_KINDS + _pps.PERIOD_KINDS
                ))
                plotly_charts = _pps.render_chart_pngs(
                    payload, str(chapter2_dir),
                    chapter=_chart_chapter,
                    kinds=_kinds,
                    scale=3,
                    profile=report_profile,
                    lang=report_lang,
                )
                data["plotly_charts"] = plotly_charts
            except Exception:
                log.exception("plotly charts render failed; matplotlib fallback")
                data["plotly_charts"] = {}
        else:
            data["plotly_charts"] = {}

        return _finalize_pdf_response(
            db, data, well_id,
            with_charts=with_charts,
            only_chapter=only_chapter,
            only_block_id=only_block_id,
            sections=sections,
            period_section_no=period_section_no,
            resolved_period_ids=resolved_period_ids,
            period_report_no=period_report_no,
            cache_req=_req_for_cache,
            obs_conclusion_enabled=obs_conclusion_enabled,
            obs_conclusion_text=obs_conclusion_text,
            report_profile=report_profile,
            brief_segments=brief_segments,
            report_lang=report_lang,
        )
    finally:
        # TemporaryDirectory.cleanup() удаляет все PNG главы 2 разом —
        # неважно, успешно ли скомпилировался PDF или была ошибка.
        try:
            chapter2_tmp.cleanup()
        except Exception:
            log.exception("chapter2 temp cleanup failed: %s", chapter2_dir)


# Дефолтный завершающий текст «Наблюдения» (визард, WZ3_DEFAULT_CONCLUSION_TEXT)
# по-английски. Подставляется, только если оператор не менял текст — авторскую
# правку не переводим.
_OBS_CONCLUSION_RU_HEAD = "По результатам этапа наблюдения выполнена комплексная оценка"
_OBS_CONCLUSION_EN = (
    "Based on the results of the observation stage, a comprehensive assessment of the "
    "actual operating regime of the well was carried out. Operating parameters were "
    "recorded and analysed, the specific features of well operation were studied, and "
    "baseline operating indicators were determined and fixed; these are taken as the "
    "initial level for subsequent comparison and an objective assessment of the "
    "effectiveness of the technology at the adaptation stage.\n\n"
    "To proceed to the adaptation stage, a set of measures must be carried out to "
    "implement the technology and enable its subsequent assessment:\n\n"
    "1. Install the SMOD-03.001U system for continuous (on-line) monitoring of wellhead "
    "parameters with recording of tubing and flowline pressure.\n"
    "2. Install a ShU-50-35-550 reagent dosing unit at the wellhead "
    "(TU U 29.5-40846045-002:2018).\n"
    "3. Perform estimation calculations of dosing rates for different types of surfactant "
    "for shock treatment and periodic injection.\n"
    "4. Carry out work to select the most effective type of reagent, determine the optimal "
    "injection frequency and dosing regime that ensure the most stable well operation.\n"
    "5. On completion of the adaptation stage, perform a detailed comparative analysis of "
    "the calculated and actual operating indicators, and assess the technological and "
    "economic effectiveness of the technology.\n"
    "6. Based on the results obtained, take a decision on the feasibility of further "
    "optimisation of well operation using the technology of regular surfactant injection."
)


def _finalize_pdf_response(
    db, data, well_id: int, *,
    with_charts: bool, only_chapter: str | None,
    only_block_id: int | None, sections: dict | None,
    period_section_no: str | None = None,
    resolved_period_ids: list[int] | None = None,
    period_report_no: int | None = None,
    cache_req: dict | None = None,
    cached_chapter_pdfs: dict | None = None,
    cached_period_pdfs: list | None = None,
    skip_block_formatting: bool = False,
    obs_conclusion_enabled: bool = True,
    obs_conclusion_text: str | None = None,
    report_profile: str = "full",
    brief_segments: bool = True,
    report_lang: str = "ru",
):
    """Финализация PDF после collect_report_data (вынесено из _build_pdf_response
    чтобы избежать вложенного finally с raise HTTPException).

    cached_chapter_pdfs/cached_period_pdfs — используются ТОЛЬКО при сборке
    из кэша (_build_full_report_cached): вместо генерации контента главы
    в .tex подставляется \\includepdf готового PDF. skip_block_formatting
    пропускает форматирование observation/adaptation/period/works блоков —
    их содержимое всё равно не используется (идёт из кэш-PDF).
    """
    cached_chapter_pdfs = cached_chapter_pdfs or {}
    cached_period_pdfs = cached_period_pdfs or []
    from datetime import datetime as _dt
    from backend.services.daily_report_service import (
        _get_latex_env, _compile_latex, _tex_escape,
    )
    from backend.services.adaptation_report_service import KUNGRAD_OFFSET

    observation = _add_formatted_fields(dict(data["observation"]))
    adaptation = _add_formatted_fields(dict(data["adaptation"]))
    comparison = _format_comparison(data["comparison"])

    optimal_regime = None
    comparison_optimal = None
    if data.get("optimal_regime"):
        optimal_regime = _add_formatted_fields(dict(data["optimal_regime"]))
    if data.get("comparison_optimal"):
        comparison_optimal = _format_comparison(data["comparison_optimal"])

    well_ctx = dict(data["well"])
    well_ctx["name"] = _tex_escape(well_ctx.get("name") or "")
    well_ctx["horizon"] = _tex_escape(str(well_ctx.get("horizon") or "---"))
    well_ctx["choke_mm"] = _fmt_num(well_ctx.get("choke_mm"), 1)

    # Сравнение этапа наблюдения с baseline (для §3) — экранируем имя
    obs_vs_baseline = data.get("obs_vs_baseline")
    if obs_vs_baseline:
        bl = obs_vs_baseline.get("baseline") or {}
        if bl.get("name"):
            bl["name"] = _tex_escape(str(bl["name"]))
        cust = obs_vs_baseline.get("customer") or {}
        if cust.get("baseline_name"):
            cust["baseline_name"] = _tex_escape(str(cust["baseline_name"]))

    # Глава «Анализ исходных данных»
    customer_chapter = data.get("customer_chapter")
    if customer_chapter:
        for p in customer_chapter.get("periods", []):
            if p.get("description"):
                p["description_tex"] = _tex_escape(p["description"])
            else:
                p["description_tex"] = None

            # Динамические тексты (период-сводка, помесячные описания,
            # подписи графиков) формируются Python-кодом и могут содержать
            # %, _, & — экранируем для LaTeX (xelatex).
            if p.get("period_summary"):
                p["period_summary"] = _tex_escape(p["period_summary"])
            for d in (p.get("month_descriptions") or []):
                if d.get("label"):
                    d["label"] = _tex_escape(d["label"])
                if d.get("text"):
                    d["text"] = _tex_escape(d["text"])
            # Помесячные блоки UzKor+UniTool (для §«Развёрнутое описание»).
            # Структура: [{label, uzkor:{text}, unitool:{available, days, lines, compat_text}}].
            for mb in (p.get("month_descriptions_blocks") or []):
                if mb.get("label"):
                    mb["label"] = _tex_escape(mb["label"])
                uz = mb.get("uzkor") or {}
                if uz.get("text"):
                    uz["text"] = _tex_escape(uz["text"])
                ut = mb.get("unitool") or {}
                if ut:
                    ut["lines"] = [_tex_escape(s) for s in (ut.get("lines") or [])]
                    if ut.get("compat_text"):
                        ut["compat_text"] = _tex_escape(ut["compat_text"])
            caps = p.get("chart_captions") or {}
            for _k, _v in list(caps.items()):
                if _v:
                    caps[_k] = _tex_escape(_v)
            # chart_grid_rows: [[{key, path, label, caption}, ...], ...].
            # Эскейпим caption отдельно (label — статический ru-текст без спецсимволов).
            for _row in (p.get("chart_grid_rows") or []):
                for _ch in _row:
                    if _ch.get("caption"):
                        _ch["caption"] = _tex_escape(_ch["caption"])

    # Прикреплённые блоки для §3 (наблюдение) и §4 (адаптация)
    from backend.services.adaptation_report_service import (
        _format_observation_block, _format_adaptation_block, _format_period_block,
        _format_segment_analysis_for_observation,
        _format_segment_comparison_for_observation,
        _format_works_block,
    )

    obs_blocks_raw = data.get("observation_blocks") or []
    adapt_blocks_raw = data.get("adaptation_blocks") or []
    period_blocks_raw = data.get("period_blocks") or []
    works_blocks_raw = data.get("works_blocks") or []

    # Превью одного блока: фильтруем до ровно одного по customer_report_block.id.
    # only_block_id может ссылаться как на observation_, так и на adaptation_-блок.
    if only_block_id is not None:
        obs_blocks_raw = [
            b for b in obs_blocks_raw if b.get("block_id") == only_block_id
        ]
        adapt_blocks_raw = [
            b for b in adapt_blocks_raw if b.get("block_id") == only_block_id
        ]
        period_blocks_raw = [
            b for b in period_blocks_raw if b.get("block_id") == only_block_id
        ]
        works_blocks_raw = [
            b for b in works_blocks_raw if b.get("block_id") == only_block_id
        ]

    # B2-блоки (is_b2=true) исключаем из §3.4 — они уже показаны в §3.3 (b2_tile).
    # Исключение 1: превью конкретного блока (only_block_id) — тогда показываем.
    # Исключение 2: если b2_tile=None (baseline не зафиксирован в БД), НЕ фильтруем —
    #               иначе B2-блок не появится нигде (ни в §3.3, ни в §3.4).
    def _is_b2_block(b: dict) -> bool:
        # Для отформатированных блоков is_b2 лежит на верхнем уровне
        if b.get("is_b2"):
            return True
        # Для неформатированных — в data_snapshot
        snap = b.get("data_snapshot") or {}
        return snap.get("is_b2", False)

    # §3.3 B2 ОТКЛЮЧЕНА (в .tex `\BLOCK{ if false }`, как в HTML — отдельной §3.3 нет).
    # Поэтому B2-блоки НЕЛЬЗЯ исключать из §3.4: иначе блок (особенно если он
    # единственный observation_analysis, как у скв.108 #754) выпадает совсем —
    # ни §3.3, ни §3.4. Показываем ВСЕ блоки, включая B2 (B2 = обычный блок §3.4).
    obs_blocks_for_pdf = obs_blocks_raw
    _ = _is_b2_block  # фильтр B2 отключён вместе с §3.3 (оставлен для совместимости)

    # Выбор форматтера по kind блока
    # ВАЖНО: блоки уже отформатированы в collect_report_data (observation_blocks_fmt),
    # поэтому проверяем признак форматированности (наличие *_fmt полей) и НЕ
    # переформатируем — иначе потеряются данные (data_snapshot удалён при форматировании).
    def _format_obs_block(b: dict) -> dict:
        # Признак отформатированного блока: есть *_fmt поля
        if "q_total_avg_fmt" in b or "latex_content" in b:
            return b
        kind = b.get("kind")
        # RFC-блоки наблюдения уже отформатированы _format_observation_rfc_block
        # в collect_report_data (свой набор полей, без q_total_avg_fmt/latex_content).
        if kind in ("observation_baseline", "observation_period", "observation_segment"):
            return b
        if kind == "segment_analysis":
            return _format_segment_analysis_for_observation(b, render_charts=with_charts, report_lang=report_lang)
        if kind == "segment_comparison":
            return _format_segment_comparison_for_observation(b, render_charts=with_charts, report_lang=report_lang)
        return _format_observation_block(b, render_charts=with_charts,
                                        report_lang=report_lang)

    # skip_block_formatting (сборка из кэша глав) — контент этих блоков всё
    # равно не используется в шаблоне (глава подключается готовым \includepdf),
    # поэтому пропускаем самую тяжёлую часть (сегментный анализ/рендер графиков).
    observation_blocks_fmt = (
        [] if skip_block_formatting else
        [_format_obs_block(b) for b in obs_blocks_for_pdf]
    )

    # Блоки уже отформатированы в collect_report_data (adaptation_blocks_fmt) —
    # проверяем по наличию "intro_text" на верхнем уровне (признак форматированного блока).
    # НЕ переформатируем, иначе потеряется обогащённый intro_text из data_snapshot.
    def _maybe_format_adapt_block(b: dict) -> dict:
        if "intro_text" in b or "has_data" in b:
            # Уже отформатирован — используем как есть
            return b
        return _format_adaptation_block(b, render_charts=with_charts, db=db)

    adaptation_blocks_fmt = (
        [] if skip_block_formatting else
        [_maybe_format_adapt_block(b) for b in adapt_blocks_raw]
    )

    # Блоки главы «Отчёт за период» — уже отформатированы в collect_report_data
    # (period_blocks_fmt). Тот же признак форматированности (intro_text/has_data),
    # что и для адаптации — НЕ переформатируем, иначе сотрётся data_snapshot.
    def _maybe_format_period_block(b: dict) -> dict:
        # Признак «уже отформатирован»: intro_text/has_data ЛИБО latex_content
        # (segment_analysis/segment_comparison/pressure_spectrum форматируются в
        # latex_content без has_data). Без latex_content такие блоки ПЕРЕформатировались
        # с пустым data_snapshot → пустой контент + терялся period_report_id → выпадали
        # из отчёта. Синхронно с _format_obs_block (там latex_content уже учтён).
        if "intro_text" in b or "has_data" in b or "latex_content" in b:
            return b
        return _format_period_block(b, render_charts=with_charts, db=db)

    period_blocks_fmt = (
        [] if skip_block_formatting else
        [_maybe_format_period_block(b) for b in period_blocks_raw]
    )

    # Блоки главы «Стабильность в период работ» — уже отформатированы в collect_report_data.
    # Признак форматированности: наличие "metric_rows" (уникальное поле _format_works_block).
    def _maybe_format_works_block(b: dict) -> dict:
        if "metric_rows" in b:
            return b
        return _format_works_block(b)

    works_blocks_fmt = (
        [] if skip_block_formatting else
        [_maybe_format_works_block(b) for b in works_blocks_raw]
    )

    # Заголовки блоков хранятся в БД/снапшоте по-русски. Для EN-версии переводим
    # их здесь — единственная точка, где собраны все списки блоков.
    # report_lang='ru' → title_en возвращает оригинал, русская версия не меняется.
    if report_lang == "en":
        from backend.i18n.report_strings import title_en
        for _lst in (observation_blocks_fmt, adaptation_blocks_fmt,
                     period_blocks_fmt, works_blocks_fmt):
            for _b in _lst:
                if isinstance(_b, dict) and _b.get("title"):
                    _b["title"] = title_en(_b["title"], "en")

    # ─── Общий отчёт: группировка period-блоков по сохранённым отчётам ───
    # periods_list — несколько отчётов за период подряд (хронологически по
    # period_start). Каждый период рендерится тем же partial, что §4.7.
    _resolved_pids = resolved_period_ids or []
    periods_list: list[dict] = []
    if _resolved_pids:
        from backend.models.period_report import PeriodReport
        _pr_rows = {
            pr.id: pr
            for pr in db.query(PeriodReport)
            .filter(PeriodReport.id.in_(_resolved_pids))
            .all()
        }
        _by_pid: dict = {}
        for _b in period_blocks_fmt:
            _by_pid.setdefault(_b.get("period_report_id"), []).append(_b)
        _ordered = sorted(
            [pid for pid in _resolved_pids if pid in _pr_rows],
            key=lambda i: _pr_rows[i].period_start,
        )
        for _pid in _ordered:
            _pr = _pr_rows[_pid]
            # Поблочные галочки: блок исключается явной False в sections
            # (ключ period_block_{block_id}); по умолчанию включён.
            _blocks = [
                bl for bl in _by_pid.get(_pid, [])
                if (sections or {}).get(f"period_block_{bl.get('block_id')}", True) is not False
            ]
            periods_list.append({
                "id": _pid,
                "title": _tex_escape(_pr.title or f"Период {_pid}"),
                "period_start": _pr.period_start.strftime("%d.%m.%Y"),
                "period_end": _pr.period_end.strftime("%d.%m.%Y"),
                "blocks": _blocks,
            })

    # is_full_report — общий документ (only_chapter=None); иначе превью одной главы.
    is_full_report = only_chapter is None

    _inc = _normalize_sections(
        {**(sections or {}),
         **({"only_attached_blocks": True} if only_block_id is not None else {})},
        only_chapter=only_chapter,
    )
    # Сквозная нумерация: период-отчёты — самостоятельные документы (без номера
    # раздела в мастере), «Графики этапов» убраны из сборки (артефакт) →
    # «Сравнительный анализ» всегда §5. Константа важна и для кэша глав:
    # номер запекается в PDF главы при её изолированной сборке.
    sec = {
        "periods": "5",
        "charts_compare": "5",
        "comparison": "5",
    }

    now_kungrad = _dt.utcnow() + KUNGRAD_OFFSET

    # ── Титул главы «Периоды»: УТВЕРЖДАЮ + печать/подпись + заголовок «ОПТИМИЗАЦИЯ» ──
    # Только для превью главы period (only_chapter='period'); адаптацию/полный отчёт не трогаем.
    from backend.settings import settings as _settings
    is_period_report = (only_chapter == "period")
    # Метка периода для колонтитула: «Июнь 2026» если период внутри одного
    # месяца, иначе «Июнь–Июль 2026». Даты в periods_list — строки %d.%m.%Y.
    _RU_MONTHS_NOM = (
        "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
        "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
    )

    def _period_month_label(start: str, end: str) -> str:
        try:
            d1 = _dt.strptime(start, "%d.%m.%Y")
            d2 = _dt.strptime(end, "%d.%m.%Y")
        except Exception:
            return ""
        if (d1.year, d1.month) == (d2.year, d2.month):
            return f"{_RU_MONTHS_NOM[d1.month - 1]} {d1.year}"
        return f"{_RU_MONTHS_NOM[d1.month - 1]}–{_RU_MONTHS_NOM[d2.month - 1]} {d2.year}"

    period_label = ""
    cover = None
    if is_period_report:
        _img = Path(__file__).resolve().parent.parent / "static" / "img"
        _p0 = periods_list[0] if periods_list else {}
        period_label = _period_month_label(
            _p0.get("period_start") or "", _p0.get("period_end") or "",
        )
        # Название месяца в колонтитуле/титуле — на языке отчёта.
        if report_lang == "en" and period_label:
            from backend.i18n.report_strings import month_en as _month_en
            period_label = _month_en(period_label)
        # Подписант и месторождение — двуязычные поля настроек. Пустое EN-значение
        # → русское (см. settings.REPORT_*_EN).
        def _cov(ru_attr: str, en_attr: str) -> str:
            ru = getattr(_settings, ru_attr, "") or ""
            if report_lang != "en":
                return ru
            return (getattr(_settings, en_attr, "") or "").strip() or ru
        _field = _cov("REPORT_FIELD_NAME", "REPORT_FIELD_NAME_EN")
        _pend = _p0.get("period_end") or ""
        cover = {
            "field": _tex_escape(_field),
            "field_upper": _tex_escape(_field.upper()),
            "signatory_name": _tex_escape(
                _cov("REPORT_SIGNATORY_NAME", "REPORT_SIGNATORY_NAME_EN")),
            "signatory_title": _tex_escape(
                _cov("REPORT_SIGNATORY_TITLE", "REPORT_SIGNATORY_TITLE_EN")),
            "period_start": _p0.get("period_start") or "",
            "period_end": _pend,
            "year": _pend[-4:] if len(_pend) >= 4 else now_kungrad.strftime("%Y"),
            "seal_path": str(_img / "unitool_seal.png"),
            "sign_path": str(_img / "verba_signature.png"),
            # Порядковый номер отчёта («Отчёт №N») — проставляется только когда
            # этот период собирается как часть общего документа (см.
            # _build_full_report_cached); для обычного превью (Шаг 8) — None.
            "report_no": period_report_no,
        }

    context = {
        "doc_number": f"PREVIEW-{well_id}",
        "is_period_report": is_period_report,
        "period_label": period_label,
        "cover": cover,
        "generated_at": now_kungrad.strftime("%d.%m.%Y %H:%M"),
        "well": well_ctx,
        "work_start_date": None,
        "equipment_acts": [],
        "observation": observation,
        "adaptation": adaptation,
        "optimal_regime": optimal_regime,
        "comparison": comparison,
        "comparison_optimal": comparison_optimal,
        "adapt_vs_baseline": data.get("adapt_vs_baseline"),
        "obs_vs_baseline": data.get("obs_vs_baseline"),
        "conclusions": [_tex_escape(c) for c in (data.get("conclusions") or [])],
        "warnings": [_tex_escape(w) for w in (data.get("warnings") or [])],
        "customer_chapter": customer_chapter,
        "observation_blocks": observation_blocks_fmt,
        "adaptation_blocks": adaptation_blocks_fmt,
        "period_blocks": period_blocks_fmt,
        "works_blocks": works_blocks_fmt,
        # Общий отчёт: список отчётов за период (раздел «Отчёты за периоды»).
        "periods_list": periods_list,
        "is_full_report": is_full_report,
        "sec": sec,
        # Номер раздела «Отчёт за период» (UI Шаг 8); None → .tex дефолт '3'.
        "period_section_no": period_section_no,
        "reagent_effectiveness": data.get("reagent_effectiveness"),
        # Плитки утверждённых baseline (для §2 / §3 по ТЗ)
        "b2_tile": data.get("b2_tile"),
        "b1_tile": data.get("b1_tile"),
        # observation_chapter_latex убран — observation-блоки рендерятся через observation_blocks в §3.4
        # Plotly → PNG маппинг {chart_id: abs_png_path}
        "plotly_charts": data.get("plotly_charts") or {},
        "include_sections": _inc,
        "report_profile": report_profile,
        "brief_segments": brief_segments,
        "report_lang": report_lang,
        # only_chapter — гейт заголовка титула (см. .tex): для превью одной
        # главы заголовок скрыт, чтобы при сборке из кэша не дублироваться.
        "only_chapter": only_chapter,
        # Кэш глав (см. chapter_pdf_cache) — {chapter_key: abs_pdf_path} и список
        # период-отчётов, подключаемых через \includepdf. Пусто в обычном режиме.
        "cached_chapter_pdfs": cached_chapter_pdfs,
        "cached_period_pdfs": cached_period_pdfs,
        # Завершающий текст раздела «Наблюдение» — checkbox + textarea из wizard step 3.
        # Многострочный: пустая строка → абзац, одиночный перенос → \\ (иначе
        # пункты «1. 2. 3.» слипаются в один абзац, как было).
        "obs_conclusion_enabled": obs_conclusion_enabled,
        "obs_conclusion_text": _tex_multiline(
            (_OBS_CONCLUSION_EN
             if (report_lang == "en" and (obs_conclusion_text or "").strip()
                 .startswith(_OBS_CONCLUSION_RU_HEAD))
             else (obs_conclusion_text or ""))),
    }

    env = _get_latex_env()
    template = env.get_template("adaptation_report.tex")
    latex_source = template.render(**context)

    # Имя файла различает превью главы / блока / полного отчёта — чтобы
    # параллельные превью не затирали друг друга в TEMP_DIR.
    if only_block_id is not None:
        base_name = f"adaptation_preview_{well_id}_block_{only_block_id}"
    elif only_chapter:
        base_name = f"adaptation_preview_{well_id}_chap_{only_chapter}"
    else:
        base_name = f"adaptation_preview_{well_id}"
    pdf_path = _compile_latex(latex_source, base_name)

    # ── Кэш PDF главы (backend/services/chapter_pdf_cache.py) ──
    # Сборка ОДНОЙ главы (only_chapter задан) и НЕ превью одного блока —
    # сохраняем копию, чтобы финальная сборка могла подключить её через
    # \includepdf вместо пересчёта. Никогда не должно ронять ответ.
    if only_chapter is not None and only_block_id is None:
        try:
            from backend.services import chapter_pdf_cache as _cpc
            if only_chapter == "period" and len(resolved_period_ids or []) == 1:
                _cpc.save_period_pdf(db, well_id, resolved_period_ids[0], pdf_path,
                                     report_no=period_report_no, profile=report_profile,
                                     brief_segments=brief_segments, lang=report_lang)
            elif only_chapter != "period":
                _cpc.save_chapter_pdf(db, well_id, only_chapter, pdf_path, cache_req or {},
                                      profile=report_profile,
                                      brief_segments=brief_segments, lang=report_lang)
        except Exception:
            log.exception("chapter_pdf_cache save failed for well %s chapter %s", well_id, only_chapter)

    # Очистка PNG
    stages_to_clean = [observation, adaptation]
    if optimal_regime:
        stages_to_clean.append(optimal_regime)
    for stage in stages_to_clean:
        for key in (
            "pressure_chart_path", "dp_chart_path",
            "flow_chart_path", "combined_chart_path",
        ):
            p = stage.get(key)
            if p:
                Path(p).unlink(missing_ok=True)
    # PNG карты §1
    map_path = (well_ctx.get("map_chart_path") if isinstance(well_ctx, dict) else None)
    if map_path:
        Path(map_path).unlink(missing_ok=True)
    # PNG главы 2 (плитки заказчика, сравнения, розы) — НЕ чистим вручную:
    # они лежат в эфемерном TemporaryDirectory, который удаляется внешним
    # try/finally в _build_pdf_response.
    # PNG сравнения участков в §4.7 (adaptation_comparison)
    for _ab in adaptation_blocks_fmt:
        _cp = _ab.get("chart_path")
        if _cp:
            Path(_cp).unlink(missing_ok=True)
    # PNG графиков §3.4 (observation_analysis): 3 PNG на каждый блок —
    # давления, ΔP, Q. Рендерятся live через render_baseline_tile_charts.
    # Для segment_analysis — PNG из render_segment_analysis (в _chart_paths).
    for _ob in observation_blocks_fmt:
        for _key in ("chart_pressures", "chart_dp", "chart_flow"):
            _p = _ob.get(_key)
            if _p:
                Path(_p).unlink(missing_ok=True)
        # segment_analysis: cleanup PNG графиков из render_segment_analysis
        for _cp in (_ob.get("_chart_paths") or []):
            if _cp:
                Path(_cp).unlink(missing_ok=True)
    # PNG главы «Отчёт за период»: period_full_analysis (3 PNG давления/ΔP/Q),
    # period_comparison/segment (chart_path), segment_analysis (_chart_paths).
    for _pb in period_blocks_fmt:
        for _key in ("chart_pressures", "chart_dp", "chart_flow", "chart_path"):
            _p = _pb.get(_key)
            if _p:
                Path(_p).unlink(missing_ok=True)
        for _cp in (_pb.get("_chart_paths") or []):
            if _cp:
                Path(_cp).unlink(missing_ok=True)

    response = FileResponse(
        path=str(pdf_path),
        media_type="application/pdf",
        filename=f"adaptation_well_{well_id}.pdf",
    )
    response.headers["Content-Disposition"] = (
        f'inline; filename="adaptation_well_{well_id}.pdf"'
    )
    return response


# ═══════════════════════════════════════════════════════════════════
#  Финальная сборка из кэша глав (ускорение полной сборки PDF)
# ═══════════════════════════════════════════════════════════════════

def _build_full_report_cached(
    db, well_id: int, *,
    obs_from=None, obs_to=None, adapt_from=None, adapt_to=None,
    obs_description=None, adapt_description=None,
    obs_conclusion_enabled: bool = True, obs_conclusion_text=None,
    optimal_mode="auto", optimal_window_days=3,
    optimal_from=None, optimal_to=None,
    include_customer_chapter=False, customer_periods=None,
    sections=None,
    with_charts: bool = True,
    with_reagent: bool = True,
    period_report_ids: list[int] | None = None,
    report_profile: str = "full",
    brief_segments: bool = True,
    report_lang: str = "ru",
    force_rebuild: bool = False,
):
    """Финальная сборка PDF из кэша глав (only_chapter=None).

    force_rebuild=True — пересобрать КАЖДУЮ главу и период заново, но собрать
    документ тем же способом (\\includepdf). Галочка «Использовать сохранённые
    PDF глав» управляет ТОЛЬКО свежестью, а не структурой: раньше при снятой
    галочке сборка уходила на одностраничный inline-путь, и у периодов
    ПРОПАДАЛИ титульные листы (они рисуются только при is_period_report).

    Для каждой из 7 глав группы A (см. chapter_pdf_cache.GROUP_A_CHAPTERS)
    и для каждого period_report_id проверяем валидность кэша; невалидные/
    отсутствующие пересобираем ОДНОЙ главой через уже существующий путь
    _build_pdf_response(only_chapter=...) (который сам кладёт свежий PDF в
    кэш, см. хук в _finalize_pdf_response). После того как всё гарантированно
    свежее — один лёгкий вызов collect_report_data(fast_chapter_only=
    'well_info') за минимальным контекстом (номер документа, шапка) и финальная
    компиляция мастер-документа, где главы/периоды подключены через \\includepdf.
    """
    from backend.services import chapter_pdf_cache as _cpc
    from backend.models.period_report import PeriodReport

    # Подпись параметров для кэша глав — та же логика, что в _build_pdf_response
    # (_req_for_cache): именно эти поля реально влияют на контент главы.
    # Строим здесь заново (а не берём то, что передал бы верхний вызов) —
    # иначе для основного пути (preview_pdf_post → _build_pdf_response с
    # use_cached_chapters=True) подпись всегда была бы пустой.
    _cache_req = {
        "obs_from": obs_from, "obs_to": obs_to,
        "adapt_from": adapt_from, "adapt_to": adapt_to,
        "obs_description": obs_description, "adapt_description": adapt_description,
        # Завершающий текст наблюдения влияет на контент главы observation →
        # входит в подпись кэша, иначе правка текста не сбрасывает кэш главы.
        "obs_conclusion_enabled": obs_conclusion_enabled,
        "obs_conclusion_text": obs_conclusion_text,
        "optimal_mode": optimal_mode, "optimal_window_days": optimal_window_days,
        "optimal_from": optimal_from, "optimal_to": optimal_to,
        "with_reagent": with_reagent,
        "customer_periods": customer_periods,
        "report_profile": report_profile,
        "brief_segments": brief_segments,
        "report_lang": report_lang,
    }
    _inc = _normalize_sections(sections, only_chapter=None)

    chapters_from_cache: list[str] = []
    chapters_rebuilt: list[str] = []
    cached_chapter_pdfs: dict[str, str] = {}

    for _chapter in _cpc.GROUP_A_CHAPTERS:
        if not _inc.get(_chapter, True):
            continue  # глава выключена галочкой — не собираем и не подключаем
        if _chapter == "works":
            # Глава «Работы» состоит только из блоков; без блоков её изолированная
            # сборка даёт пустой документ (xelatex «no pages») — пропускаем целиком,
            # чтобы не плодить ни пустых страниц, ни повторных падений компиляции.
            try:
                if _cpc.max_block_updated_at(db, well_id, "works") is None:
                    continue
            except Exception:
                log.exception("works block check failed for well %s", well_id)
        try:
            valid = (not force_rebuild
                     and _cpc.is_chapter_cache_valid(db, well_id, _chapter, _cache_req,
                                                     profile=report_profile,
                                                     brief_segments=brief_segments,
                                                     lang=report_lang))
        except Exception:
            log.exception("is_chapter_cache_valid failed for well %s chapter %s", well_id, _chapter)
            valid = False
        if not valid:
            try:
                _build_pdf_response(
                    db, well_id,
                    obs_from=obs_from, obs_to=obs_to, adapt_from=adapt_from, adapt_to=adapt_to,
                    obs_description=obs_description, adapt_description=adapt_description,
                    obs_conclusion_enabled=obs_conclusion_enabled,
                    obs_conclusion_text=obs_conclusion_text,
                    optimal_mode=optimal_mode, optimal_window_days=optimal_window_days,
                    optimal_from=optimal_from, optimal_to=optimal_to,
                    include_customer_chapter=include_customer_chapter, customer_periods=customer_periods,
                    sections=sections, with_charts=with_charts, with_reagent=with_reagent,
                    only_chapter=_chapter,
                    use_cached_chapters=False,
                    report_profile=report_profile,
                    brief_segments=brief_segments,
                    report_lang=report_lang,
                    _cache_req=_cache_req,
                )
            except Exception:
                log.exception("Chapter rebuild failed for well %s chapter %s — глава будет пропущена", well_id, _chapter)
            else:
                chapters_rebuilt.append(_chapter)
        else:
            chapters_from_cache.append(_chapter)
        _p = _cpc.get_chapter_pdf_path(well_id, _chapter, profile=report_profile,
                                       brief_segments=brief_segments, lang=report_lang)
        if _p:
            cached_chapter_pdfs[_chapter] = str(_p)

    # ── Период-отчёты: каждый как самостоятельный документ (своя нумерация) ──
    periods_from_cache: list[int] = []
    periods_rebuilt: list[int] = []
    cached_period_pdfs: list[dict] = []
    _resolved_pids = [pid for pid in (period_report_ids or []) if pid is not None]
    if _resolved_pids and _inc.get("period", True):
        _pr_rows = {
            pr.id: pr
            for pr in db.query(PeriodReport).filter(PeriodReport.id.in_(_resolved_pids)).all()
        }
        _ordered = sorted(
            [pid for pid in _resolved_pids if pid in _pr_rows],
            key=lambda i: _pr_rows[i].period_start,
        )
        for _no, _pid in enumerate(_ordered, start=1):
            try:
                valid = (not force_rebuild
                         and _cpc.is_period_cache_valid(db, well_id, _pid, expected_no=_no,
                                                        profile=report_profile,
                                                        brief_segments=brief_segments,
                                                        lang=report_lang))
            except Exception:
                log.exception("is_period_cache_valid failed for well %s report %s", well_id, _pid)
                valid = False
            if not valid:
                try:
                    # obs_from/adapt_from прокидываются, хотя контент периода их
                    # не использует — collect_report_data считает stage_stats
                    # наблюдения/адаптации безусловно (не гейтится fast_chapter_only),
                    # без дат упадёт (см. тот же паттерн в существующем UI-вызове
                    # _wzBuildPdfBody для only_chapter='period').
                    _build_pdf_response(
                        db, well_id,
                        obs_from=obs_from, obs_to=obs_to,
                        adapt_from=adapt_from, adapt_to=adapt_to,
                        only_chapter="period",
                        period_report_ids=[_pid],
                        period_report_no=_no,
                        sections=sections, with_charts=with_charts, with_reagent=with_reagent,
                        use_cached_chapters=False,
                        report_profile=report_profile,
                        brief_segments=brief_segments,
                        report_lang=report_lang,
                        _cache_req={},
                    )
                except Exception:
                    log.exception("Period rebuild failed for well %s report %s — отчёт будет пропущен", well_id, _pid)
                    continue
                else:
                    periods_rebuilt.append(_pid)
            else:
                periods_from_cache.append(_pid)
            _pp = _cpc.get_period_pdf_path(well_id, _pid, profile=report_profile,
                                            brief_segments=brief_segments, lang=report_lang)
            if _pp:
                _pr = _pr_rows[_pid]
                cached_period_pdfs.append({
                    "no": _no,
                    "path": str(_pp),
                    "title": _pr.title or f"Период {_pid}",
                    "period_start": _pr.period_start.strftime("%d.%m.%Y"),
                    "period_end": _pr.period_end.strftime("%d.%m.%Y"),
                })

    # ── Мастер-документ: минимальный контекст (well_info-гейт уже существующий,
    # он же выключает reagent effectiveness/customer chapter/Plotly для других глав) ──
    chapter2_tmp = tempfile.TemporaryDirectory(prefix="adapt_master_")
    chapter2_dir = Path(chapter2_tmp.name)
    try:
        data = collect_report_data(
            db, well_id,
            obs_from=obs_from, obs_to=obs_to,
            adapt_from=adapt_from, adapt_to=adapt_to,
            render_charts=False,
            include_reagent_effectiveness=False,
            obs_description_override=obs_description,
            adapt_description_override=adapt_description,
            optimal_mode=optimal_mode,
            optimal_window_days=optimal_window_days,
            optimal_from=optimal_from,
            optimal_to=optimal_to,
            fast_chapter_only="well_info",
            chart_dir=chapter2_dir,
        )
        if not data.get("ok"):
            raise HTTPException(status_code=400, detail=data.get("error"))
        data["plotly_charts"] = {}

        response = _finalize_pdf_response(
            db, data, well_id,
            with_charts=False,
            only_chapter=None,
            only_block_id=None,
            sections=sections,
            resolved_period_ids=[],
            cached_chapter_pdfs=cached_chapter_pdfs,
            cached_period_pdfs=cached_period_pdfs,
            skip_block_formatting=True,
            report_profile=report_profile,
            brief_segments=brief_segments,
            report_lang=report_lang,
        )
    finally:
        try:
            chapter2_tmp.cleanup()
        except Exception:
            log.exception("master temp cleanup failed: %s", chapter2_dir)

    response.headers["X-Chapters-Cache"] = ",".join(chapters_from_cache)
    response.headers["X-Chapters-Rebuilt"] = ",".join(chapters_rebuilt)
    response.headers["X-Periods-Cache"] = ",".join(str(p) for p in periods_from_cache)
    response.headers["X-Periods-Rebuilt"] = ",".join(str(p) for p in periods_rebuilt)
    return response


@router.get("/preview-pdf")
def preview_pdf_get(
    well_id: int = Query(...),
    obs_from: datetime | None = Query(None),
    obs_to: datetime | None = Query(None),
    adapt_from: datetime | None = Query(None),
    adapt_to: datetime | None = Query(None),
    obs_description: str | None = Query(None),
    adapt_description: str | None = Query(None),
    optimal_mode: str = Query("auto"),
    optimal_window_days: int = Query(3),
    optimal_from: datetime | None = Query(None),
    optimal_to: datetime | None = Query(None),
    db: Session = Depends(get_db),
):
    """GET-вариант preview-PDF (без главы заказчика)."""
    return _build_pdf_response(
        db, well_id,
        obs_from=obs_from, obs_to=obs_to,
        adapt_from=adapt_from, adapt_to=adapt_to,
        obs_description=obs_description, adapt_description=adapt_description,
        optimal_mode=optimal_mode, optimal_window_days=optimal_window_days,
        optimal_from=optimal_from, optimal_to=optimal_to,
    )


def _chapter_html_pdf_response(db: Session, well_id: int, chapter: str):
    """A1: PDF главы = печать того же HTML (renderChapter из снапшота).

    Единый источник: PDF ≡ HTML по построению (headless Chromium → page.pdf()).
    Минует LaTeX. Графики — тот же Plotly, что в HTML.
    """
    from backend.services import plotly_png_service as _pps
    from backend.routers.customer_daily import _list_blocks_payload
    from backend.models import Well

    payload = _list_blocks_payload(db, well_id)
    well = db.get(Well, well_id)
    num = getattr(well, "number", None) or well_id
    titles = {"adaptation": f"Отчёт об адаптации — скв. №{num}"}
    tmp = tempfile.mkdtemp(prefix="chapter_pdf_")
    pdf_path = Path(tmp) / f"{chapter}_well_{well_id}.pdf"
    _pps.render_chapter_pdf(
        payload, str(pdf_path), chapter=chapter,
        kinds=_pps.ADAPTATION_KINDS,
        title=titles.get(chapter, "Глава"),
    )
    resp = FileResponse(
        path=str(pdf_path), media_type="application/pdf",
        filename=f"{chapter}_well_{well_id}.pdf",
    )
    resp.headers["Content-Disposition"] = (
        f'inline; filename="{chapter}_well_{well_id}.pdf"'
    )
    return resp


@router.post("/preview-pdf")
def preview_pdf_post(
    req: CustomDatesRequest,
    db: Session = Depends(get_db),
):
    """POST-вариант preview-PDF (с поддержкой главы «Анализ исходных данных»).

    Deliverable = редактируемый .tex + PDF (LaTeX-генератор из снапшота).
    HTML→PDF (_chapter_html_pdf_response) доступен как быстрый парность-preview,
    но НЕ деливерабл (не даёт editable .tex). По требованию пользователя (A)
    кнопка использует LaTeX-путь.
    """
    # Persist завершающего текста наблюдения → БД (единый источник). Дальше
    # _build_pdf_response читает его из БД, поэтому кэш/сборный/фон видят один текст.
    if req.obs_conclusion_text is not None:
        try:
            save_obs_conclusion(db, req.well_id,
                                req.obs_conclusion_enabled, req.obs_conclusion_text)
        except Exception:
            log.exception("save_obs_conclusion failed for well %s", req.well_id)
    return _build_pdf_response(
        db, req.well_id,
        obs_from=req.obs_from, obs_to=req.obs_to,
        adapt_from=req.adapt_from, adapt_to=req.adapt_to,
        obs_description=req.obs_description,
        adapt_description=req.adapt_description,
        obs_conclusion_enabled=req.obs_conclusion_enabled,
        obs_conclusion_text=req.obs_conclusion_text,
        optimal_mode=req.optimal_mode,
        optimal_window_days=req.optimal_window_days,
        optimal_from=req.optimal_from,
        optimal_to=req.optimal_to,
        include_customer_chapter=req.include_customer_chapter,
        customer_periods=req.customer_periods,
        sections=req.sections,
        with_charts=req.with_charts,
        with_reagent=req.with_reagent,
        only_chapter=req.only_chapter,
        only_block_id=req.only_block_id,
        period_section_no=req.period_section_no,
        period_report_id=req.period_report_id,
        period_report_ids=req.period_report_ids,
        cycle_id=req.cycle_id,
        use_cached_chapters=req.use_cached_chapters,
        report_profile=req.report_profile,
        brief_segments=req.brief_segments,
        report_lang=req.report_lang,
        period_report_no=req.period_report_no,
    )


# ═══════════════════════════════════════════════════════════════════
#  HTML Preview
# ═══════════════════════════════════════════════════════════════════

@router.post("/preview-html", response_class=HTMLResponse)
def preview_html_post(
    request: Request,
    req: CustomDatesRequest,
    db: Session = Depends(get_db),
):
    """POST-вариант preview-HTML — отчёт в виде HTML-страницы для печати."""
    return _build_html_response(
        request, db, req.well_id,
        obs_from=req.obs_from, obs_to=req.obs_to,
        adapt_from=req.adapt_from, adapt_to=req.adapt_to,
        obs_description=req.obs_description,
        adapt_description=req.adapt_description,
        optimal_mode=req.optimal_mode,
        optimal_window_days=req.optimal_window_days,
        optimal_from=req.optimal_from,
        optimal_to=req.optimal_to,
        include_customer_chapter=req.include_customer_chapter,
        customer_periods=req.customer_periods,
        sections=req.sections,
        with_charts=req.with_charts,
        with_reagent=req.with_reagent,
        report_profile=req.report_profile,
        brief_segments=req.brief_segments,
        report_lang=req.report_lang,
    )


def _build_html_response(
    request: Request,
    db, well_id: int, *,
    obs_from=None, obs_to=None, adapt_from=None, adapt_to=None,
    obs_description=None, adapt_description=None,
    optimal_mode="auto", optimal_window_days=3,
    optimal_from=None, optimal_to=None,
    include_customer_chapter=False, customer_periods=None,
    sections=None,
    with_charts: bool = True,
    with_reagent: bool = True,
    report_profile: str = "full",
    brief_segments: bool = True,
    report_lang: str = "ru",
):
    """Генерация HTML-отчёта для предпросмотра/печати."""
    from datetime import datetime as _dt
    from backend.services.adaptation_report_service import KUNGRAD_OFFSET

    # Собираем данные так же, как для PDF
    chapter2_tmp = tempfile.TemporaryDirectory(prefix="adapt_html_ch2_")
    chapter2_dir = Path(chapter2_tmp.name)

    try:
        data = collect_report_data(
            db, well_id,
            obs_from=obs_from, obs_to=obs_to,
            adapt_from=adapt_from, adapt_to=adapt_to,
            render_charts=with_charts,
            include_reagent_effectiveness=with_reagent,
            obs_description_override=obs_description,
            adapt_description_override=adapt_description,
            optimal_mode=optimal_mode,
            optimal_window_days=optimal_window_days,
            optimal_from=optimal_from,
            optimal_to=optimal_to,
            include_customer_chapter=include_customer_chapter,
            customer_periods=customer_periods,
            chart_dir=chapter2_dir,
        )
        if not data.get("ok"):
            raise HTTPException(status_code=400, detail=data.get("error"))

        # Форматируем данные для шаблона
        observation = _add_formatted_fields(dict(data["observation"]))
        adaptation = _add_formatted_fields(dict(data["adaptation"]))
        comparison = _format_comparison(data["comparison"])

        optimal_regime = None
        if data.get("optimal_regime"):
            optimal_regime = _add_formatted_fields(dict(data["optimal_regime"]))

        well_ctx = dict(data["well"])
        well_ctx["choke_mm"] = _fmt_num(well_ctx.get("choke_mm"), 1)

        # Собираем include_sections из переданных sections
        include_sections = _normalize_sections(sections)

        # Номер документа и время генерации
        now = _dt.utcnow() + KUNGRAD_OFFSET
        doc_number = now.strftime("%Y%m%d-%H%M%S")
        generated_at = now.strftime("%d.%m.%Y %H:%M")

        # Рендерим HTML
        return templates.TemplateResponse(
            "adaptation_report_preview.html",
            {
                "request": request,
                "well": well_ctx,
                "observation": observation,
                "adaptation": adaptation,
                "comparison": comparison,
                "optimal_regime": optimal_regime,
                "customer_chapter": data.get("customer_chapter"),
                "comparison_charts": data.get("comparison_charts"),
                "warnings": data.get("warnings", []),
                "conclusions": data.get("conclusions", []),
                "include_sections": include_sections,
                "report_profile": report_profile,
                "brief_segments": brief_segments,
                "report_lang": report_lang,
                "doc_number": doc_number,
                "generated_at": generated_at,
            },
        )
    finally:
        try:
            chapter2_tmp.cleanup()
        except Exception:
            log.exception("chapter2 temp cleanup failed: %s", chapter2_dir)


@router.get("/validate")
def validate_well_stages(
    well_id: int = Query(...),
    db: Session = Depends(get_db),
):
    """Быстрая проверка этапов."""
    v = validate_stages(db, well_id)
    return {
        "ok": v.ok,
        "error": v.error,
        "warnings": v.warnings,
        "obs_from": v.obs_from.isoformat() if v.obs_from else None,
        "obs_to": v.obs_to.isoformat() if v.obs_to else None,
        "adapt_from": v.adapt_from.isoformat() if v.adapt_from else None,
        "adapt_to": v.adapt_to.isoformat() if v.adapt_to else None,
        "obs_note": v.obs_note,
        "adapt_note": v.adapt_note,
    }


# ═══════════════════════════════════════════════════════════════════
#  HTML-страница
# ═══════════════════════════════════════════════════════════════════

@pages_router.get("/adaptation-report", response_class=HTMLResponse)
def adaptation_report_page(
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """Страница настройки и просмотра отчёта об адаптации (старая версия)."""
    return templates.TemplateResponse(
        "adaptation_report.html",
        {
            "request": request,
            "current_user": current_user,
            "is_admin": request.session.get("is_admin", False),
        },
    )


@pages_router.get("/adaptation-report/wizard", response_class=HTMLResponse)
def adaptation_wizard_page(
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """Новый мастер сборки отчёта (параллельный flow, не трогает старую страницу)."""
    return templates.TemplateResponse(
        "adaptation_wizard.html",
        {
            "request": request,
            "current_user": current_user,
            "is_admin": request.session.get("is_admin", False),
        },
    )
