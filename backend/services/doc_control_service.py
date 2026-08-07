"""Сервис «Контроль полноты документации» (/doc-control).

Помесячный чек-лист требуемых документов по скважинам и этапам (WellStatus):
  * Наблюдение — записи установки оборудования, акты установки (дата акта =
    дате установки, день-в-день), акт приёма скважины (дата = началу этапа),
    блоки «Наблюдение» в отчёте, базовые метрики из снапшота.
  * Адаптация  — план работ, вердикт эффективности (переиспользуется
    `_eff_compute_verdict` из adaptation_report_service — логику НЕ дублировать),
    отчёт периода (нет / draft / approved), базовые метрики из снапшота.
  * Оптимизация — строка work_group='optimization' в финансовом акте месяца.

Суммы к оплате НЕ пересчитываются здесь: если финансовый акт за месяц создан —
берутся его DocumentItem; иначе «ожидаемые» из того же `_build_rows`
(financial_act.py), с пометкой источника. Всё only-read, чистая функция
`compute_checklist(db, year, month)` — задел под персистентность (ТЗ, Вариант A).

ТЗ: docs/tz/TZ_doc_control.md.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session

from backend.documents.models import Document, DocumentItem, DocumentType
from backend.documents.services.financial_act import (
    _build_rows, get_well_catalog, _last_status_day, _load_transition_starts,
)
from backend.models.customer_report_block import CustomerReportBlock
from backend.models.equipment import EquipmentInstallation
from backend.models.period_report import PeriodReport
from backend.models.well_status import WellStatus
from backend.models.wells import Well

# Этапы, участвующие в контроле (текст статуса — как в БД)
STAGES = ("Наблюдение", "Адаптация", "Оптимизация")

# Состояния чек-пункта
OK, WARN, MISS, NA = "ok", "warn", "missing", "na"

# Быстрые переходы для заполнения пробелов (§7.4 ТЗ; well-предзаполнение
# поддержано только у equipment/new и well-handover/new)
def _fix_urls(well_id: int) -> dict:
    return {
        "equip": f"/documents/equipment/new?well_id={well_id}&kind=install",
        "acceptance": f"/documents/well-handover/new?well_id={well_id}&kind=well_acceptance",
        "work_plan": "/documents/work-plans",
        "report": "/adaptation-report/wizard",
        "fin_act": "/documents/financial-acts",
    }


def _check(check_id: str, label: str, state: str, detail: str = "",
           fix_url: str | None = None, extra: dict | None = None) -> dict:
    c = {"id": check_id, "label": label, "state": state, "detail": detail,
         "fix_url": fix_url if state in (WARN, MISS) else None}
    if extra:
        c.update(extra)
    return c


def _fmt_d(d: date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def _num(v):
    """Decimal/строка → float для JSON (None — как есть)."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ─────────────────────── метрики из снапшота ───────────────────────

_METRIC_ALIASES = [
    ("q_avg", "Q ср., тыс.м³/сут", ("q_total_avg", "flow_avg")),
    ("q_median", "Q медиана, тыс.м³/сут", ("q_total_median", "flow_median")),
    ("dp_avg", "ΔP ср., кгс/см²", ("dp_avg",)),
    ("dp_median", "ΔP медиана, кгс/см²", ("dp_median",)),
    ("utilization_pct", "Рабочее время, %", ("utilization_pct",)),
    ("working_hours", "Наработка, ч", ("working_hours",)),
]


def _metrics_from_snapshot(snap: dict | None, as_of) -> dict | None:
    """Минимальный набор метрик (ТЗ §4) из замороженного снапшота блока."""
    if not snap:
        return None
    items = []
    for key, label, aliases in _METRIC_ALIASES:
        val = next((snap.get(a) for a in aliases if snap.get(a) is not None), None)
        if val is not None:
            items.append({"key": key, "label": label, "value": _num(val)})
    if not items:
        return None
    return {"items": items,
            "as_of": as_of.strftime("%d.%m.%Y") if as_of else None}


def _params_period_overlaps(params: dict | None, s: date, e: date) -> bool:
    """Пересечение params.date_from/date_to (ISO-строки) с [s, e]."""
    p = params or {}
    d_from, d_to = str(p.get("date_from") or ""), str(p.get("date_to") or "")
    if not d_from or not d_to:
        return False
    return d_from[:10] <= e.isoformat() and d_to[:10] >= s.isoformat()


# ─────────────────────── чек-листы по этапам ───────────────────────

def _observation_checks(db: Session, st: WellStatus, fix: dict) -> tuple[list, dict | None]:
    s, e = st.dt_start.date(), (st.dt_end.date() if st.dt_end else date.today())
    checks: list[dict] = []

    # 1-3. Установки оборудования и их акты
    installs = (
        db.query(EquipmentInstallation, Document)
        .outerjoin(Document, sa.and_(Document.id == EquipmentInstallation.document_id,
                                     Document.deleted_at.is_(None)))
        .filter(EquipmentInstallation.well_id == st.well_id)
        .filter(sa.func.date(EquipmentInstallation.installed_at) >= s)
        .filter(sa.func.date(EquipmentInstallation.installed_at) <= e)
        .order_by(EquipmentInstallation.installed_at)
        .all()
    )
    if not installs:
        checks.append(_check("equip_installed", "Установка оборудования зафиксирована",
                             MISS, "записей установки в период этапа нет", fix["equip"]))
        checks.append(_check("equip_acts", "Акты установки оборудования", NA))
        checks.append(_check("equip_act_dates", "Дата акта = дате установки", NA))
    else:
        checks.append(_check("equip_installed", "Установка оборудования зафиксирована",
                             OK, f"установок: {len(installs)}"))
        without_act = [inst for inst, doc in installs if doc is None]
        if without_act:
            days = ", ".join(_fmt_d(inst.installed_at.date()) for inst in without_act)
            checks.append(_check("equip_acts", "Акты установки оборудования", MISS,
                                 f"без акта {len(without_act)} из {len(installs)} (установки: {days})",
                                 fix["equip"]))
        else:
            checks.append(_check("equip_acts", "Акты установки оборудования",
                                 OK, f"актов: {len(installs)}"))
        mismatches = []
        with_act = [(inst, doc) for inst, doc in installs if doc is not None]
        for inst, doc in with_act:
            act_date = str((doc.meta or {}).get("act_date") or "")[:10]
            if act_date != inst.installed_at.date().isoformat():
                mismatches.append(
                    f"акт {doc.doc_number}: {act_date or '—'} ≠ установка "
                    f"{_fmt_d(inst.installed_at.date())}")
        if not with_act:
            checks.append(_check("equip_act_dates", "Дата акта = дате установки", NA))
        elif mismatches:
            checks.append(_check("equip_act_dates", "Дата акта = дате установки",
                                 WARN, "; ".join(mismatches), fix["equip"]))
        else:
            checks.append(_check("equip_act_dates", "Дата акта = дате установки", OK))

    # 4-5. Акт приёма скважины (приоритет — meta.well_status_id, иначе ближайший по дате)
    acc_docs = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code.in_(("well_acceptance", "well_stage_accept")))
        .filter(Document.well_id == st.well_id, Document.deleted_at.is_(None))
        .all()
    )
    acc = next((d for d in acc_docs
                if (d.meta or {}).get("well_status_id") == st.id), None)
    if acc is None and acc_docs:
        def _dist(d):
            ad = str((d.meta or {}).get("act_date") or "")[:10]
            try:
                return abs((date.fromisoformat(ad) - s).days)
            except ValueError:
                return 10 ** 6
        acc = min(acc_docs, key=_dist)
    if acc is None:
        checks.append(_check("acceptance_act", "Акт приёма скважины", MISS,
                             "акт приёма не найден", fix["acceptance"]))
        checks.append(_check("acceptance_date", "Дата акта приёма = началу этапа", NA))
    else:
        checks.append(_check("acceptance_act", "Акт приёма скважины", OK, acc.doc_number or ""))
        act_date = str((acc.meta or {}).get("act_date") or "")[:10]
        if act_date == s.isoformat():
            checks.append(_check("acceptance_date", "Дата акта приёма = началу этапа", OK))
        else:
            checks.append(_check("acceptance_date", "Дата акта приёма = началу этапа", WARN,
                                 f"акт: {act_date or '—'} ≠ начало этапа {_fmt_d(s)}",
                                 fix["acceptance"]))

    # 6. Блоки «Наблюдение» в отчёте
    blocks = (
        db.query(CustomerReportBlock)
        .filter(CustomerReportBlock.well_id == st.well_id,
                CustomerReportBlock.kind.in_(("observation_analysis", "segment_comparison")),
                CustomerReportBlock.in_report.is_(True))
        .all()
    )
    obs_blocks = [b for b in blocks
                  if ((b.params or {}).get("chapter") == "observation"
                      or (b.params or {}).get("source") == "observation")
                  and _params_period_overlaps(b.params, s, e)]
    if obs_blocks:
        checks.append(_check("obs_blocks", "Блоки «Наблюдение» в отчёте",
                             OK, f"блоков: {len(obs_blocks)}"))
    else:
        checks.append(_check("obs_blocks", "Блоки «Наблюдение» в отчёте", MISS,
                             "нет сохранённых блоков наблюдения за период этапа",
                             fix["report"]))

    # Метрики — из последнего блока observation_analysis
    metrics = None
    analysis = [b for b in obs_blocks if b.kind == "observation_analysis"]
    if analysis:
        latest = max(analysis, key=lambda b: b.updated_at or b.created_at)
        metrics = _metrics_from_snapshot(latest.data_snapshot,
                                         latest.updated_at or latest.created_at)
    return checks, metrics


def _adaptation_checks(db: Session, st: WellStatus, well_number, fix: dict) -> tuple[list, dict | None]:
    s = st.dt_start.date()
    e = st.dt_end.date() if st.dt_end else date.today()
    completed = st.dt_end is not None
    checks: list[dict] = []

    checks.append(_check("adapt_start", "Дата начала адаптации зафиксирована",
                         OK, _fmt_d(s)))

    # План работ: по номеру скважины + году начала адаптации
    # Сначала ищем по точному году, затем fallback на любой год
    wp = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "work_plan", Document.deleted_at.is_(None))
        .filter(Document.period_year == s.year)
        .filter(Document.meta["well_no"].astext == str(well_number))
        .first()
    )
    if not wp:
        # Fallback: ищем план работ для скважины любого года
        wp = (
            db.query(Document)
            .join(DocumentType, DocumentType.id == Document.doc_type_id)
            .filter(DocumentType.code == "work_plan", Document.deleted_at.is_(None))
            .filter(Document.meta["well_no"].astext == str(well_number))
            .order_by(Document.period_year.desc())
            .first()
        )
    if wp:
        checks.append(_check("work_plan", "План работ", OK, wp.doc_number or ""))
    else:
        checks.append(_check("work_plan", "План работ", MISS,
                             f"план работ не найден", fix["work_plan"]))

    # Вердикт эффективности (только для завершённой адаптации)
    if not completed:
        checks.append(_check("effectiveness", "Оценка эффективности", NA,
                             "адаптация не завершена"))
    else:
        eff_block = (
            db.query(CustomerReportBlock)
            .filter(CustomerReportBlock.well_id == st.well_id,
                    CustomerReportBlock.kind == "adaptation_effectiveness")
            .order_by(CustomerReportBlock.updated_at.desc())
            .first()
        )
        if eff_block is None:
            checks.append(_check("effectiveness", "Оценка эффективности", MISS,
                                 "блок «Оценка эффективности» не сохранён", fix["report"]))
        else:
            # ЕДИНСТВЕННЫЙ источник вердикта — adaptation_report_service (PARITY,
            # CODEMAP: формулу не дублировать). Импорт лениво: модуль тяжёлый.
            from backend.services.adaptation_report_service import _eff_compute_verdict
            v = _eff_compute_verdict(eff_block.data_snapshot or {}, eff_block.params or {})
            state = OK if v["key"] in ("effective", "borderline") else WARN
            checks.append(_check("effectiveness", "Оценка эффективности", state,
                                 v["title"], fix["report"],
                                 extra={"verdict": v["key"]}))

    # Отчёт периода: нет / draft / approved (ТЗ §5.1)
    reports = (
        db.query(PeriodReport)
        .filter(PeriodReport.well_id == st.well_id,
                PeriodReport.period_start <= e,
                PeriodReport.period_end >= s)
        .order_by(PeriodReport.updated_at.desc())
        .all()
    )
    if not reports:
        checks.append(_check("report", "Отчёт адаптации", MISS,
                             "отчёт за период адаптации не сформирован", fix["report"]))
    else:
        approved = next((r for r in reports if r.status == "approved"), None)
        rep = approved or reports[0]
        if approved:
            checks.append(_check("report", "Отчёт адаптации", OK,
                                 f"«{rep.title}» — утверждён",
                                 extra={"report_id": rep.id, "report_status": rep.status}))
        else:
            checks.append(_check("report", "Отчёт адаптации", WARN,
                                 f"«{rep.title}» — сформирован, не утверждён", fix["report"],
                                 extra={"report_id": rep.id, "report_status": rep.status}))

    # Метрики — из последнего блока adaptation_period_analysis за период
    metrics = None
    ap_blocks = (
        db.query(CustomerReportBlock)
        .filter(CustomerReportBlock.well_id == st.well_id,
                CustomerReportBlock.kind == "adaptation_period_analysis")
        .all()
    )
    relevant = [b for b in ap_blocks
                if _params_period_overlaps((b.data_snapshot or {}).get("adaptation") or {}, s, e)
                or _params_period_overlaps(b.params, s, e)]
    if relevant:
        latest = max(relevant, key=lambda b: b.updated_at or b.created_at)
        snap = (latest.data_snapshot or {}).get("adaptation") or {}
        metrics = _metrics_from_snapshot(snap, latest.updated_at or latest.created_at)
    return checks, metrics


def _optimization_checks(act: Document | None, act_items: list[dict],
                         well_key: str, expected_amount, fix: dict) -> list:
    checks: list[dict] = []
    if act is None:
        detail = "финансовый акт за месяц не создан"
        if expected_amount:
            detail += f" (ожидаемая сумма {expected_amount:,.2f} сум)".replace(",", " ")
        checks.append(_check("opt_act", "Ежемесячный акт (строка оптимизации)",
                             MISS, detail, fix["fin_act"]))
        return checks
    rows = [it for it in act_items
            if it["work_group"] == "optimization" and it["well_number"] == well_key]
    if rows:
        days = sum(int(it["quantity"] or 0) for it in rows)
        checks.append(_check("opt_act", "Ежемесячный акт (строка оптимизации)", OK,
                             f"{act.doc_number}: {days} сут"))
    else:
        checks.append(_check("opt_act", "Ежемесячный акт (строка оптимизации)", MISS,
                             f"в акте {act.doc_number} нет строки оптимизации по скважине",
                             fix["fin_act"]))
    return checks


# ─────────────────────── суммы (financial_act, без дублирования) ───────────────────────

_OPT_GROUPS = ("optimization", "foam_dosing", "inhibitor_dosing")


def _amount_map(rows: list[dict]) -> dict:
    """(well_number, work_group) → {amount, amount_with_vat} (суммируя строки)."""
    out: dict = {}
    for r in rows:
        key = (str(r["well_number"]), r["work_group"])
        d = out.setdefault(key, {"amount": Decimal("0"), "amount_with_vat": Decimal("0")})
        d["amount"] += Decimal(str(r["amount"] or 0))
        d["amount_with_vat"] += Decimal(str(r["amount_with_vat"] or 0))
    return out


def _stage_amount(amounts: dict, well_key: str, stage: str):
    groups = {"Адаптация": ("adaptation",), "Оптимизация": _OPT_GROUPS}.get(stage)
    if not groups:
        return None
    total = Decimal("0")
    found = False
    for g in groups:
        d = amounts.get((well_key, g))
        if d:
            found = True
            total += d["amount"]
    return total if found else None


# ─────────────────────── история оптимизации ───────────────────────

def _get_financial_history(db: Session) -> tuple[dict, dict]:
    """История по скважинам: оптимизация и адаптация из актов.

    Returns:
        (opt_history, adapt_history)
        opt: {well: [{act_number, year, month, days, amount}, ...]}
        adapt: {well: [{act_number, year, month, amount}, ...]}
    """
    acts = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "financial_act", Document.deleted_at.is_(None))
        .order_by(Document.period_year, Document.period_month)
        .all()
    )
    if not acts:
        return {}, {}

    act_ids = [a.id for a in acts]
    # Включаем также foam_dosing / inhibitor_dosing для неэффективных скважин
    items = (
        db.query(DocumentItem)
        .filter(DocumentItem.document_id.in_(act_ids),
                DocumentItem.work_group.in_(["optimization", "adaptation",
                                             "foam_dosing", "inhibitor_dosing"]))
        .all()
    )

    act_by_id = {a.id: a for a in acts}
    opt_result: dict[str, list] = {}
    adapt_result: dict[str, list] = {}

    for it in items:
        wkey = str(it.well_number or "").strip()
        if not wkey:
            continue
        act = act_by_id[it.document_id]

        if it.work_group == "optimization":
            entries = opt_result.setdefault(wkey, [])
            existing = next((e for e in entries if e["act_id"] == act.id), None)
            if existing:
                existing["days"] += int(it.quantity or 0)
                existing["amount"] += _num(it.amount) or 0
            else:
                entries.append({
                    "act_id": act.id,
                    "act_number": act.doc_number,
                    "year": act.period_year,
                    "month": act.period_month,
                    "days": int(it.quantity or 0),
                    "amount": _num(it.amount) or 0,
                })
        elif it.work_group == "adaptation":
            entries = adapt_result.setdefault(wkey, [])
            existing = next((e for e in entries if e["act_id"] == act.id), None)
            if existing:
                existing["amount"] += _num(it.amount) or 0
            else:
                entries.append({
                    "act_id": act.id,
                    "act_number": act.doc_number,
                    "year": act.period_year,
                    "month": act.period_month,
                    "amount": _num(it.amount) or 0,
                })
        elif it.work_group in ("foam_dosing", "inhibitor_dosing"):
            # Для неэффективных скважин (mode="4.3.2") реагентные строки
            # идут вместо стандартной adaptation-строки — учитываем их
            decisions = (act.meta or {}).get("well_decisions", {})
            well_mode = decisions.get(wkey, {}).get("mode", "")
            if well_mode in ("4.3.2", "ineffective"):
                entries = adapt_result.setdefault(wkey, [])
                existing = next((e for e in entries if e["act_id"] == act.id), None)
                if existing:
                    existing["amount"] += _num(it.amount) or 0
                else:
                    entries.append({
                        "act_id": act.id,
                        "act_number": act.doc_number,
                        "year": act.period_year,
                        "month": act.period_month,
                        "amount": _num(it.amount) or 0,
                        "reagent_return": True,  # флаг для UI
                    })

    return opt_result, adapt_result


# ─────────────────────── полный чек-лист документов ───────────────────────

# Статусы перерыва в работе. Границей цикла НЕ являются — пауза внутри
# захода не требует второго комплекта актов. Новый цикл открывает только
# новое «Наблюдение» (см. _get_all_wells_with_cycles).
BREAK_STATUSES = ("Не обслуживается", "Простой")


def _merge_stage(a: dict, b: dict) -> dict:
    """Схлопнуть два интервала одного этапа в один: min(start) … max(end).

    Незакрытый интервал (end=None) делает объединённый этап незакрытым.
    id берём от первого — на него ссылается акт приёма на этап.
    """
    starts = [x["start"] for x in (a, b) if x.get("start")]
    ends = [x["end"] for x in (a, b) if x.get("end")]
    completed = bool(a.get("completed")) and bool(b.get("completed"))
    return {
        "id": a.get("id"),
        "start": min(starts) if starts else None,
        "end": (max(ends) if ends else None) if completed else None,
        "completed": completed,
    }


def _get_all_wells_with_cycles(db: Session) -> list[dict]:
    """
    Все скважины с их циклами работ.

    Цикл — это последовательность этапов (Наблюдение → Адаптация → Оптимизация).

    ГРАНИЦА ЦИКЛА — новый этап «Наблюдение» (заход на скважину: поставили
    оборудование → сняли базовые показатели → адаптация → оптимизация).
    Перерыв («Не обслуживается» / «Простой») цикл НЕ закрывает: пауза внутри
    захода не требует второго комплекта актов приёма-передачи. Календарный год
    тоже не граница — оптимизация с декабря по январь остаётся одним циклом.
    Два захода в пределах одного года = два цикла, каждый со своим комплектом.

    Returns:
        [
            {
                "well_id": 123,
                "well_number": "48",
                "effectiveness_status": "...",
                "effectiveness_note": "...",
                "has_report": False,
                "report_approved": False,
                "cycles": [
                    {
                        "cycle_year": 2025,
                        "observation": {...},
                        "adaptation": {...},
                        "optimization": {...},
                    },
                    {
                        "cycle_year": 2026,
                        "observation": None,
                        "adaptation": {...},
                        "optimization": None,
                    },
                ]
            },
            ...
        ]
    """
    # Получаем ВСЕ статусы (включая перерывы) для определения границ циклов
    all_statuses = (
        db.query(WellStatus, Well)
        .join(Well, Well.id == WellStatus.well_id)
        .order_by(Well.number.asc(), WellStatus.dt_start.asc())
        .all()
    )

    wells: dict[int, dict] = {}
    for st, well in all_statuses:
        w = wells.setdefault(well.id, {
            "well_id": well.id,
            "well_number": str(well.number).strip(),
            "effectiveness_status": getattr(well, "effectiveness_status", None) or "",
            "effectiveness_note": getattr(well, "effectiveness_note", None) or "",
            "has_report": getattr(well, "has_report", False) or False,
            "report_approved": getattr(well, "report_approved", False) or False,
            "cycles": [],
            "_statuses": [],  # временное хранилище для группировки
        })
        w["_statuses"].append({
            "id": st.id,
            "status": st.status,
            "start": st.dt_start.date() if st.dt_start else None,
            "end": st.dt_end.date() if st.dt_end else None,
            "completed": st.dt_end is not None,
            # Битая запись: конец раньше начала. Проверяем по ВРЕМЕНИ, а не по
            # дате — типичный мусор укладывается в одни сутки (18:29 → 09:00)
            # и по .date() выглядит корректным.
            "broken": bool(st.dt_start and st.dt_end and st.dt_end < st.dt_start),
        })

    # Группируем статусы в циклы
    for w in wells.values():
        statuses = w.pop("_statuses")
        current_cycle = None

        for s in statuses:
            status_name = s["status"]

            # Пропускаем нерабочие статусы и перерывы: перерыв — пауза ВНУТРИ
            # захода, границей цикла он не является (см. докстринг).
            if status_name not in STAGES:
                continue

            # Битые записи (конец раньше начала) — не создают этапов и циклов.
            if s.get("broken"):
                continue

            # Новое «Наблюдение» = новый заход → закрываем предыдущий цикл.
            if status_name == "Наблюдение" and current_cycle is not None:
                w["cycles"].append(current_cycle)
                current_cycle = None

            # Создаём новый цикл если нужно
            if current_cycle is None:
                cycle_year = s["start"].year if s["start"] else None
                current_cycle = {
                    "cycle_year": cycle_year,
                    "observation": None,
                    "adaptation": None,
                    "optimization": None,
                }

            stage_data = {
                "id": s["id"],
                "start": s["start"],
                "end": s["end"],
                "completed": s["completed"],
            }

            key = {
                "Наблюдение":  "observation",
                "Адаптация":   "adaptation",
                "Оптимизация": "optimization",
            }[status_name]
            prev = current_cycle[key]
            if prev is None:
                current_cycle[key] = stage_data
            else:
                # Этап того же типа повторился внутри цикла (пауза и возврат) —
                # это один этап с точки зрения документов: одна приёмка-передача.
                # Схлопываем в общий интервал, а не плодим второй цикл.
                current_cycle[key] = _merge_stage(prev, stage_data)

        # Добавляем последний цикл если есть
        if current_cycle:
            w["cycles"].append(current_cycle)

    return list(wells.values())


def _get_all_wells_with_stages(db: Session) -> list[dict]:
    """
    Все скважины с их этапами (для обратной совместимости).
    Возвращает структуру с последним циклом в плоском виде.
    """
    wells_with_cycles = _get_all_wells_with_cycles(db)
    result = []
    for w in wells_with_cycles:
        # Берём последний цикл (или пустой если циклов нет)
        last_cycle = w["cycles"][-1] if w["cycles"] else {
            "observation": None, "adaptation": None, "optimization": None
        }
        result.append({
            "well_id": w["well_id"],
            "well_number": w["well_number"],
            "observation": last_cycle.get("observation"),
            "adaptation": last_cycle.get("adaptation"),
            "optimization": last_cycle.get("optimization"),
            "effectiveness_status": w["effectiveness_status"],
            "effectiveness_note": w["effectiveness_note"],
            "has_report": w["has_report"],
            "report_approved": w["report_approved"],
            # Дополнительно: все циклы для тех кто хочет их использовать
            "all_cycles": w["cycles"],
        })
    return result


def _find_doc(db: Session, well_id: int, code: str, stage: str | None = None,
              meta_stage: str | None = None,
              date_from: date | None = None, date_to: date | None = None) -> Document | None:
    """Найти документ по типу и опционально этапу в meta.

    date_from/date_to: фильтр по дате акта (meta.act_date) для привязки к циклу.
    Документы часто создаются после факта, поэтому фильтруем по act_date, а не created_at.
    """
    q = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == code, Document.well_id == well_id,
                Document.deleted_at.is_(None))
    )
    if meta_stage:
        q = q.filter(Document.meta["stage_status"].astext == meta_stage)

    # Фильтр по дате акта (act_date в meta) — привязка к конкретному циклу
    if date_from and date_to:
        # Расширенный диапазон: 30 дней до и 90 дней после цикла
        # (документы часто создаются до/после факта)
        extended_from = date_from - timedelta(days=30)
        extended_to = date_to + timedelta(days=90)

        # act_date может быть строкой ISO "2026-04-05" или null/пустой
        act_date_field = Document.meta["act_date"].astext

        q = q.filter(
            sa.or_(
                # act_date в пределах расширенного цикла
                sa.and_(
                    act_date_field.isnot(None),
                    act_date_field != "",
                    act_date_field >= extended_from.isoformat(),
                    act_date_field <= extended_to.isoformat()
                ),
                # Или period_start/period_end пересекается с циклом
                sa.and_(
                    Document.period_start.isnot(None),
                    Document.period_start <= extended_to,
                    sa.or_(Document.period_end.is_(None), Document.period_end >= extended_from)
                ),
                # Fallback: если нет act_date — ищем по created_at
                sa.and_(
                    sa.or_(
                        act_date_field.is_(None),
                        act_date_field == "",
                        Document.meta["act_date"].is_(None)
                    ),
                    Document.period_start.is_(None),
                    Document.created_at >= datetime.combine(extended_from, time.min),
                    Document.created_at <= datetime.combine(extended_to, time.max)
                )
            )
        )
    return q.order_by(Document.created_at.desc()).first()


def _doc_item(doc_id: str, label: str, stage: str, state: str,
              doc: Document | None = None, detail: str = "",
              create_url: str | None = None) -> dict:
    """Формат строки документа в чек-листе."""
    doc_date = None
    has_pdf = False
    if doc:
        # Проверяем наличие PDF
        if doc.pdf_filename:
            project_root = Path(__file__).parent.parent.parent
            pdf_path = project_root / "backend" / "static" / doc.pdf_filename
            has_pdf = pdf_path.exists()
        # Дата документа
        if doc.meta:
            act_date = (doc.meta or {}).get("act_date")
            if act_date:
                # act_date может быть строкой ISO или объектом date
                if isinstance(act_date, str):
                    doc_date = act_date[:10]  # "2025-01-15" -> "2025-01-15"
                    try:
                        doc_date = date.fromisoformat(doc_date).strftime("%d.%m.%Y")
                    except ValueError:
                        pass
                else:
                    doc_date = _fmt_d(act_date)
    # Код типа документа для формирования правильной ссылки
    doc_type_code = None
    if doc and doc.doc_type:
        doc_type_code = doc.doc_type.code

    return {
        "id": doc_id,
        "label": label,
        "stage": stage,
        "state": state,
        "doc_number": doc.doc_number if doc else None,
        "doc_date": doc_date,
        "has_pdf": has_pdf,
        "doc_db_id": doc.id if doc else None,
        "doc_type_code": doc_type_code,  # для формирования ссылки
        "detail": detail,
        "create_url": create_url,  # ссылка на создание (для missing)
    }


def _get_first_reagent_date(db: Session, well_number: str) -> date | None:
    """Дата первого вброса реагента по скважине."""
    from backend.models.events import Event
    # Критерий вброса — как в get_wells_with_events (reagent_expense.py):
    # заполненный `reagent`. Раньше здесь стоял event_type == "reagent_injection",
    # но в БД тип называется "reagent" — функция всегда возвращала None,
    # и весь блок контроля актов дозирования молча не работал.
    ev = (
        db.query(Event)
        .filter(Event.well == well_number, Event.reagent.isnot(None))
        .order_by(Event.event_time.asc())
        .first()
    )
    return ev.event_time.date() if ev and ev.event_time else None


def _get_reagent_expense_acts(db: Session, well_id: int) -> list[dict]:
    """Акты дозирования реагентов по скважине."""
    acts = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "reagent_expense",
                Document.well_id == well_id,
                Document.deleted_at.is_(None))
        .order_by(Document.period_year, Document.period_month)
        .all()
    )
    return [{"year": a.period_year, "month": a.period_month,
             "doc_number": a.doc_number} for a in acts]


def _build_stage_months(db: Session, well_id: int, well_number: str,
                        stage_data: dict | None, stage_code: str) -> list[dict]:
    """Построить помесячный контроль для этапа (адаптация/оптимизация).

    Возвращает список месяцев с галочками отчёта и статусами акта/СФ.
    """
    if not stage_data:
        return []

    from backend.models.monthly_report_status import MonthlyReportStatus

    months_list = _months_in_stage(stage_data["start"], stage_data["end"])
    if not months_list:
        return []

    # Загружаем статусы отчётов для этой скважины и этапа
    report_statuses = {}
    for rs in (db.query(MonthlyReportStatus)
               .filter(MonthlyReportStatus.well_id == well_id,
                       MonthlyReportStatus.stage == stage_code)
               .all()):
        report_statuses[(rs.year, rs.month)] = {
            "report_ready": rs.report_ready,
            "report_approved": rs.report_approved,
        }

    # work_group для поиска в финансовых документах
    work_group = stage_code  # "adaptation" или "optimization"

    result = []
    for year, month in months_list:
        rs = report_statuses.get((year, month), {"report_ready": False, "report_approved": False})

        # Проверяем акт
        act_info = _check_financial_doc(db, "financial_act", well_number, work_group, year, month)
        # Проверяем счёт-фактуру
        invoice_info = _check_financial_doc(db, "financial_invoice", well_number, work_group, year, month)

        result.append({
            "year": year,
            "month": month,
            "label": f"{month:02d}.{year}",
            "report_ready": rs["report_ready"],
            "report_approved": rs["report_approved"],
            "has_act": act_info is not None,
            "act_doc_number": act_info["doc_number"] if act_info else None,
            "act_days": act_info["days"] if act_info else None,
            "act_amount": act_info["amount"] if act_info else None,
            "has_invoice": invoice_info is not None,
            "invoice_doc_number": invoice_info["doc_number"] if invoice_info else None,
        })

    return result


def compute_full_checklist(db: Session) -> dict:
    """Полный чек-лист обязательных документов по всем скважинам.

    Поддерживает множественные циклы работ на скважине.
    Каждый цикл отображается отдельной строкой с указанием года цикла.
    """
    wells_data = _get_all_wells_with_cycles(db)
    opt_history, adapt_history = _get_financial_history(db)
    today = date.today()

    # Кэш «скважины с реагентными событиями за месяц» — переиспользуем
    # get_wells_with_events (Часть B ТЗ doc-control reagent expense), не
    # дублируем SQL. Один запрос на месяц, а не на каждую скважину.
    from backend.documents.services.reagent_expense import get_wells_with_events
    _reagent_events_cache: dict[tuple[int, int], set[int]] = {}

    def _wells_with_reagent_events(year: int, month: int) -> set[int]:
        key = (year, month)
        if key not in _reagent_events_cache:
            _reagent_events_cache[key] = set(get_wells_with_events(db, year, month))
        return _reagent_events_cache[key]

    result = []
    for w in wells_data:
        well_id = w["well_id"]
        wkey = w["well_number"]
        cycles = w.get("cycles", [])

        # Если нет циклов, пропускаем скважину
        if not cycles:
            continue

        # Для каждого цикла создаём отдельную строку
        for cycle_idx, cycle in enumerate(cycles):
            obs = cycle.get("observation")
            adapt = cycle.get("adaptation")
            opt = cycle.get("optimization")
            cycle_year = cycle.get("cycle_year")

            # Определяем сценарий
            has_obs = obs is not None
            has_adapt = adapt is not None
            has_opt = opt is not None
            obs_completed = obs["completed"] if obs else False
            adapt_completed = adapt["completed"] if adapt else False
            opt_completed = opt["completed"] if opt else False

            # Последний этап в этом цикле
            last_stage = "optimization" if has_opt else ("adaptation" if has_adapt else "observation")
            last_completed = opt_completed if has_opt else (adapt_completed if has_adapt else obs_completed)

            # ─── НАБЛЮДЕНИЕ ───
            # Границы цикла для привязки документов
            cycle_start = obs["start"] if obs else (adapt["start"] if adapt else None)
            cycle_end = (opt["end"] if opt and opt.get("end")
                         else adapt["end"] if adapt and adapt.get("end")
                         else obs["end"] if obs and obs.get("end")
                         else None)
            # Для текущего незавершённого цикла — до сегодня + 30 дней запас
            if cycle_end is None:
                cycle_end = today + timedelta(days=30)

            obs_docs = []
            if has_obs:
                # Акт приёма скважины — для КАЖДОГО цикла (нового захода)
                doc = _find_doc(db, well_id, "well_acceptance",
                                date_from=cycle_start, date_to=cycle_end)
                obs_docs.append(_doc_item(
                    "well_acceptance", "Акт приёма скважины", "observation",
                    OK if doc else MISS, doc,
                    create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_acceptance"
                ))
                # Акт монтажа оборудования — для КАЖДОГО цикла
                doc = _find_doc(db, well_id, "equipment_install",
                                date_from=cycle_start, date_to=cycle_end)
                obs_docs.append(_doc_item(
                    "equipment_install", "Акт монтажа оборудования", "observation",
                    OK if doc else MISS, doc,
                    create_url=f"/documents/equipment/new?well_id={well_id}&kind=install"
                ))

            # ─── АДАПТАЦИЯ ───
            adapt_docs = []
            if has_adapt:
                # Акт приёма на этап Адаптация — привязка к циклу по дате
                doc = _find_doc(db, well_id, "well_stage_accept", meta_stage="Адаптация",
                                date_from=cycle_start, date_to=cycle_end)
                adapt_docs.append(_doc_item(
                    "stage_accept_adapt", "Акт приёма на этап Адаптация", "adaptation",
                    OK if doc else MISS, doc,
                    create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_stage_accept&stage=Адаптация"
                ))
                # План работ: по номеру скважины + году цикла
                # Сначала ищем по году цикла, затем fallback на любой год
                search_year = cycle_year or (adapt["start"].year if adapt.get("start") else None)
                wp = None
                if search_year:
                    wp = (
                        db.query(Document)
                        .join(DocumentType, DocumentType.id == Document.doc_type_id)
                        .filter(DocumentType.code == "work_plan", Document.deleted_at.is_(None))
                        .filter(Document.period_year == search_year)
                        .filter(Document.meta["well_no"].astext == wkey)
                        .first()
                    )
                if not wp:
                    # Fallback: ищем план работ для скважины любого года
                    wp = (
                        db.query(Document)
                        .join(DocumentType, DocumentType.id == Document.doc_type_id)
                        .filter(DocumentType.code == "work_plan", Document.deleted_at.is_(None))
                        .filter(Document.meta["well_no"].astext == wkey)
                        .order_by(Document.period_year.desc())
                        .first()
                    )
                adapt_docs.append(_doc_item(
                    "work_plan", "План работ", "adaptation",
                    OK if wp else MISS, wp,
                    create_url="/documents/work-plans"
                ))

                # Отчёт адаптации — проверяем monthly_report_status (основной источник)
                # Статус отмечается галочками «готов» / «утверждён» на странице
                from backend.models.monthly_report_status import MonthlyReportStatus
                adapt_end_dt = adapt.get("end")
                report_state = MISS if adapt_completed else NA
                report_detail = "не сформирован" if adapt_completed else "в работе"

                if adapt_end_dt:
                    # Ищем статус отчёта по месяцу окончания адаптации
                    mrs = (db.query(MonthlyReportStatus)
                        .filter(MonthlyReportStatus.well_id == well_id,
                                MonthlyReportStatus.stage == "adaptation",
                                MonthlyReportStatus.year == adapt_end_dt.year,
                                MonthlyReportStatus.month == adapt_end_dt.month)
                        .first())
                    if mrs and mrs.report_ready:
                        report_state = OK if mrs.report_approved else WARN
                        report_detail = "готов" + (" и утверждён" if mrs.report_approved else ", ожидает утверждения")

                # Fallback: проверяем PeriodReport (для старых данных)
                if report_state in (MISS, NA):
                    report = (
                        db.query(PeriodReport)
                        .filter(PeriodReport.well_id == well_id)
                        .filter(PeriodReport.title.ilike("%адаптац%"))
                        .filter(PeriodReport.period_start <= (adapt["end"] or today))
                        .filter(PeriodReport.period_end >= adapt["start"])
                        .order_by(PeriodReport.updated_at.desc())
                        .first()
                    )
                    if report:
                        report_state = OK if report.status == "approved" else WARN
                        report_detail = f"«{report.title}» — {report.status}"

                adapt_docs.append({
                    "id": "report_adapt", "label": "Отчёт Адаптации", "stage": "adaptation",
                    "state": report_state, "doc_number": None, "doc_date": None, "detail": report_detail,
                    "create_url": f"/adaptation-report/wizard?well_id={well_id}"
                })

                # Финансовый акт Адаптации — фильтруем по году цикла
                adapt_acts = [a for a in adapt_history.get(wkey, [])
                              if a.get("year") == cycle_year or cycle_year is None]
                if adapt_acts:
                    for ah in adapt_acts:
                        detail = f"{ah['amount']:,.0f} сум".replace(",", " ") if ah.get("amount") else ""
                        # Для неэффективных скважин — пометка «возврат реагентов»
                        if ah.get("reagent_return"):
                            detail = f"(возврат реагентов) {detail}".strip()
                        adapt_docs.append({
                            "id": "fin_act_adapt", "label": "Строка в фин. акте", "stage": "adaptation",
                            "state": OK, "doc_number": ah["act_number"],
                            "doc_date": f"{ah['month']:02d}.{ah['year']}",
                            "detail": detail
                        })
                        # СФ (предполагаем что есть, если есть акт)
                        adapt_docs.append({
                            "id": "sf_adapt", "label": "Счёт-фактура", "stage": "adaptation",
                            "state": OK, "doc_number": None, "doc_date": None, "detail": ""
                        })
                elif adapt_completed:
                    adapt_docs.append({
                        "id": "fin_act_adapt", "label": "Строка в фин. акте", "stage": "adaptation",
                        "state": MISS, "doc_number": None, "doc_date": None, "detail": "не выставлен",
                        "create_url": "/documents/financial-acts"
                    })
                    adapt_docs.append({
                        "id": "sf_adapt", "label": "Счёт-фактура", "stage": "adaptation",
                        "state": MISS, "doc_number": None, "doc_date": None, "detail": ""
                    })
                else:
                    adapt_docs.append({
                        "id": "fin_act_adapt", "label": "Строка в фин. акте", "stage": "adaptation",
                        "state": NA, "doc_number": None, "doc_date": None, "detail": "в работе"
                    })

            # ─── ОПТИМИЗАЦИЯ ───
            opt_docs = []
            if has_opt:
                # Акт приёма на этап Оптимизация — привязка к циклу по дате
                doc = _find_doc(db, well_id, "well_stage_accept", meta_stage="Оптимизация",
                                date_from=cycle_start, date_to=cycle_end)
                opt_docs.append(_doc_item(
                    "stage_accept_opt", "Акт приёма на этап Оптимизация", "optimization",
                    OK if doc else MISS, doc,
                    create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_stage_accept&stage=Оптимизация"
                ))
                # Ежемесячные акты оптимизации — фильтруем по периоду цикла
                opt_start_year = opt["start"].year if opt.get("start") else None
                opt_end_year = opt["end"].year if opt.get("end") else date.today().year
                all_opt_acts = opt_history.get(wkey, [])
                opt_acts = [a for a in all_opt_acts
                            if opt_start_year and opt_start_year <= a.get("year", 0) <= (opt_end_year or 9999)]
                if opt_acts:
                    for oh in opt_acts:
                        opt_docs.append({
                            "id": f"fin_act_opt_{oh['year']}_{oh['month']}",
                            "label": f"Акт {oh['month']:02d}.{oh['year']}",
                            "stage": "optimization",
                            "state": OK,
                            "doc_number": oh["act_number"],
                            "doc_date": None,
                            "detail": f"{oh['days']} дн." + (f" · {oh['amount']:,.0f} сум".replace(",", " ") if oh.get("amount") else "")
                        })
                else:
                    opt_docs.append({
                        "id": "fin_act_opt", "label": "Ежемесячные акты", "stage": "optimization",
                        "state": NA, "doc_number": None, "doc_date": None, "detail": "актов нет"
                    })

            # ─── ЗАВЕРШЕНИЕ (демонтаж + передача) ───
            # Логика: если этап завершён и следующий НЕ начался в течение суток,
            # значит работы на скважине окончены и нужны акты завершения.
            close_docs = []
            is_last_cycle = (cycle_idx == len(cycles) - 1)

            def _stage_terminated(stage: dict | None, next_stage: dict | None) -> bool:
                """Этап завершён без продолжения в течение суток?"""
                if not stage or not stage.get("completed") or not stage.get("end"):
                    return False
                if next_stage is None:
                    return True  # следующего этапа нет вообще
                if not next_stage.get("start"):
                    return True  # следующий есть, но без даты начала
                # Следующий начался позже чем через сутки после окончания
                gap = (next_stage["start"] - stage["end"]).days
                return gap > 1

            # Проверяем: любой завершённый этап без продолжения → нужны close_docs
            # Для КАЖДОГО цикла, если последний этап завершён
            cycle_needs_close = False
            terminated_after = None  # после какого этапа завершили

            # Определяем: цикл завершён, если он НЕ последний ИЛИ если последний этап закрыт
            if not is_last_cycle:
                # Предыдущий цикл — точно завершён (иначе новый не начался бы)
                cycle_needs_close = True
                # Определяем последний этап этого цикла
                if has_opt:
                    terminated_after = "optimization"
                elif has_adapt:
                    terminated_after = "adaptation"
                else:
                    terminated_after = "observation"
            else:
                # Последний цикл — проверяем каждый этап
                if _stage_terminated(opt, None):
                    cycle_needs_close = True
                    terminated_after = "optimization"
                elif _stage_terminated(adapt, opt):
                    cycle_needs_close = True
                    terminated_after = "adaptation"
                elif _stage_terminated(obs, adapt):
                    cycle_needs_close = True
                    terminated_after = "observation"

            if cycle_needs_close:
                # Акт демонтажа — привязка к циклу
                doc = _find_doc(db, well_id, "equipment_remove",
                                date_from=cycle_start, date_to=cycle_end)
                stage_label = {"observation": "Наблюдения", "adaptation": "Адаптации",
                               "optimization": "Оптимизации"}.get(terminated_after, "")
                close_docs.append(_doc_item(
                    "equipment_remove", f"Акт демонтажа (после {stage_label})", "close",
                    OK if doc else MISS, doc,
                    create_url=f"/documents/equipment/new?well_id={well_id}&kind=remove"
                ))
                # Акт передачи/возврата скважины — привязка к циклу
                doc = _find_doc(db, well_id, "well_transfer",
                                date_from=cycle_start, date_to=cycle_end)
                if not doc:
                    doc = _find_doc(db, well_id, "well_stage_return",
                                    date_from=cycle_start, date_to=cycle_end)
                close_docs.append(_doc_item(
                    "well_transfer", f"Акт передачи (после {stage_label})", "close",
                    OK if doc else MISS, doc,
                    create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_transfer"
                ))

            # ─── РЕАГЕНТЫ (только для последнего цикла, общие для скважины) ───
            reagent_docs = []
            if is_last_cycle:
                first_inj = _get_first_reagent_date(db, wkey)
                if first_inj:
                    reagent_acts = _get_reagent_expense_acts(db, well_id)
                    reagent_months = {(a["year"], a["month"]) for a in reagent_acts}
                    # Определяем период для актов: от первого вброса до конца последнего этапа или сегодня
                    end_date = today
                    if has_opt and opt["end"]:
                        end_date = opt["end"]
                    elif has_adapt and adapt["end"] and not has_opt:
                        end_date = adapt["end"]
                    elif has_obs and obs["end"] and not has_adapt:
                        end_date = obs["end"]

                    # Генерируем список месяцев: «пробел» (были вбросы, акта
                    # нет) и «акт без вбросов» (акт есть, вбросов в месяце
                    # не было) — по всей истории скважины (Часть B ТЗ).
                    cur = date(first_inj.year, first_inj.month, 1)
                    while cur <= end_date:
                        has_act = (cur.year, cur.month) in reagent_months
                        has_events = well_id in _wells_with_reagent_events(cur.year, cur.month)
                        if has_act:
                            act = next((a for a in reagent_acts if a["year"] == cur.year and a["month"] == cur.month), None)
                            reagent_docs.append({
                                "id": f"reagent_{cur.year}_{cur.month}",
                                "label": f"Акт дозирования {cur.month:02d}.{cur.year}",
                                "stage": "reagent",
                                "state": OK if has_events else WARN,
                                "doc_number": act["doc_number"] if act else None,
                                "doc_date": None,
                                "detail": "" if has_events else "акт без вбросов за месяц"
                            })
                        elif has_events:
                            reagent_docs.append({
                                "id": f"reagent_{cur.year}_{cur.month}",
                                "label": f"Акт дозирования {cur.month:02d}.{cur.year}",
                                "stage": "reagent",
                                "state": MISS,
                                "doc_number": None,
                                "doc_date": None,
                                "detail": "были вбросы реагента, акта нет",
                                "create_url": f"/documents/reagent-expense/new?well_id={well_id}&year={cur.year}&month={cur.month}"
                            })
                        # иначе: ни акта, ни вбросов за месяц — строку не показываем
                        # Следующий месяц
                        if cur.month == 12:
                            cur = date(cur.year + 1, 1, 1)
                        else:
                            cur = date(cur.year, cur.month + 1, 1)

            # Помесячный контроль ТОЛЬКО для оптимизации
            opt_months = _build_stage_months(db, well_id, wkey, opt, "optimization") if has_opt else []

            # Статус отчёта адаптации (один раз, по конечному месяцу периода)
            adapt_report_ready = False
            adapt_report_approved = False
            adapt_end = adapt["end"] if adapt else None
            if has_adapt and adapt_end:
                from backend.models.monthly_report_status import MonthlyReportStatus
                adapt_status = (db.query(MonthlyReportStatus)
                    .filter(MonthlyReportStatus.well_id == well_id,
                            MonthlyReportStatus.stage == "adaptation",
                            MonthlyReportStatus.year == adapt_end.year,
                            MonthlyReportStatus.month == adapt_end.month)
                    .first())
                if adapt_status:
                    adapt_report_ready = adapt_status.report_ready
                    adapt_report_approved = adapt_status.report_approved

            # Номер скважины с индикатором цикла (если циклов больше одного)
            display_number = wkey
            if len(cycles) > 1:
                display_number = f"{wkey} ({cycle_year})"

            # Дата начала работ цикла = самый ранний старт из его этапов.
            # ISO-строка (а не «дд.мм.гггг», как в `period`) — чтобы вкладка
            # могла сортировать строки без разбора русского формата.
            _starts = [s["start"] for s in (obs, adapt, opt)
                       if s and s.get("start")]
            work_start = min(_starts).isoformat() if _starts else None

            # Возврат химии: есть ли в adapt_history запись с reagent_return=True
            reagent_returned = any(
                ah.get("reagent_return") for ah in adapt_history.get(wkey, [])
            )

            result.append({
                "well_id": well_id,
                "well_number": display_number,
                "work_start": work_start,
                "cycle_year": cycle_year,
                "cycle_index": cycle_idx,
                "total_cycles": len(cycles),
                "effectiveness_status": w.get("effectiveness_status", ""),
                "effectiveness_note": w.get("effectiveness_note", ""),
                "reagent_returned": reagent_returned,
                "has_report": w.get("has_report", False),
                "report_approved": w.get("report_approved", False),
                "observation": {
                    "period": f"{_fmt_d(obs['start'])} — {_fmt_d(obs['end'])}" if obs else None,
                    "completed": obs_completed,
                    "docs": obs_docs,
                } if has_obs else None,
                "adaptation": {
                    "period": f"{_fmt_d(adapt['start'])} — {_fmt_d(adapt['end'])}" if adapt else None,
                    "completed": adapt_completed,
                    "docs": adapt_docs,
                    "end_year": adapt_end.year if adapt_end else None,
                    "end_month": adapt_end.month if adapt_end else None,
                    "report_ready": adapt_report_ready,
                    "report_approved": adapt_report_approved,
                } if has_adapt else None,
                "optimization": {
                    "period": f"{_fmt_d(opt['start'])} — {_fmt_d(opt['end'])}" if opt else None,
                    "completed": opt_completed,
                    "docs": opt_docs,
                    "months": opt_months,
                } if has_opt else None,
                "close_docs": close_docs,
                "reagent_docs": reagent_docs,
            })

    return {
        "wells": sorted(result, key=lambda w: (len(w["well_number"]), w["well_number"])),
        "summary": {
            "total_wells": len(result),
        }
    }


# ─────────────────────── публичная функция (помесячная) ───────────────────────

def compute_checklist(db: Session, year: int, month: int) -> dict:
    """Чистая функция: полный чек-лист месяца (только чтение БД)."""
    p_start = date(year, month, 1)
    p_end = date(year, month, monthrange(year, month)[1])

    # Этапы, пересекающиеся с месяцем (полная история — решение п.1 ТЗ)
    stage_rows = (
        db.query(WellStatus, Well.number)
        .join(Well, Well.id == WellStatus.well_id)
        .filter(WellStatus.status.in_(STAGES))
        .filter(sa.func.date(WellStatus.dt_start) <= p_end)
        .filter(sa.or_(WellStatus.dt_end.is_(None),
                       sa.func.date(WellStatus.dt_end) >= p_start))
        .order_by(Well.number.asc(), WellStatus.dt_start.asc())
        .all()
    )

    # Финансовый акт месяца (если создан) + его строки
    act = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "financial_act",
                Document.period_year == year, Document.period_month == month,
                Document.deleted_at.is_(None))
        .first()
    )
    act_items: list[dict] = []
    if act is not None:
        act_items = [{"work_group": it.work_group, "well_number": str(it.well_number),
                      "quantity": it.quantity, "amount": it.amount,
                      "amount_with_vat": it.amount_with_vat}
                     for it in db.query(DocumentItem)
                     .filter(DocumentItem.document_id == act.id).all()]

    # Ожидаемые суммы — тот же расчёт, что у финансового акта (НЕ дублировать)
    expected_rows, _catalog, fa_warnings = _build_rows(db, year, month)
    amounts = _amount_map(act_items if act is not None else expected_rows)
    amount_source = "act" if act is not None else "expected"

    wells: dict[str, dict] = {}
    for st, number in stage_rows:
        wkey = str(number).strip()
        fix = _fix_urls(st.well_id)
        if st.status == "Наблюдение":
            checks, metrics = _observation_checks(db, st, fix)
        elif st.status == "Адаптация":
            checks, metrics = _adaptation_checks(db, st, number, fix)
        else:  # Оптимизация
            exp = _stage_amount(_amount_map(expected_rows), wkey, "Оптимизация")
            checks = _optimization_checks(act, act_items, wkey, exp, fix)
            metrics = None

        applicable = [c for c in checks if c["state"] != NA]
        ok_cnt = sum(1 for c in applicable if c["state"] == OK)
        worst = (MISS if any(c["state"] == MISS for c in applicable)
                 else WARN if any(c["state"] == WARN for c in applicable) else OK)
        entry = {
            "status_id": st.id,
            "stage": st.status,
            "dt_start": st.dt_start.date().isoformat(),
            "dt_end": st.dt_end.date().isoformat() if st.dt_end else None,
            "active": st.dt_end is None,
            "checks": checks,
            "readiness_pct": round(ok_cnt / len(applicable) * 100) if applicable else None,
            "worst": worst,
            "amount": _num(_stage_amount(amounts, wkey, st.status)),
            "amount_source": amount_source,
            "metrics": metrics,
        }
        w = wells.setdefault(wkey, {"well_id": st.well_id, "well_number": wkey, "stages": []})
        w["stages"].append(entry)

    total = sum(Decimal(str(r["amount"] or 0))
                for r in (act_items if act is not None else expected_rows))
    total_vat = sum(Decimal(str(r["amount_with_vat"] or 0))
                    for r in (act_items if act is not None else expected_rows))

    # История оптимизации и адаптации по скважинам (все акты)
    opt_history, adapt_history = _get_financial_history(db)
    for w in wells.values():
        w["opt_history"] = opt_history.get(w["well_number"], [])
        w["adapt_history"] = adapt_history.get(w["well_number"], [])

    return {
        "year": year,
        "month": month,
        "act": ({"id": act.id, "doc_number": act.doc_number} if act is not None else None),
        "amount_source": amount_source,
        "warnings": fa_warnings,
        "wells": sorted(wells.values(), key=lambda w: (len(w["well_number"]), w["well_number"])),
        "totals": {"amount": _num(total), "amount_with_vat": _num(total_vat)},
    }


# ─────────────────────── история актов (сводная таблица) ───────────────────────

def compute_financial_history(db: Session) -> dict:
    """Сводная таблица: скважины × месяцы → дни оптимизации / адаптация."""
    # Все финансовые акты
    acts = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "financial_act", Document.deleted_at.is_(None))
        .order_by(Document.period_year, Document.period_month)
        .all()
    )
    if not acts:
        return {"months": [], "wells": [], "summary": {}}

    # Загружаем все строки актов за один запрос
    act_ids = [a.id for a in acts]
    items = (
        db.query(DocumentItem)
        .filter(DocumentItem.document_id.in_(act_ids))
        .all()
    )

    # Индекс: act_id → Document
    act_by_id = {a.id: a for a in acts}

    # Собираем данные: wells[well_number][month_key] = {opt_days, adaptation, act_number}
    wells_data: dict[str, dict] = {}
    months_set: set[str] = set()

    for it in items:
        act = act_by_id[it.document_id]
        month_key = f"{act.period_year}-{act.period_month:02d}"
        months_set.add(month_key)
        wkey = str(it.well_number or "").strip()
        if not wkey:
            continue

        w = wells_data.setdefault(wkey, {})
        cell = w.setdefault(month_key, {
            "act_id": act.id,
            "act_number": act.doc_number,
            "opt_days": 0,
            "adaptation": False,
            "amount": Decimal("0"),
        })

        if it.work_group == "optimization":
            cell["opt_days"] += int(it.quantity or 0)
            cell["amount"] += Decimal(str(it.amount or 0))
        elif it.work_group == "adaptation":
            cell["adaptation"] = True
            cell["amount"] += Decimal(str(it.amount or 0))

    # Сортируем месяцы хронологически
    months = sorted(months_set)

    # Формируем список скважин
    wells_list = []
    for wkey in sorted(wells_data.keys(), key=lambda x: (len(x), x)):
        cells = {}
        for m in months:
            c = wells_data[wkey].get(m)
            if c:
                cells[m] = {
                    "act_number": c["act_number"],
                    "opt_days": c["opt_days"] if c["opt_days"] > 0 else None,
                    "adaptation": c["adaptation"],
                    "amount": _num(c["amount"]) if c["amount"] > 0 else None,
                }
        wells_list.append({"well_number": wkey, "cells": cells})

    # Итоги по месяцам
    month_totals = {}
    for m in months:
        total_days = sum(
            wells_data[w].get(m, {}).get("opt_days", 0) for w in wells_data
        )
        adapt_count = sum(
            1 for w in wells_data if wells_data[w].get(m, {}).get("adaptation")
        )
        month_totals[m] = {"opt_days": total_days, "adaptations": adapt_count}

    return {
        "months": months,
        "wells": wells_list,
        "month_totals": month_totals,
        "summary": {
            "total_wells": len(wells_list),
            "total_months": len(months),
        }
    }


# ──────── контроль «продолжить/прекратить» по Оптимизации (вся история) ────────

def compute_optimization_termination_check(db: Session) -> list[dict]:
    """Список несоответствий формулировки «продолжить/прекратить» по всем
    финансовым актам (категория «Оптимизация»): сверяет фактический выбор
    оператора (`stop_wells`/`continue_wells` в `Document.meta`) с ожиданием по
    составу `WellStatus` месяца N+1 (ТЗ docs/tz/TZ_work_termination_control.md
    §4.2). Переиспользует `get_well_catalog` (там же считается `next_period`
    через `_optimization_continuation`) — формула не дублируется.

    Только чтение, ничего не хранит и не пересчитывает задним числом.
    """
    acts = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "financial_act", Document.deleted_at.is_(None))
        .order_by(Document.period_year, Document.period_month)
        .all()
    )

    out: list[dict] = []
    for doc in acts:
        m = doc.meta or {}
        decisions = m.get("well_decisions", {})
        catalog, _ = get_well_catalog(db, doc.period_year, doc.period_month, decisions)
        continue_wells = set(m.get("continue_wells", []))
        stop_wells = set(m.get("stop_wells", []))
        for row in catalog:
            if row.get("stage") != "optimization":
                continue
            np = row.get("next_period") or {}
            expected = np.get("status")
            if expected not in ("continue", "stop"):
                continue  # "unknown" — период N+1 ещё не наступил, сверять нечего
            well = row["well"]
            if well in stop_wells:
                actual = "stop"
            elif well in continue_wells:
                actual = "continue"
            else:
                continue  # скважина не попала ни в один список решения — аномалия, пропускаем
            out.append({
                "well_number": well,
                "year": doc.period_year, "month": doc.period_month,
                "doc_id": doc.id, "doc_number": doc.doc_number, "doc_status": doc.status,
                "expected": expected, "actual": actual, "matches": expected == actual,
                "other_stage_active": np.get("other_stage_active"),
                "returned_in": np.get("returned_in"),
            })
    return out


# ─────────────────────── финансовый контроль (один месяц) ───────────────────────

def compute_financial_control(db: Session, year: int, month: int) -> dict:
    """Контроль финансовых актов: ожидаемое vs фактическое.

    Правила:
    - Адаптация: выставляется в месяце ЗАВЕРШЕНИЯ (dt_end в периоде)
    - Оптимизация: выставляется за фактические дни в месяце
    """
    from backend.documents.services.financial_act import (
        _adaptation_by_well, _opt_by_well, _period
    )
    from datetime import datetime, time as dt_time

    p_start, p_end = _period(year, month)
    dt_from = datetime.combine(p_start, dt_time.min)
    dt_to = datetime.combine(p_end, dt_time.max)

    # Ожидаемое: из логики financial_act
    adapt_expected = _adaptation_by_well(db, dt_from, dt_to)
    opt_expected = _opt_by_well(db, p_start, p_end, dt_from, dt_to)

    # Фактическое: из созданного акта (если есть)
    act = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "financial_act",
                Document.period_year == year, Document.period_month == month,
                Document.deleted_at.is_(None))
        .first()
    )
    act_items: list[dict] = []
    if act is not None:
        act_items = [
            {"work_group": it.work_group, "well_number": str(it.well_number),
             "quantity": it.quantity, "amount": _num(it.amount)}
            for it in db.query(DocumentItem)
            .filter(DocumentItem.document_id == act.id).all()
        ]

    # Группировка фактического по скважине и типу
    actual_adapt = {}  # well -> True
    actual_opt = {}    # well -> days
    for it in act_items:
        wkey = it["well_number"]
        if it["work_group"] == "adaptation":
            actual_adapt[wkey] = True
        elif it["work_group"] == "optimization":
            actual_opt[wkey] = actual_opt.get(wkey, 0) + int(it["quantity"] or 0)

    # Собираем результат по скважинам
    all_wells = set(adapt_expected.keys()) | set(opt_expected.keys()) | \
                set(actual_adapt.keys()) | set(actual_opt.keys())

    wells_list = []
    issues = []
    for wkey in sorted(all_wells, key=lambda x: (len(x), x)):
        entry = {"well_number": wkey, "adaptation": None, "optimization": None, "issues": []}

        # Адаптация
        if wkey in adapt_expected:
            d = adapt_expected[wkey]
            exp_adapt = {
                "expected": True,
                "period": f"{_fmt_d(d['start'])} - {_fmt_d(d['end'])}",
                "days": d["days"],
                "valid": d["valid"],
            }
            if wkey in actual_adapt:
                exp_adapt["actual"] = True
                exp_adapt["status"] = "ok"
            else:
                exp_adapt["actual"] = False
                exp_adapt["status"] = "missing"
                entry["issues"].append(f"Адаптация завершена {_fmt_d(d['end'])}, не выставлена в акте")
                issues.append({"well": wkey, "type": "adaptation_missing",
                               "msg": f"Скв {wkey}: адаптация завершена {_fmt_d(d['end'])}, не в акте"})
            entry["adaptation"] = exp_adapt
        elif wkey in actual_adapt:
            # В акте есть, но не ожидалось (возможно из другого месяца)
            entry["adaptation"] = {"expected": False, "actual": True, "status": "extra",
                                   "note": "В акте, но адаптация не завершена в этом месяце"}

        # Оптимизация
        if wkey in opt_expected:
            intervals = opt_expected[wkey]["intervals"]
            # intervals уже содержат ФАКТИЧЕСКИЙ последний день (правило _last_status_day
            # в financial_act._opt_by_well) — считаем календарно включительно, как в акте
            exp_days = sum((e - s).days + 1 for s, e in intervals)
            period_str = ", ".join(f"{_fmt_d(s)}-{_fmt_d(e)}" for s, e in intervals)
            exp_opt = {"expected": True, "period": period_str, "expected_days": exp_days}
            if wkey in actual_opt:
                actual_days = actual_opt[wkey]
                exp_opt["actual"] = True
                exp_opt["actual_days"] = actual_days
                if actual_days == exp_days:
                    exp_opt["status"] = "ok"
                else:
                    exp_opt["status"] = "mismatch"
                    entry["issues"].append(f"Оптимизация: ожидалось {exp_days} дн., в акте {actual_days} дн.")
                    issues.append({"well": wkey, "type": "optimization_mismatch",
                                   "msg": f"Скв {wkey}: оптимизация {exp_days} дн. ожид., {actual_days} дн. факт"})
            else:
                exp_opt["actual"] = False
                exp_opt["status"] = "missing"
                entry["issues"].append(f"Оптимизация {exp_days} дн. не выставлена в акте")
                issues.append({"well": wkey, "type": "optimization_missing",
                               "msg": f"Скв {wkey}: оптимизация {exp_days} дн. не в акте"})
            entry["optimization"] = exp_opt
        elif wkey in actual_opt:
            entry["optimization"] = {"expected": False, "actual": True, "actual_days": actual_opt[wkey],
                                     "status": "extra", "note": "В акте, но оптимизация не ожидалась"}

        wells_list.append(entry)

    return {
        "year": year,
        "month": month,
        "act": {"id": act.id, "doc_number": act.doc_number} if act else None,
        "wells": wells_list,
        "issues": issues,
        "summary": {
            "total_wells": len(wells_list),
            "with_issues": sum(1 for w in wells_list if w["issues"]),
            "adaptation_expected": len(adapt_expected),
            "adaptation_in_act": len(actual_adapt),
            "optimization_expected": len(opt_expected),
            "optimization_in_act": len(actual_opt),
        }
    }


# ─────────────────────── экспорт актов в папку ───────────────────────

def browse_directories(path: str) -> dict:
    """Список подпапок для UI-браузера каталогов (выбор папки экспорта).
    Без auth — вызывающий роутер отвечает за проверку доступа."""
    base = Path(path).resolve()
    if not base.exists():
        # Попробуем родительскую
        base = base.parent
        if not base.exists():
            base = Path.home()

    dirs = []
    try:
        for entry in sorted(base.iterdir()):
            if entry.is_dir() and not entry.name.startswith('.'):
                dirs.append({
                    "name": entry.name,
                    "path": str(entry),
                })
    except PermissionError:
        pass

    return {
        "current": str(base),
        "parent": str(base.parent) if base.parent != base else None,
        "dirs": dirs[:50],  # Ограничение
    }


# Типы документов, чья папка НЕ зависит от этапа скважины на дату документа —
# это КАЛЕНДАРНЫЕ акты: финансовый акт/СФ объединяют несколько скважин и
# этапов сразу за месяц, акт дозирования реагентов ведётся по календарному
# месяцу. Все остальные типы (включая well_stage_accept/well_stage_return,
# equipment_install/equipment_remove, work_plan, daily_report_*) — по дате.
# Смысловые группы папок выгрузки (по просьбе оператора — без этапов скважины
# и без подпапки на каждый тип документа). Внутри группы: PDF/ и DOC/.
_DOC_GROUP_FOLDER = {
    "well_acceptance": "Акты приёма-передачи",
    "well_transfer": "Акты приёма-передачи",
    "well_stage_accept": "Акты приёма-передачи",
    "well_stage_return": "Акты приёма-передачи",
    "well_service_start": "Акты приёма-передачи",
    "work_plan": "План работ",
    "reagent_expense": "Акт расхода реагентов",
    "reagent_dosing_monthly": "Акт расхода реагентов",
    "financial_act": "Финансовые акты",
    "financial_invoice": "Финансовые акты",
}

_STATIC_STAGE_FOLDER = {
    "financial_act": "финансовые_акты",
    "financial_invoice": "финансовые_акты",
    "reagent_expense": "реагенты",
}

# Папка по названию этапа (WellStatus.status → имя подпапки экспорта)
_STAGE_DIR_NAME = {
    "Наблюдение": "наблюдение",
    "Адаптация": "адаптация",
    "Оптимизация": "оптимизация",
}

# Символы, запрещённые в именах файлов/папок (Windows-safe — оператор может
# открыть выгрузку на Windows-шаре)
_UNSAFE_NAME_CHARS = str.maketrans({c: "_" for c in '/\\:*?"<>|'})


def _safe_folder_name(name: str | None) -> str:
    """DocumentType.name_ru → безопасное имя подпапки (уровень «тип документа»)."""
    s = (name or "").translate(_UNSAFE_NAME_CHARS).strip()
    return s or "Прочее"


def _doc_ref_date(doc: Document) -> date | None:
    """Дата документа для привязки к этапу скважины (экспорт по папкам,
    поиск дубликатов).

    Приоритет источников:
      1. `meta.act_date` — фактическая дата события/акта. Заполняется на
         создании для well_acceptance/well_transfer/well_stage_accept/
         well_stage_return (`documents_well_handover.py`) и для
         equipment_install/equipment_remove (`equipment_documents.py`) —
         самый точный источник для актов, привязанных к конкретному дню.
      2. `period_start` — начало периода документа (если период задан явными
         датами).
      3. `period_year`/`period_month` — 1-е число месяца периода (акты без
         точной даты, только месяц: financial_act/financial_invoice/
         reagent_expense).
      4. `created_at.date()` — последний резерв: дата создания в системе.
         Может отличаться от факта (акт вносят задним числом), но лучше,
         чем не классифицировать документ вовсе — `created_at` заполнен
         всегда (NOT NULL, default=datetime.now).
    """
    meta = doc.meta or {}
    raw = meta.get("act_date")
    if raw:
        try:
            return date.fromisoformat(str(raw)[:10])
        except ValueError:
            pass
    if doc.period_start:
        return doc.period_start
    if doc.period_year and doc.period_month:
        return date(doc.period_year, doc.period_month, 1)
    if doc.created_at:
        return doc.created_at.date()
    return None


# ─────────────────────── чек-лист оператора (печать/подпись) ───────────────────────

# Короткая формулировка назначения по коду типа документа — в БД
# DocumentType.description пустой, поэтому задаём словарём в коде.
_DOC_PURPOSE = {
    "well_acceptance": "Приём скважины в работу",
    "well_transfer": "Передача скважины",
    "well_service_start": "Приём скважины на обслуживание",
    "well_stage_accept": "Приём скважины на этап",
    "well_stage_return": "Возврат скважины с этапа",
    "equipment_install": "Монтаж оборудования",
    "equipment_remove": "Демонтаж оборудования",
    "reagent_expense": "Учёт расхода реагентов за месяц",
    "work_plan": "План работ по скважине",
    "daily_report_all": "Суточный рапорт по всем скважинам",
    "daily_report_well": "Суточный рапорт по скважине",
    "financial_act": "Акт выполненных работ за месяц",
    "financial_invoice": "Счёт-фактура за месяц",
}

_STATUS_RU = {
    "draft": "черновик", "generated": "создан", "signed": "подписан",
    "sent": "отправлен", "archived": "архив", "cancelled": "отменён",
}


def get_well_checklist(db: Session, well_id: int) -> dict:
    """Чек-лист документов скважины: перечень актов + отметки
    «распечатано»/«подписано». Only-read по документам, отметки — из
    document_checklist (upsert через set_document_checklist_mark)."""
    from backend.models.wells import Well
    from backend.models.document_checklist import DocumentChecklist

    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return {"well_id": well_id, "well_number": None, "documents": [],
                "summary": {"total": 0, "printed": 0, "signed": 0}}

    docs = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(Document.well_id == well_id, Document.deleted_at.is_(None))
        .all()
    )
    doc_ids = [d.id for d in docs]
    marks = {
        m.document_id: m
        for m in (db.query(DocumentChecklist)
                  .filter(DocumentChecklist.document_id.in_(doc_ids)).all())
    } if doc_ids else {}

    rows = []
    for d in docs:
        m = marks.get(d.id)
        ref_date = _doc_ref_date(d)
        rows.append({
            "document_id": d.id,
            "doc_number": d.doc_number,
            "doc_date": ref_date.isoformat() if ref_date else None,
            "doc_date_fmt": _fmt_d(ref_date),
            "type_code": d.doc_type.code if d.doc_type else None,
            "type_name": d.doc_type.name_ru if d.doc_type else "",
            "purpose": _DOC_PURPOSE.get(d.doc_type.code if d.doc_type else "", ""),
            "status": d.status,
            "status_ru": _STATUS_RU.get(d.status, d.status or ""),
            "printed": bool(m.printed) if m else False,
            "printed_at": m.printed_at.isoformat() if m and m.printed_at else None,
            "signed": bool(m.signed) if m else False,
            "signed_at": m.signed_at.isoformat() if m and m.signed_at else None,
        })
    rows.sort(key=lambda r: r["doc_date"] or "")

    total = len(rows)
    printed = sum(1 for r in rows if r["printed"])
    signed = sum(1 for r in rows if r["signed"])
    return {
        "well_id": well_id,
        "well_number": str(well.number) if well.number else well.name,
        "documents": rows,
        "summary": {"total": total, "printed": printed, "signed": signed},
    }


def set_document_checklist_mark(db: Session, document_id: int, printed: bool | None,
                                signed: bool | None, updated_by: int | None) -> dict:
    """Upsert отметки «распечатано»/«подписано» по документу.
    `printed`/`signed` = None — поле не трогаем (частичное обновление)."""
    from backend.models.document_checklist import DocumentChecklist

    doc = (db.query(Document)
          .filter(Document.id == document_id, Document.deleted_at.is_(None)).first())
    if not doc:
        raise ValueError("Документ не найден")

    m = db.query(DocumentChecklist).filter(DocumentChecklist.document_id == document_id).first()
    if not m:
        m = DocumentChecklist(document_id=document_id)
        db.add(m)
    now = datetime.now()
    if printed is not None:
        m.printed = printed
        m.printed_at = now if printed else None
    if signed is not None:
        m.signed = signed
        m.signed_at = now if signed else None
    m.updated_by = updated_by
    db.commit()
    db.refresh(m)
    return {
        "document_id": document_id,
        "printed": m.printed,
        "printed_at": m.printed_at.isoformat() if m.printed_at else None,
        "signed": m.signed,
        "signed_at": m.signed_at.isoformat() if m.signed_at else None,
    }


# № акта, дата, тип, назначение, распечатано, подписано, комментарий.
# Ширина № акта — 22: номера вида «АРР-W48-2026-01-005» иначе обрезаются
# многоточием, а по обрезанному номеру документ на бумаге не найти.
# Колонка «статус» (черновик/создан/…) убрана по требованию заказчика —
# неинформативна оператору на бумаге; вместо неё пустая «комментарий» под
# рукописную заметку (~25 знаков).
_CHECKLIST_COL_WIDTHS = (22, 12, 28, 32, 13, 11, 25)


def _trunc(s: str | None, width: int) -> str:
    s = s or ""
    return s if len(s) <= width else s[:max(0, width - 1)] + "…"


def _fmt_checklist_row(number: str, date_s: str, type_name: str, purpose: str,
                       printed: str, signed: str, comment: str = "") -> str:
    w1, w2, w3, w4, w5, w6, w7 = _CHECKLIST_COL_WIDTHS
    return (f"{_trunc(number, w1):<{w1}}  {date_s:<{w2}}  {_trunc(type_name, w3):<{w3}}  "
            f"{_trunc(purpose, w4):<{w4}}  {printed:<{w5}}  {signed:<{w6}}  "
            f"{comment:<{w7}}")


def _build_well_checklist_text(db: Session, well_id: int, well_number: str) -> str:
    """ЧЕК-ЛИСТ.txt по скважине — та же таблица, что на вкладке «Чек-лист»,
    с текущими отметками на момент выгрузки. Кладётся в корень папки
    скважины при экспорте (см. export_documents_to_folder)."""
    data = get_well_checklist(db, well_id)
    lines: list[str] = [
        f"ЧЕК-ЛИСТ ДОКУМЕНТОВ · СКВАЖИНА № {well_number}",
        f"Сформировано: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
    ]
    docs = data["documents"]
    if not docs:
        lines.append("(нет документов по скважине)")
        return "\n".join(lines) + "\n"

    header = _fmt_checklist_row("№ акта", "дата", "тип", "назначение",
                                "распечатано", "подписано", "комментарий")
    lines.append(header)
    lines.append("-" * len(header))
    for d in docs:
        printed_mark = "[x]" if d["printed"] else "[ ]"
        signed_mark = "[x]" if d["signed"] else "[ ]"
        lines.append(_fmt_checklist_row(
            d["doc_number"] or f"#{d['document_id']}", d["doc_date_fmt"] or "—",
            d["type_name"], d["purpose"], printed_mark, signed_mark, ""))

    s = data["summary"]
    lines.append("")
    lines.append(f"Итого: {s['total']} · распечатано {s['printed']} из {s['total']} · "
                f"подписано {s['signed']} из {s['total']}")
    return "\n".join(lines) + "\n"


def _set_landscape(docx_obj) -> None:
    """Альбомная ориентация — для docx с широкими таблицами (чек-лист, обходной лист)."""
    from docx.enum.section import WD_ORIENT
    from docx.shared import Cm
    sect = docx_obj.sections[0]
    sect.orientation = WD_ORIENT.LANDSCAPE
    sect.page_width, sect.page_height = sect.page_height, sect.page_width
    # По умолчанию поля 3.2 см с каждой стороны — на альбомной A4 остаётся
    # 21.5 см, и широкая таблица всё равно жмётся с переносами. Ужимаем.
    sect.left_margin = sect.right_margin = Cm(1.5)
    sect.top_margin = sect.bottom_margin = Cm(1.5)


def _docx_bold_header(table, headers: list[str]) -> None:
    for c, txt in zip(table.rows[0].cells, headers):
        c.paragraphs[0].add_run(txt).bold = True


def _build_well_checklist_docx(db: Session, well_id: int, well_number: str):
    """ЧЕК-ЛИСТ.docx — то же содержимое, что `_build_well_checklist_text`,
    таблицей Word (границы + жирная шапка) для печати оператором."""
    from docx import Document as Docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    data = get_well_checklist(db, well_id)
    doc = Docx()
    _set_landscape(doc)
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    h.add_run(f"ЧЕК-ЛИСТ ДОКУМЕНТОВ · СКВАЖИНА № {well_number}").bold = True
    doc.add_paragraph(f"Сформировано: {datetime.now().strftime('%d.%m.%Y %H:%M')}")

    docs = data["documents"]
    if not docs:
        doc.add_paragraph("(нет документов по скважине)")
        return doc

    headers = ["№ акта", "дата", "тип", "назначение", "распечатано", "подписано", "комментарий"]
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    _docx_bold_header(table, headers)
    for row in docs:
        cells = table.add_row().cells
        printed_mark = "[x]" if row["printed"] else "[ ]"
        signed_mark = "[x]" if row["signed"] else "[ ]"
        vals = [row["doc_number"] or f"#{row['document_id']}", row["doc_date_fmt"] or "—",
                row["type_name"], row["purpose"], printed_mark, signed_mark, ""]
        for cell, v in zip(cells, vals):
            cell.paragraphs[0].add_run(v)

    s = data["summary"]
    doc.add_paragraph()
    doc.add_paragraph(
        f"Итого: {s['total']} · распечатано {s['printed']} из {s['total']} · "
        f"подписано {s['signed']} из {s['total']}")
    return doc


def _resolve_well_stage(db: Session, well_id: int, on_date: date) -> str | None:
    """Этап скважины (см. STAGES) на конкретную дату документа.

    Правило дня перехода — ТО ЖЕ, что в financial_act.py (`_last_status_day`/
    `_load_transition_starts`, логика НЕ дублируется здесь): день, в который
    начался следующий статус той же скважины, целиком принадлежит новому
    статусу, даже если `dt_end` предыдущего зафиксирован в тот же день.

    Возвращает None, если на дату нет статуса из STAGES — перерыв
    («Простой»/«Не обслуживается») или в WellStatus вообще нет записи на
    эту дату.
    """
    day_start = datetime.combine(on_date, time.min)
    day_end = datetime.combine(on_date, time.max)
    transition_starts = _load_transition_starts(db, day_start, day_end)
    statuses = (
        db.query(WellStatus)
        .filter(WellStatus.well_id == well_id)
        .filter(WellStatus.dt_start <= day_end)
        .filter(sa.or_(WellStatus.dt_end.is_(None), WellStatus.dt_end >= day_start))
        .order_by(WellStatus.dt_start.asc())
        .all()
    )
    for st in statuses:
        start = st.dt_start.date()
        last_day = _last_status_day(well_id, st.dt_end, on_date, transition_starts)
        if start <= on_date <= last_day:
            return st.status if st.status in STAGES else None
    return None


def _normalize_export_path(raw: str) -> Path:
    """Путь папки назначения из формы → абсолютный Path.

    Оператор часто вставляет путь в кавычках/апострофах (так его копирует
    Finder и терминал): `'/Users/.../Акты и СФ'/Автовыгрузка`. Ведущий апостроф
    делает путь ОТНОСИТЕЛЬНЫМ, и файлы молча уезжают в рабочий каталог сервера
    (в папку с именем `'`), хотя отчёт рапортует «выгружено». Поэтому: снимаем
    кавычки, раскрываем `~`, и требуем абсолютный путь.
    """
    s = (raw or "").replace('"', "").replace("'", "").strip()
    if not s:
        raise ValueError("Путь не указан")
    p = Path(s).expanduser()
    if not p.is_absolute():
        raise ValueError(f"Нужен абсолютный путь (начинается с /), получено: {raw!r}")
    return p


_STAGE_REPORT_COL_WIDTHS = (10, 14, 14, 16, 7)  # скважина, этап, начало, окончание, суток


def _fmt_stage_row(well: str, stage: str, start: str, end: str, days) -> str:
    w1, w2, w3, w4, w5 = _STAGE_REPORT_COL_WIDTHS
    return f"{well:<{w1}}  {stage:<{w2}}  {start:<{w3}}  {end:<{w4}}  {days:>{w5}}"


def _build_well_stage_intervals(db: Session) -> dict[str, list[dict]]:
    """Все интервалы этапов (Наблюдение/Адаптация/Оптимизация) по скважинам.

    Длительность — по правилу «дня перехода» (переиспользуем `_last_status_day` /
    `_load_transition_starts` из `financial_act.py` — формулу НЕ дублируем,
    см. CODEMAP/память `project_act_days_counting`).
    """
    today = date.today()

    rows = (
        db.query(WellStatus, Well.number)
        .join(Well, Well.id == WellStatus.well_id)
        .filter(WellStatus.status.in_(STAGES))
        .order_by(Well.number.asc(), WellStatus.dt_start.asc())
        .all()
    )
    if not rows:
        return {}

    dt_from = min(st.dt_start for st, _ in rows)
    dt_to = datetime.combine(today, time.max)
    transition_starts = _load_transition_starts(db, dt_from, dt_to)

    by_well: dict[str, list[dict]] = {}
    for st, well_no in rows:
        # Битая запись (конец раньше начала) — пропускаем, как в _get_all_wells_with_cycles
        if st.dt_start and st.dt_end and st.dt_end < st.dt_start:
            continue
        start = st.dt_start.date()
        ongoing = st.dt_end is None
        end = today if ongoing else _last_status_day(st.well_id, st.dt_end, today, transition_starts)
        days = (end - start).days + 1
        by_well.setdefault(str(well_no).strip(), []).append({
            "stage": st.status, "start": start, "end": end,
            "ongoing": ongoing, "days": days,
        })
    return by_well


def _stage_report_sections(by_well: dict[str, list[dict]]) -> dict[str, list[str]]:
    """Скважины по разделам ТЗ (Часть C): группировка по набору пройденных этапов."""
    def sort_key(wnum: str):
        try:
            return (0, int(wnum))
        except ValueError:
            return (1, wnum)

    group1, group2, group3 = [], [], []
    for wnum in sorted(by_well.keys(), key=sort_key):
        stages_present = {e["stage"] for e in by_well[wnum]}
        has_obs = "Наблюдение" in stages_present
        has_adapt = "Адаптация" in stages_present
        has_opt = "Оптимизация" in stages_present
        if has_obs and has_adapt and has_opt:
            group1.append(wnum)
        elif has_obs and has_adapt and not has_opt:
            group2.append(wnum)
        elif has_obs and not has_adapt and not has_opt:
            group3.append(wnum)
        # прочие сочетания (например, «Адаптация» без «Наблюдения») в разделы
        # ТЗ не укладываются — сознательно не включаем (нет такого раздела в ТЗ)
    return {"group1": group1, "group2": group2, "group3": group3}


def _build_stage_report_text(db: Session) -> str:
    """Текстовый отчёт ЭТАПЫ_СКВАЖИН.txt (Часть C ТЗ doc-control export)."""
    by_well = _build_well_stage_intervals(db)
    sections = _stage_report_sections(by_well)

    def sort_key(wnum: str):
        try:
            return (0, int(wnum))
        except ValueError:
            return (1, wnum)

    # Приоритетные акты: все скважины с адаптацией (разделы 1 и 2)
    priority = sorted(set(sections["group1"]) | set(sections["group2"]), key=sort_key)

    lines: list[str] = [
        "ЭТАПЫ СКВАЖИН",
        f"Сформировано: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
    ]

    def add_section(title: str, well_list: list[str]):
        lines.append("=" * 70)
        lines.append(title)
        lines.append("=" * 70)
        if not well_list:
            lines.append("(нет скважин)")
            lines.append("")
            return
        lines.append(_fmt_stage_row("скважина", "этап", "дата начала", "дата окончания", "суток"))
        lines.append("-" * 70)
        for wnum in well_list:
            for e in by_well[wnum]:
                end_str = "по н.в." if e["ongoing"] else e["end"].strftime("%d.%m.%Y")
                lines.append(_fmt_stage_row(
                    wnum, e["stage"], e["start"].strftime("%d.%m.%Y"), end_str, e["days"]))
        lines.append("")

    add_section("1. НАБЛЮДЕНИЕ + АДАПТАЦИЯ + ОПТИМИЗАЦИЯ", sections["group1"])
    add_section("2. ТОЛЬКО НАБЛЮДЕНИЕ + АДАПТАЦИЯ", sections["group2"])
    add_section("3. ТОЛЬКО НАБЛЮДЕНИЕ", sections["group3"])
    add_section("4. ПРИОРИТЕТНЫЕ АКТЫ (скважины с адаптацией)", priority)

    return "\n".join(lines) + "\n"


def _build_stage_report_docx(db: Session):
    """ЭТАПЫ_СКВАЖИН.docx — то же содержимое, что `_build_stage_report_text`,
    таблицами Word по разделам (для печати)."""
    from docx import Document as Docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    by_well = _build_well_stage_intervals(db)
    sections = _stage_report_sections(by_well)

    def sort_key(wnum: str):
        try:
            return (0, int(wnum))
        except ValueError:
            return (1, wnum)

    priority = sorted(set(sections["group1"]) | set(sections["group2"]), key=sort_key)

    doc = Docx()
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    h.add_run("ЭТАПЫ СКВАЖИН").bold = True
    doc.add_paragraph(f"Сформировано: {datetime.now().strftime('%d.%m.%Y %H:%M')}")

    def add_section(title: str, well_list: list[str]):
        doc.add_paragraph()
        doc.add_paragraph().add_run(title).bold = True
        if not well_list:
            doc.add_paragraph("(нет скважин)")
            return
        headers = ["скважина", "этап", "дата начала", "дата окончания", "суток"]
        table = doc.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        _docx_bold_header(table, headers)
        for wnum in well_list:
            for e in by_well[wnum]:
                end_str = "по н.в." if e["ongoing"] else e["end"].strftime("%d.%m.%Y")
                cells = table.add_row().cells
                vals = [wnum, e["stage"], e["start"].strftime("%d.%m.%Y"), end_str, str(e["days"])]
                for cell, v in zip(cells, vals):
                    cell.paragraphs[0].add_run(v)

    add_section("1. НАБЛЮДЕНИЕ + АДАПТАЦИЯ + ОПТИМИЗАЦИЯ", sections["group1"])
    add_section("2. ТОЛЬКО НАБЛЮДЕНИЕ + АДАПТАЦИЯ", sections["group2"])
    add_section("3. ТОЛЬКО НАБЛЮДЕНИЕ", sections["group3"])
    add_section("4. ПРИОРИТЕТНЫЕ АКТЫ (скважины с адаптацией)", priority)

    return doc


# ─────────────────────── обходной лист (документы на подпись) ───────────────────────

def _financial_wells_by_period(db: Session, y_from: int, m_from: int,
                               y_to: int, m_to: int) -> set[str]:
    """Скважины из финансовых актов/СФ за диапазон отчётных месяцев включительно.

    Нужен отдельный обходной лист «под деньги»: подписать полный цикл актов
    только по тем скважинам, что реально попали в финансовые акты за период.
    """
    start, end = y_from * 12 + m_from, y_to * 12 + m_to
    rows = (
        db.query(DocumentItem.well_number, Document.period_year, Document.period_month)
        .join(Document, Document.id == DocumentItem.document_id)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code.in_(("financial_act", "financial_invoice")),
                Document.deleted_at.is_(None),
                DocumentItem.well_number.isnot(None))
        .distinct()
        .all()
    )
    out = set()
    for well, y, m in rows:
        if not (well and y and m):
            continue
        if start <= y * 12 + m <= end:
            out.add(str(well).strip())
    return out


def _financial_wells(db: Session) -> set[str]:
    """Скважины, фигурирующие в финансовых актах/СФ.

    Источник — `DocumentItem.well_number` построчно (а не `meta.wells` акта):
    гарантированно соответствует строкам, реально попавшим в акт, и работает
    одинаково для financial_act и financial_invoice (СФ копирует строки акта
    1:1, см. `create_invoice_from_act` в financial_act.py).
    """
    rows = (
        db.query(DocumentItem.well_number)
        .join(Document, Document.id == DocumentItem.document_id)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code.in_(("financial_act", "financial_invoice")),
                Document.deleted_at.is_(None),
                DocumentItem.well_number.isnot(None))
        .distinct()
        .all()
    )
    return {str(r[0]).strip() for r in rows if r[0]}


_ROUND_SHEET_COL_WIDTHS = (4, 22, 12, 30, 16, 18)  # №, № акта, дата, тип документа, подпись, дата подписания


def _fmt_round_row(idx: str, number: str, date_s: str, type_name: str,
                   sig: str, sig_date: str) -> str:
    w1, w2, w3, w4, w5, w6 = _ROUND_SHEET_COL_WIDTHS
    return (f"{idx:<{w1}}  {_trunc(number, w2):<{w2}}  {date_s:<{w3}}  "
            f"{_trunc(type_name, w4):<{w4}}  {sig:<{w5}}  {sig_date:<{w6}}")


def _build_round_sheet_text(db: Session, wells: list[tuple[str, int]],
                            fin_wells: set[str]) -> str:
    """ОБХОДНОЙ_ЛИСТ.txt — по каждой скважине список документов для
    подписания с пустыми клетками под подпись/дату подписания. Основная
    часть — только скважины из финансовых актов/СФ (`_financial_wells`);
    остальные — отдельным разделом в конце («Прочие скважины»).
    """
    main_wells = [(n, wid) for n, wid in wells if n in fin_wells]
    other_wells = [(n, wid) for n, wid in wells if n not in fin_wells]

    lines: list[str] = [
        "ОБХОДНОЙ ЛИСТ",
        f"Сформировано: {datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
    ]

    def add_well(well_number: str, well_id: int):
        docs = get_well_checklist(db, well_id)["documents"]
        lines.append(f"Скважина № {well_number}")
        header = _fmt_round_row("№", "№ акта", "дата", "тип документа",
                                "подпись", "дата подписания")
        lines.append(header)
        lines.append("-" * len(header))
        if not docs:
            lines.append("(нет документов по скважине)")
        for i, d in enumerate(docs, start=1):
            lines.append(_fmt_round_row(
                str(i), d["doc_number"] or f"#{d['document_id']}",
                d["doc_date_fmt"] or "—", d["type_name"], "", ""))
        lines.append("")
        lines.append("=" * len(header))
        lines.append("")

    for well_number, well_id in main_wells:
        add_well(well_number, well_id)

    if other_wells:
        lines.append("=" * 70)
        lines.append("ПРОЧИЕ СКВАЖИНЫ (НЕ В ФИНАНСОВЫХ АКТАХ)")
        lines.append("=" * 70)
        lines.append("")
        for well_number, well_id in other_wells:
            add_well(well_number, well_id)

    return "\n".join(lines) + "\n"


def _build_round_sheet_docx(db: Session, wells: list[tuple[str, int]],
                            fin_wells: set[str]):
    """ОБХОДНОЙ_ЛИСТ.docx — то же содержимое, что `_build_round_sheet_text`,
    одна скважина = один лист (разрыв страницы), чтобы пускать по рукам."""
    from docx import Document as Docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    main_wells = [(n, wid) for n, wid in wells if n in fin_wells]
    other_wells = [(n, wid) for n, wid in wells if n not in fin_wells]

    doc = Docx()
    _set_landscape(doc)
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    h.add_run("ОБХОДНОЙ ЛИСТ").bold = True
    doc.add_paragraph(f"Сформировано: {datetime.now().strftime('%d.%m.%Y %H:%M')}")

    headers = ["№", "№ акта", "дата", "тип документа", "подпись", "дата подписания"]
    # Явные ширины: без них Word тянет колонки по содержимому и заголовки
    # («дата подписания», «тип документа») переносятся на две строки.
    # Сумма 24.9 см = полоса набора альбомной A4 (27.9) минус поля 1.5+1.5.
    # Самые длинные значения: номер «АРР-W13-2026-05-001» (19 знаков) и тип
    # «Акт приёма скважины на этап» (27) — им отданы широкие колонки, чтобы
    # строки не переносились; под подпись остаётся достаточно места.
    col_widths_cm = [0.8, 5.4, 2.2, 8.5, 4.0, 4.0]
    written = [False]  # хоть одна скважина уже выведена (для разрыва страницы)

    def _fix_widths(table):
        from docx.shared import Cm, Pt
        from docx.oxml.ns import qn
        from docx.oxml import OxmlElement
        table.autofit = False
        # Без tblLayout=fixed Word/LibreOffice пересчитывают ширины по
        # содержимому и игнорируют заданные — длинные типы документов
        # («Акт демонтажа оборудования») уезжают на вторую строку.
        tblPr = table._tbl.tblPr
        layout = OxmlElement("w:tblLayout")
        layout.set(qn("w:type"), "fixed")
        tblPr.append(layout)
        # python-docx пишет ширины ячеек, но НЕ обновляет tblGrid. Word читает
        # ячейки и показывает верно, а LibreOffice считает по сетке — колонки
        # разъезжаются. Синхронизируем сетку с заданными ширинами.
        grid = table._tbl.find(qn("w:tblGrid"))
        if grid is not None:
            for col, w in zip(grid.findall(qn("w:gridCol")), col_widths_cm):
                col.set(qn("w:w"), str(int(Cm(w).twips)))
        for row in table.rows:
            for cell, w in zip(row.cells, col_widths_cm):
                cell.width = Cm(w)
                # 9pt — гарантия, что «Акт приёма скважины на этап» и длинные
                # номера актов встают в одну строку.
                for p in cell.paragraphs:
                    for r in p.runs:
                        r.font.size = Pt(9)

    def add_well(well_number: str, well_id: int):
        if written[0]:
            doc.add_page_break()
        written[0] = True
        docs = get_well_checklist(db, well_id)["documents"]
        p = doc.add_paragraph()
        p.add_run(f"Скважина № {well_number}").bold = True
        table = doc.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        _docx_bold_header(table, headers)
        if not docs:
            row = table.add_row().cells
            row[0].merge(row[len(headers) - 1])
            row[0].paragraphs[0].add_run("(нет документов по скважине)")
            _fix_widths(table)
            return
        for i, doc_row in enumerate(docs, start=1):
            cells = table.add_row().cells
            vals = [str(i), doc_row["doc_number"] or f"#{doc_row['document_id']}",
                    doc_row["doc_date_fmt"] or "—", doc_row["type_name"], "", ""]
            for cell, v in zip(cells, vals):
                cell.paragraphs[0].add_run(v)
        _fix_widths(table)

    for well_number, well_id in main_wells:
        add_well(well_number, well_id)

    if other_wells:
        if written[0]:
            doc.add_page_break()
        written[0] = False
        p = doc.add_paragraph()
        p.add_run("ПРОЧИЕ СКВАЖИНЫ (НЕ В ФИНАНСОВЫХ АКТАХ)").bold = True
        for well_number, well_id in other_wells:
            add_well(well_number, well_id)

    return doc


_ROUND_SHEET_XLSX_HEADERS = ["№", "№ акта", "дата", "тип документа",
                            "распечатано", "подписано", "комментарий"]


def _build_round_sheet_xlsx(db: Session, wells: list[tuple[str, int]]):
    """ОБХОДНОЙ_ЛИСТ.xlsx — рабочий файл контроля подписания.

    Три уровня:
      • «СВОДКА» — строка на скважину: всего / распечатано / подписано /
        осталось / готовность с полосой прогресса и ссылкой на вкладку;
      • вкладка на КАЖДУЮ скважину — её документы с отметками и мини-итогом;
      • «ВСЕ ДОКУМЕНТЫ» — сплошной список с объединённой ячейкой номера
        скважины и чередующейся заливкой, чтобы блоки различались глазом.

    Отметка — ячейка со значением ☐/☑ (выпадающий список). Настоящие
    Excel-контролы openpyxl не умеет; ☑ считается формулами COUNTIF и
    подсвечивается зелёным, что для контроля равнозначно.
    """
    import re as _re
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.formatting.rule import CellIsRule, DataBarRule

    OFF, ON = "\u2610", "\u2611"          # ☐ ☑
    HEAD_BG = "0F766E"
    thin = Side(style="thin", color="B7C3C9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    h_font = Font(bold=True, size=10, color="FFFFFF")
    b_font = Font(bold=True, size=10)
    center = Alignment(horizontal="center", vertical="center")
    green = PatternFill("solid", fgColor="C6F6D5")
    band = PatternFill("solid", fgColor="F1F5F9")
    warn = PatternFill("solid", fgColor="FEF3C7")

    def head(ws, row, titles, start_col=1):
        for i, t in enumerate(titles):
            c = ws.cell(row=row, column=start_col + i, value=t)
            c.font, c.fill, c.alignment, c.border = h_font, PatternFill("solid", fgColor=HEAD_BG), center, border

    def sheet_title(well_number: str) -> str:
        return _re.sub(r"[\\/*?:\[\]]", "_", f"Скв {well_number}")[:31]

    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "СВОДКА"

    data = []  # (well, title, docs)
    for well_number, well_id in wells:
        docs = get_well_checklist(db, well_id)["documents"]
        if docs:
            data.append((well_number, sheet_title(well_number), docs))

    # ── вкладка на каждую скважину ─────────────────────────────────────────
    for well_number, title, docs in data:
        ws = wb.create_sheet(title)
        t = ws.cell(row=1, column=1, value=f"Скважина № {well_number}")
        t.font = Font(bold=True, size=13)
        ws.cell(row=2, column=1, value="всего").font = b_font
        ws.cell(row=2, column=3, value="распечатано").font = b_font
        ws.cell(row=2, column=5, value="подписано").font = b_font
        ws.cell(row=2, column=7, value="осталось").font = b_font
        # строка 3 — числа мини-итога (на них ссылается СВОДКА),
        # строка 5 — шапка таблицы, данные с 6-й.
        hdr_row = 5
        first_data, last = hdr_row + 1, hdr_row + len(docs)
        ws.cell(row=3, column=1, value=len(docs)).font = b_font
        ws.cell(row=3, column=3,
                value=f'=COUNTIF(E{first_data}:E{last},"{ON}")').font = b_font
        ws.cell(row=3, column=5,
                value=f'=COUNTIF(F{first_data}:F{last},"{ON}")').font = b_font
        ws.cell(row=3, column=7,
                value=f'={len(docs)}-COUNTIF(F{first_data}:F{last},"{ON}")').font = b_font
        head(ws, hdr_row, ["№", "№ акта", "дата", "тип документа",
                           "распечатан", "подписан", "комментарий"])
        r = hdr_row + 1
        for i, d in enumerate(docs, 1):
            vals = [i, d["doc_number"] or f"#{d['document_id']}", d["doc_date_fmt"] or "",
                    d["type_name"] or "", OFF, OFF, ""]
            for c, v in enumerate(vals, 1):
                cell = ws.cell(row=r, column=c, value=v)
                cell.border = border
                if c in (1, 3, 5, 6):
                    cell.alignment = center
            r += 1
        last = r - 1
        dv = DataValidation(type="list", formula1=f'"{OFF},{ON}"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"E{hdr_row+1}:F{last}")
        ws.conditional_formatting.add(
            f"E{hdr_row+1}:F{last}",
            CellIsRule(operator="equal", formula=[f'"{ON}"'], fill=green))
        for col, w in ((1, 5), (2, 23), (3, 12), (4, 32), (5, 12), (6, 11), (7, 28)):
            ws.column_dimensions[get_column_letter(col)].width = w
        ws.freeze_panes = f"A{hdr_row+1}"
        ws.auto_filter.ref = f"A{hdr_row}:G{last}"

    # ── СВОДКА ─────────────────────────────────────────────────────────────
    head(ws_sum, 1, ["Скважина", "всего", "распечатано", "подписано",
                     "осталось", "готово, %", "перейти"])
    r = 2
    for well_number, title, docs in data:
        n = len(docs)
        last = 4 + n - 1
        wn = int(well_number) if str(well_number).isdigit() else well_number
        ws_sum.cell(row=r, column=1, value=wn).border = border
        ws_sum.cell(row=r, column=2, value=n).border = border
        ws_sum.cell(row=r, column=3, value=f"='{title}'!C3").border = border
        ws_sum.cell(row=r, column=4, value=f"='{title}'!E3").border = border
        ws_sum.cell(row=r, column=5, value=f"=B{r}-D{r}").border = border
        pct = ws_sum.cell(row=r, column=6, value=f"=IF(B{r}=0,0,ROUND(D{r}/B{r}*100,0))")
        pct.number_format, pct.border = "0", border
        link = ws_sum.cell(row=r, column=7, value="открыть")
        link.hyperlink = f"#'{title}'!A1"
        link.font = Font(color="2563EB", underline="single")
        link.border = border
        for c in (1, 2, 3, 4, 5, 6):
            ws_sum.cell(row=r, column=c).alignment = center
        r += 1

    total_row = r
    ws_sum.cell(row=total_row, column=1, value="ВСЕГО").font = b_font
    for col in (2, 3, 4, 5):
        L = get_column_letter(col)
        c = ws_sum.cell(row=total_row, column=col, value=f"=SUM({L}2:{L}{r-1})")
        c.font, c.border, c.alignment = b_font, border, center
    c = ws_sum.cell(row=total_row, column=6,
                    value=f"=IF(B{total_row}=0,0,ROUND(D{total_row}/B{total_row}*100,0))")
    c.font, c.border, c.alignment, c.number_format = b_font, border, center, "0"

    if r > 2:
        ws_sum.conditional_formatting.add(
            f"F2:F{r-1}", DataBarRule(start_type="num", start_value=0,
                                      end_type="num", end_value=100, color="16A34A"))
        ws_sum.conditional_formatting.add(
            f"E2:E{r-1}", CellIsRule(operator="greaterThan", formula=["0"], fill=warn))
    for col, w in ((1, 12), (2, 9), (3, 14), (4, 12), (5, 11), (6, 12), (7, 11)):
        ws_sum.column_dimensions[get_column_letter(col)].width = w
    ws_sum.freeze_panes = "A2"

    # ── ВСЕ ДОКУМЕНТЫ ──────────────────────────────────────────────────────
    ws_all = wb.create_sheet("ВСЕ ДОКУМЕНТЫ")
    head(ws_all, 1, ["Скважина", "№ акта", "дата", "тип документа",
                     "распечатан", "подписан", "комментарий"])
    r = 2
    for idx, (well_number, title, docs) in enumerate(data):
        first = r
        wn = int(well_number) if str(well_number).isdigit() else well_number
        for d in docs:
            vals = [wn, d["doc_number"] or f"#{d['document_id']}", d["doc_date_fmt"] or "",
                    d["type_name"] or "", OFF, OFF, ""]
            for c, v in enumerate(vals, 1):
                cell = ws_all.cell(row=r, column=c, value=v)
                cell.border = border
                if c in (1, 3, 5, 6):
                    cell.alignment = center
                if idx % 2:                      # чередование блоков скважин
                    cell.fill = band
            r += 1
        if r - 1 > first:                        # объединяем номер скважины
            ws_all.merge_cells(start_row=first, start_column=1, end_row=r - 1, end_column=1)
            ws_all.cell(row=first, column=1).alignment = Alignment(
                horizontal="center", vertical="center")
            ws_all.cell(row=first, column=1).font = b_font
    last_all = r - 1
    if last_all >= 2:
        dv_all = DataValidation(type="list", formula1=f'"{OFF},{ON}"', allow_blank=True)
        ws_all.add_data_validation(dv_all)
        dv_all.add(f"E2:F{last_all}")
        ws_all.conditional_formatting.add(
            f"E2:F{last_all}",
            CellIsRule(operator="equal", formula=[f'"{ON}"'], fill=green))
    tr = last_all + 2
    ws_all.cell(row=tr, column=1, value="ИТОГО").font = b_font
    ws_all.cell(row=tr, column=4, value="документов / распечатано / подписано:").font = b_font
    ws_all.cell(row=tr, column=5, value=f"=COUNTA(B2:B{last_all})").font = b_font
    ws_all.cell(row=tr, column=6, value=f'=COUNTIF(E2:E{last_all},"{ON}")').font = b_font
    ws_all.cell(row=tr, column=7, value=f'=COUNTIF(F2:F{last_all},"{ON}")').font = b_font
    for col, w in ((1, 11), (2, 23), (3, 12), (4, 32), (5, 12), (6, 11), (7, 26)):
        ws_all.column_dimensions[get_column_letter(col)].width = w
    ws_all.freeze_panes = "A2"
    ws_all.auto_filter.ref = f"A1:G{last_all}"

    return wb


def export_documents_to_folder(db: Session, base_path: str,
                               well_numbers: list[str] | None = None) -> dict:
    """
    Экспортирует PDF-документы в локальную папку с разбивкой по скважинам.

    Args:
        db: сессия БД
        base_path: путь к папке назначения
        well_numbers: список номеров скважин для экспорта (None = все)

    Структура:
      base_path/
        ЭТАПЫ_СКВАЖИН.txt / .docx
        ОБХОДНОЙ_ЛИСТ.txt / .docx
        <well_number>/
          ЧЕК-ЛИСТ.txt / .docx
          наблюдение/<тип документа>/файлы (pdf + docx рядом)
          адаптация/<тип документа>/файлы
          оптимизация/<тип документа>/файлы
          общие акты/<тип документа>/файлы   (документы вне периода этапа)
          реагенты/<тип документа>/файлы
          финансовые_акты/<тип документа>/файлы

    Возвращает:
      {"exported": [...], "updated": [...], "missing_pdf": [...], "errors": [...]}
    """
    from backend.models.wells import Well

    base = _normalize_export_path(base_path)
    # Создаём папку назначения (всегда, с parents=True)
    base.mkdir(parents=True, exist_ok=True)

    # Абсолютный путь к static (от корня проекта)
    project_root = Path(__file__).parent.parent.parent
    static_dir = project_root / "backend" / "static"

    # Все документы с pdf_filename
    docs = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(Document.deleted_at.is_(None))
        .all()
    )

    # well_id → номер скважины (строка)
    wells = {w.id: str(w.number) if w.number else w.name for w in db.query(Well).all()}

    # Набор выбранных скважин (если указаны)
    selected_wells = set(well_numbers) if well_numbers else None
    well_id_by_number = {v: k for k, v in wells.items()}

    exported = []
    updated = []
    missing_pdf = []
    errors = []

    for doc in docs:
        # Определяем номер скважины (и, по возможности, well_id — нужен для
        # этапной классификации по дате)
        well_number = None
        well_id_resolved = doc.well_id
        if doc.well_id and doc.well_id in wells:
            well_number = wells[doc.well_id]
        elif doc.meta and doc.meta.get("well_no"):
            well_number = str(doc.meta["well_no"])
            well_id_resolved = well_id_by_number.get(well_number)

        if not well_number:
            continue  # Пропускаем документы без привязки к скважине

        # Фильтр по выбранным скважинам
        if selected_wells and well_number not in selected_wells:
            continue

        # Определяем папку: финансовые/реагентные акты — статически (не
        # привязаны к этапу скважины), остальные — по дате документа
        # относительно WellStatus (см. _resolve_well_stage/_doc_ref_date).
        doc_code = doc.doc_type.code if doc.doc_type else None
        # Простая раскладка по смыслу документа (без этапов скважины):
        # <скважина>/<группа>/PDF|DOC. Оператору так проще искать бумаги.
        stage_folder = _DOC_GROUP_FOLDER.get(doc_code, "Общие акты")

        # Проверяем наличие PDF
        if not doc.pdf_filename:
            missing_pdf.append({
                "doc_id": doc.id,
                "doc_number": doc.doc_number,
                "well": well_number,
                "type": doc_code,
            })
            continue

        src_path = static_dir / doc.pdf_filename
        if not src_path.exists():
            missing_pdf.append({
                "doc_id": doc.id,
                "doc_number": doc.doc_number,
                "well": well_number,
                "type": doc_code,
                "pdf_filename": doc.pdf_filename,
            })
            continue

        # Формируем имя файла
        safe_number = (doc.doc_number or f"doc_{doc.id}").replace("/", "_").replace("\\", "_")
        filename = f"{safe_number}.pdf"

        # PDF и DOC — в отдельные подпапки внутри группы
        group_dir = base / str(well_number) / stage_folder
        dest_dir = group_dir / "PDF"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / filename
        # «Все акты» — копия всех документов скважины в одной куче (PDF/DOC),
        # чтобы не ходить по группам, когда нужен просто весь комплект.
        all_pdf_dir = base / str(well_number) / "Все акты" / "PDF"
        all_doc_dir = base / str(well_number) / "Все акты" / "DOC"
        all_pdf_dir.mkdir(parents=True, exist_ok=True)

        try:
            is_update = dest_path.exists()
            shutil.copy2(src_path, dest_path)

            entry = {
                "doc_id": doc.id,
                "doc_number": doc.doc_number,
                "well": well_number,
                "stage": stage_folder,
                "path": str(dest_path),
            }

            # .docx рядом с PDF — только если уже был сгенерирован ранее
            # (generated/docx/<doc_number>.docx, см. DocumentGenerator.generate_docx);
            # массово docx здесь не генерируем (как в export_documents_by_ids).
            shutil.copy2(src_path, all_pdf_dir / filename)

            docx_src = static_dir / "generated" / "docx" / f"{safe_number}.docx"
            if docx_src.exists():
                docx_dir = group_dir / "DOC"
                docx_dir.mkdir(parents=True, exist_ok=True)
                docx_dest = docx_dir / f"{safe_number}.docx"
                shutil.copy2(docx_src, docx_dest)
                entry["docx_path"] = str(docx_dest)
                all_doc_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(docx_src, all_doc_dir / f"{safe_number}.docx")

            if is_update:
                updated.append(entry)
            else:
                exported.append(entry)
        except Exception as e:
            errors.append({
                "doc_id": doc.id,
                "doc_number": doc.doc_number,
                "error": str(e),
            })

    # Часть C: текстовый + docx отчёт по этапам скважин, в корень папки экспорта
    try:
        (base / "ЭТАПЫ_СКВАЖИН.txt").write_text(_build_stage_report_text(db), encoding="utf-8")
        _build_stage_report_docx(db).save(str(base / "ЭТАПЫ_СКВАЖИН.docx"))
    except Exception as e:
        errors.append({"doc_id": None, "doc_number": None, "error": f"ЭТАПЫ_СКВАЖИН: {e}"})

    # Уникальные скважины в результате
    exported_wells = set(e["well"] for e in exported) | set(u["well"] for u in updated)

    # Чек-лист по каждой скважине (txt + docx) — в корень её папки (не в подпапку этапа)
    for well_number in exported_wells:
        well_id_resolved = well_id_by_number.get(well_number)
        if well_id_resolved is None:
            continue
        try:
            text = _build_well_checklist_text(db, well_id_resolved, well_number)
            (base / well_number / "ЧЕК-ЛИСТ.txt").write_text(text, encoding="utf-8")
            _build_well_checklist_docx(db, well_id_resolved, well_number).save(
                str(base / well_number / "ЧЕК-ЛИСТ.docx"))
        except Exception as e:
            errors.append({"doc_id": None, "doc_number": None,
                           "error": f"ЧЕК-ЛИСТ ({well_number}): {e}"})

    # Обходной лист (txt + docx) — в корень папки экспорта. Только скважины,
    # которые реально попали в выгрузку; сортировка = как в wells_exported.
    try:
        wells_ordered = [(wn, well_id_by_number[wn])
                         for wn in sorted(exported_wells, key=lambda x: (len(x), x))
                         if wn in well_id_by_number]
        fin_wells = _financial_wells(db)
        (base / "ОБХОДНОЙ_ЛИСТ.txt").write_text(
            _build_round_sheet_text(db, wells_ordered, fin_wells), encoding="utf-8")
        _build_round_sheet_docx(db, wells_ordered, fin_wells).save(
            str(base / "ОБХОДНОЙ_ЛИСТ.docx"))
    except Exception as e:
        errors.append({"doc_id": None, "doc_number": None, "error": f"ОБХОДНОЙ_ЛИСТ: {e}"})

    # Отдельный лист «под деньги»: ТОЛЬКО скважины из финансовых актов/СФ за
    # отчётный период (по умолчанию 08.2025–08.2026) и БЕЗ раздела прочих —
    # оператору нужно подписать полный цикл именно по ним, чтобы прошла оплата.
    try:
        fin_period = _financial_wells_by_period(db, 2025, 8, 2026, 8)
        wells_fin = [(wn, wid) for wn, wid in wells_ordered if wn in fin_period]
        name = "ОБХОДНОЙ_ЛИСТ_ФИНАНСОВЫЕ_08.2025-08.2026"
        (base / f"{name}.txt").write_text(
            _build_round_sheet_text(db, wells_fin, fin_period), encoding="utf-8")
        _build_round_sheet_docx(db, wells_fin, fin_period).save(str(base / f"{name}.docx"))
    except Exception as e:
        errors.append({"doc_id": None, "doc_number": None,
                       "error": f"ОБХОДНОЙ_ЛИСТ_ФИНАНСОВЫЕ: {e}"})

    # Excel-версия обходного листа (для отметки галочками на компьютере) —
    # тот же состав скважин, что ОБХОДНОЙ_ЛИСТ_ФИНАНСОВЫЕ (только скважины из
    # финансовых актов/СФ за период). Отдельный try: не зависит от успеха
    # docx/txt-варианта выше.
    try:
        fin_period_xlsx = _financial_wells_by_period(db, 2025, 8, 2026, 8)
        wells_fin_xlsx = [(wn, wid) for wn, wid in wells_ordered if wn in fin_period_xlsx]
        _build_round_sheet_xlsx(db, wells_fin_xlsx).save(str(base / "ОБХОДНОЙ_ЛИСТ.xlsx"))
    except Exception as e:
        errors.append({"doc_id": None, "doc_number": None, "error": f"ОБХОДНОЙ_ЛИСТ.xlsx: {e}"})

    return {
        "base_path": str(base),
        "wells_requested": list(selected_wells) if selected_wells else None,
        "wells_exported": sorted(exported_wells, key=lambda x: (len(x), x)),
        "exported": exported,
        "updated": updated,
        "missing_pdf": missing_pdf,
        "errors": errors,
        "summary": {
            "wells_count": len(exported_wells),
            "exported_count": len(exported),
            "updated_count": len(updated),
            "missing_count": len(missing_pdf),
            "error_count": len(errors),
        }
    }


def export_documents_by_ids(db: Session, base_path: str, doc_ids: list[int]) -> dict:
    """
    Экспорт выбранных документов (финансовые акты + счета-фактуры) плоским
    списком в одну папку (страница /documents/financial-acts, мультивыбор).

    Имя файла = doc_number (ACT-25-10.pdf). PDF генерируется по требованию
    (без force — используется кэш по подписи, см. DocumentGenerator.
    generate_pdf_from_docx / generate_invoice_pdf). .docx копируется, ТОЛЬКО
    если уже был сгенерирован ранее (generated/docx/<doc_number>.docx) —
    массово docx не генерируем.

    Возвращает: {"base_path", "exported": [...], "errors": [...]}
    """
    from backend.documents.generator import DocumentGenerator

    base = _normalize_export_path(base_path)
    base.mkdir(parents=True, exist_ok=True)

    project_root = Path(__file__).parent.parent.parent
    static_dir = project_root / "backend" / "static"
    gen = DocumentGenerator()

    ids = [int(i) for i in doc_ids]
    docs = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(Document.id.in_(ids), Document.deleted_at.is_(None))
        .all()
    )

    # Раскладка по форматам: PDF/ и DOC/ — оператор просил разделить.
    pdf_dir = base / "PDF"
    doc_dir = base / "DOC"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    doc_dir.mkdir(parents=True, exist_ok=True)

    exported = []
    errors = []
    for doc in docs:
        safe_number = (doc.doc_number or f"doc_{doc.id}").replace("/", "_").replace("\\", "_")
        try:
            is_inv = doc.doc_type and doc.doc_type.code == "financial_invoice"
            rel_pdf = gen.generate_invoice_pdf(doc) if is_inv else gen.generate_pdf_from_docx(doc)
            dest_pdf = pdf_dir / f"{safe_number}.pdf"
            shutil.copy2(static_dir / rel_pdf, dest_pdf)
            entry = {"doc_id": doc.id, "doc_number": doc.doc_number, "pdf": str(dest_pdf)}

            # DOCX генерируем по требованию (раньше копировали, только если файл
            # уже лежал на диске — поэтому у счетов-фактур его не оказывалось).
            docx_path = static_dir / "generated" / "docx" / f"{safe_number}.docx"
            if not docx_path.exists():
                try:
                    rel_docx = gen.generate_docx(doc)
                    docx_path = static_dir / rel_docx
                except Exception as e:
                    errors.append({"doc_id": doc.id, "doc_number": doc.doc_number,
                                   "error": f"DOCX: {e}"})
            if docx_path.exists():
                dest_docx = doc_dir / f"{safe_number}.docx"
                shutil.copy2(docx_path, dest_docx)
                entry["docx"] = str(dest_docx)

            db.commit()
            exported.append(entry)
        except Exception as e:
            db.rollback()
            errors.append({"doc_id": doc.id, "doc_number": doc.doc_number, "error": str(e)})

    return {"base_path": str(base), "exported": exported, "errors": errors}


# ─────────────────────── поиск дубликатов документов ───────────────────────

def _dup_period_key(doc: Document) -> tuple:
    """Ключ периода для группировки дубликатов.

    Периодные акты (financial_act/financial_invoice/reagent_expense — период
    задан всегда) группируются по (год, месяц); остальные — по дате документа
    (`_doc_ref_date`, тот же выбор источника, что и в экспорте по папкам)."""
    # Суточные отчёты выпускаются КАЖДЫЙ ДЕНЬ: группировка по месяцу делала
    # из них ложные «дубли» (СО-…-03-13 и СО-…-03-15 — разные дни).
    code = doc.doc_type.code if doc.doc_type else ""
    if doc.period_year and doc.period_month:
        return ("period", doc.period_year, doc.period_month)
    return ("date", _doc_ref_date(doc))


def _dup_period_label(period_key: tuple) -> str:
    if period_key[0] == "period":
        _, y, m = period_key
        return f"{m:02d}.{y}"
    d = period_key[1]
    return _fmt_d(d) if d else "—"


def _dup_items_payload(items: list[DocumentItem]) -> tuple[list, str]:
    """(payload для хеша, человекочитаемая сводка) из строк document_items."""
    ordered = sorted(items, key=lambda it: it.line_number)
    payload = [
        [it.work_type, it.reagent_name, it.quantity, it.unit,
         str(it.price_per_unit) if it.price_per_unit is not None else None,
         str(it.amount) if it.amount is not None else None,
         it.well_number, it.work_group,
         it.event_time.isoformat() if it.event_time else None]
        for it in ordered
    ]
    parts = []
    for it in ordered:
        label = it.work_type or it.reagent_name or it.work_group or "?"
        bits = [label]
        if it.quantity is not None:
            bits.append(str(it.quantity))
        if it.amount is not None:
            bits.append(f"{it.amount} сум")
        parts.append(" ".join(bits))
    return payload, "; ".join(parts)


def _dup_equipment_payload(meta: dict) -> tuple[list, str] | None:
    """(payload для хеша, человекочитаемая сводка) из meta.equipment_items —
    актов монтажа/демонтажа оборудования, у которых document_items пуст (их
    содержимое хранится в meta, не в строках документа).

    Нормализация состава — только СУТЬ комплекта, сортировка по (name,
    serial_number) для стабильности хеша независимо от порядка в meta:
      - name, serial_number, equipment_type, quantity — что и в каком
        количестве стоит в акте;
      - БЕЗ equipment_id — техническая ссылка на строку каталога оборудования,
        не часть содержимого акта, для оператора ничего не значит;
      - БЕЗ installation_location — это МЕСТО установки (устье/шлейф), а не
        состав комплекта: один и тот же датчик, переставленный между
        устьем и шлейфом при повторном акте, не должен считаться другим
        оборудованием — иначе однотипные акты никогда не совпадут по хешу
        даже при полностью идентичном оборудовании;
      - БЕЗ manufacturer — не заполняется стабильно, вносит шум.
    """
    items = meta.get("equipment_items")
    if not items:
        return None
    norm = sorted(
        ((it.get("name") or "", it.get("serial_number") or "",
          it.get("equipment_type") or "", int(it.get("quantity") or 1))
         for it in items),
        key=lambda x: (x[0], x[1]),
    )
    summary = "; ".join(
        f"{name} {serial}".strip() if serial else name
        for name, serial, _etype, _qty in norm
    )
    return [list(n) for n in norm], summary


def _dup_content(doc: Document, items: list[DocumentItem]) -> tuple[str | None, str]:
    """Хеш + человекочитаемая сводка содержимого документа для сравнения
    дубликатов. Источник — первый доступный:
      1. document_items (значимые поля строк);
      2. meta.equipment_items (акты монтажа/демонтажа — items пуст);
      3. нет данных → (None, "нет данных для сравнения") — хеш None,
         НЕ считается «точной копией» ни с чем (см. find_document_duplicates).
    """
    if items:
        payload, summary = _dup_items_payload(items)
    else:
        eq = _dup_equipment_payload(doc.meta or {})
        if eq is None:
            return None, "нет данных для сравнения"
        payload, summary = eq
    raw = json.dumps(payload, ensure_ascii=False)
    content_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return content_hash, summary


def find_document_duplicates(db: Session) -> dict:
    """Кандидаты в дубликаты документов — только чтение, ничего не удаляет.

    Критерий группировки (утверждено): тип документа + скважина + дата/период
    (`_dup_period_key`). Группы из 1 документа отбрасываются. Внутри группы
    дополнительно считаем «содержимое совпадает» — хеш содержимого
    (`_dup_content`, источник: document_items, иначе meta.equipment_items) —
    как ПОМЕТКУ (точная копия vs похожие по типу+скважине+дате), НЕ как
    критерий включения.

    `exact_copy` группы — трёхзначный:
      * True  — у ВСЕХ документов группы есть хеш и он совпадает;
      * False — у всех есть хеш, но он различается (реально разное содержимое);
      * None  — хотя бы у одного документа нет данных для сравнения (пустые
        document_items И нет meta.equipment_items) — вердикт неизвестен,
        UI обязан показать нейтральную пометку, а не «точная копия»/«похожие».

    Возвращает {"groups": [...], "summary": {...}} — группа:
    {doc_type_code, doc_type_name, well_number, period_label, exact_copy,
     docs: [{doc_db_id, doc_number, doc_type_code, status, well_number, date,
             period, created_at, items_count, amount, has_pdf, content_hash,
             content_summary}]}.
    """
    docs = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(Document.deleted_at.is_(None))
        .all()
    )
    if not docs:
        return {"groups": [], "summary": {"groups_count": 0, "docs_count": 0, "exact_copy_groups": 0}}

    wells = {w.id: str(w.number) if w.number else w.name for w in db.query(Well).all()}

    doc_ids = [d.id for d in docs]
    items_by_doc: dict[int, list] = {}
    for it in (db.query(DocumentItem)
               .filter(DocumentItem.document_id.in_(doc_ids)).all()):
        items_by_doc.setdefault(it.document_id, []).append(it)

    content_cache: dict[int, tuple[str | None, str]] = {}

    def _content_for(doc: Document) -> tuple[str | None, str]:
        if doc.id not in content_cache:
            content_cache[doc.id] = _dup_content(doc, items_by_doc.get(doc.id, []))
        return content_cache[doc.id]

    project_root = Path(__file__).parent.parent.parent
    static_dir = project_root / "backend" / "static"

    buckets: dict[tuple, list[tuple[Document, str]]] = {}
    # Суточные отчёты выпускаются регулярно (каждый день/период) — это не
    # дубликаты актов, иначе весь список ими забивается.
    docs = [d for d in docs
            if not (d.doc_type and (d.doc_type.code or "").startswith("daily_report"))]

    for doc in docs:
        meta = doc.meta or {}
        if doc.well_id and doc.well_id in wells:
            well_key, well_label = doc.well_id, wells[doc.well_id]
        elif meta.get("well_no"):
            well_key, well_label = f"meta:{meta['well_no']}", str(meta["well_no"])
        else:
            well_key, well_label = None, "—"
        key = (doc.doc_type_id, well_key, _dup_period_key(doc))
        buckets.setdefault(key, []).append((doc, well_label))

    groups: list[dict] = []
    for (_doc_type_id, _well_key, period_key), rows in buckets.items():
        if len(rows) < 2:
            continue
        dtype = rows[0][0].doc_type
        hashes = [_content_for(d)[0] for d, _ in rows]
        if any(h is None for h in hashes):
            exact_copy = None
        else:
            exact_copy = len(set(hashes)) == 1

        docs_out = []
        for doc, well_label in rows:
            meta = doc.meta or {}
            ref_date = _doc_ref_date(doc)
            content_hash, content_summary = _content_for(doc)
            docs_out.append({
                "doc_db_id": doc.id,
                "doc_number": doc.doc_number,
                "doc_type_code": dtype.code if dtype else None,
                "status": doc.status,
                "well_number": well_label,
                "date": ref_date.isoformat() if ref_date else None,
                "period": (f"{doc.period_month:02d}.{doc.period_year}"
                           if doc.period_year and doc.period_month else None),
                "created_at": doc.created_at.isoformat() if doc.created_at else None,
                "items_count": len(items_by_doc.get(doc.id, [])),
                "amount": _num(meta.get("total_amount")),
                "has_pdf": bool(doc.pdf_filename and (static_dir / doc.pdf_filename).exists()),
                "content_hash": content_hash,
                "content_summary": content_summary,
            })
        docs_out.sort(key=lambda r: r["created_at"] or "")

        # Метка совпадающего состава внутри группы (А, Б, В…): документы с одной
        # меткой содержат ровно одно и то же — оператору не нужно сличать состав
        # глазами. Метка ставится, только если такой состав встречается >1 раза.
        by_hash: dict[str, list[dict]] = {}
        for r in docs_out:
            if r["content_hash"]:
                by_hash.setdefault(r["content_hash"], []).append(r)
        letters = "АБВГДЕЖЗИК"
        i = 0
        for same in by_hash.values():
            if len(same) < 2:
                continue
            label = letters[i] if i < len(letters) else str(i + 1)
            i += 1
            for r in same:
                r["content_group"] = label

        groups.append({
            "identical_pairs": i,
            "doc_type_code": dtype.code if dtype else None,
            "doc_type_name": dtype.name_ru if dtype else "",
            "well_number": rows[0][1],
            "period_label": _dup_period_label(period_key),
            "exact_copy": exact_copy,
            "docs": docs_out,
        })

    groups.sort(key=lambda g: (g["doc_type_name"], len(g["well_number"] or ""),
                               g["well_number"] or "", g["period_label"]))
    return {
        "groups": groups,
        "summary": {
            "groups_count": len(groups),
            "docs_count": sum(len(g["docs"]) for g in groups),
            "exact_copy_groups": sum(1 for g in groups if g["exact_copy"]),
        }
    }


# ─────────────────────── автогенерация актов монтажа ───────────────────────

def get_pending_install_groups(db: Session) -> list[dict]:
    """
    Получить группы установок БЕЗ актов, сгруппированные по (скважина, дата).

    Возвращает список словарей:
    [
      {
        "key": "51_2026-01-18",
        "well_id": 123,
        "well_number": "51",
        "install_date": "2026-01-18",
        "equipment": [
          {"id": 1, "type": "Датчик давления", "serial": "U2401-0009", "location": "устье"},
          ...
        ],
        "has_gateway": False,  # есть ли шлюз в группе
      },
      ...
    ]
    """
    from collections import defaultdict
    from backend.models.equipment import Equipment, EquipmentInstallation

    # Установки без привязки к документу
    installs = (
        db.query(EquipmentInstallation, Equipment, Well)
        .join(Equipment, Equipment.id == EquipmentInstallation.equipment_id)
        .join(Well, Well.id == EquipmentInstallation.well_id)
        .filter(EquipmentInstallation.document_id.is_(None))
        .order_by(Well.number, EquipmentInstallation.installed_at)
        .all()
    )

    # Группируем по (well_id, date)
    groups: dict[str, dict] = defaultdict(lambda: {
        "well_id": None,
        "well_number": None,
        "install_date": None,
        "equipment": [],
        "has_gateway": False,
        "install_ids": [],  # ID записей EquipmentInstallation
    })

    for inst, eq, well in installs:
        install_date = inst.installed_at.date().isoformat()
        key = f"{well.number}_{install_date}"

        g = groups[key]
        g["well_id"] = well.id
        g["well_number"] = str(well.number)
        g["install_date"] = install_date
        g["install_ids"].append(inst.id)

        eq_type = eq.equipment_type or eq.name or "Оборудование"
        is_gateway = "шлюз" in eq_type.lower() or "gateway" in eq_type.lower()
        if is_gateway:
            g["has_gateway"] = True

        g["equipment"].append({
            "id": eq.id,
            "install_id": inst.id,
            "type": eq_type,
            "serial": eq.serial_number or "",
            "location": inst.installation_location or "",
        })

    # Преобразуем в список
    result = []
    for key, g in sorted(groups.items()):
        result.append({
            "key": key,
            "well_id": g["well_id"],
            "well_number": g["well_number"],
            "install_date": g["install_date"],
            "equipment": g["equipment"],
            "has_gateway": g["has_gateway"],
            "install_ids": g["install_ids"],
        })

    return result


def auto_create_install_acts(db: Session, group_keys: list[str],
                             add_gateway_row: bool = True) -> dict:
    """
    Автоматически создать акты монтажа для выбранных групп.

    Args:
        db: сессия БД
        group_keys: список ключей групп (например ["51_2026-01-18", "89_2025-10-02"])
        add_gateway_row: если True и в группе нет шлюза — добавить пустую строку "Шлюз устьевой"

    Returns:
        {"created": [...], "skipped": [...], "errors": [...]}
    """
    from datetime import datetime
    from backend.models.equipment import Equipment, EquipmentInstallation
    from backend.documents.models import DocumentType

    # Получаем все группы
    all_groups = get_pending_install_groups(db)
    groups_by_key = {g["key"]: g for g in all_groups}

    # Получаем DocumentType для install
    dt_install = db.query(DocumentType).filter(DocumentType.code == "equipment_install").first()
    if not dt_install:
        dt_install = DocumentType(
            code="equipment_install",
            name_ru="Акт монтажа оборудования",
            category="operational",
            is_periodic=False,
        )
        db.add(dt_install)
        db.commit()
        db.refresh(dt_install)

    created = []
    skipped = []
    errors = []

    for key in group_keys:
        if key not in groups_by_key:
            skipped.append({"key": key, "reason": "группа не найдена"})
            continue

        g = groups_by_key[key]
        well_id = g["well_id"]
        well_number = g["well_number"]
        install_date = g["install_date"]

        try:
            # Генерируем номер документа
            doc_number = _next_install_doc_number(db, well_number)

            # Формируем equipment_items
            equipment_items = []
            for eq_info in g["equipment"]:
                equipment_items.append({
                    "equipment_id": eq_info["id"],
                    "name": eq_info["type"],
                    "equipment_type": eq_info["type"],
                    "serial_number": eq_info["serial"],
                    "installation_location": eq_info["location"],
                    "quantity": 1,
                })

            # Если нет шлюза — добавляем пустую строку
            if add_gateway_row and not g["has_gateway"]:
                equipment_items.append({
                    "equipment_id": None,
                    "name": "Шлюз устьевой",
                    "equipment_type": "Шлюз устьевой",
                    "serial_number": "",  # пустой — пользователь впишет ручкой
                    "installation_location": "",
                    "quantity": 1,
                })

            # Создаём Document
            install_dt = datetime.fromisoformat(install_date)
            meta = {
                "act_date": install_date,
                "event_dt": f"{install_date}T10:00:00",
                "contract_number": "2/24-09 от 24.09.2024",
                "territory_state": "",
                "tube_pressure": None,
                "line_pressure": None,
                "note": "",
                "equipment_items": equipment_items,
                "kind": "install",
                "auto_generated": True,
            }

            doc = Document(
                doc_type_id=dt_install.id,
                well_id=well_id,
                doc_number=doc_number,
                status="draft",
                meta=meta,
            )
            db.add(doc)
            db.flush()  # получаем doc.id

            # Привязываем EquipmentInstallation к документу
            for inst_id in g["install_ids"]:
                inst = db.query(EquipmentInstallation).filter(
                    EquipmentInstallation.id == inst_id
                ).first()
                if inst:
                    inst.document_id = doc.id

            db.commit()

            created.append({
                "key": key,
                "doc_id": doc.id,
                "doc_number": doc_number,
                "well_number": well_number,
                "install_date": install_date,
                "equipment_count": len(g["equipment"]),
            })

        except Exception as e:
            db.rollback()
            errors.append({
                "key": key,
                "error": str(e),
            })

    return {
        "created": created,
        "skipped": skipped,
        "errors": errors,
        "summary": {
            "created_count": len(created),
            "skipped_count": len(skipped),
            "error_count": len(errors),
        }
    }


def _next_install_doc_number(db: Session, well_number: str) -> str:
    """Генерация номера акта монтажа: АУО-51-202607-001"""
    from datetime import datetime

    prefix = "АУО"
    now = datetime.now()
    year_month = now.strftime("%Y%m")
    pattern = f"{prefix}-{well_number}-{year_month}-%"

    last_doc = (
        db.query(Document)
        .filter(Document.doc_number.like(pattern))
        .order_by(Document.doc_number.desc())
        .first()
    )

    if last_doc and last_doc.doc_number:
        parts = last_doc.doc_number.split("-")
        if len(parts) == 4:
            try:
                seq = int(parts[3]) + 1
            except ValueError:
                seq = 1
        else:
            seq = 1
    else:
        seq = 1

    return f"{prefix}-{well_number}-{year_month}-{seq:03d}"


# ─────────────────────── автогенерация актов демонтажа ───────────────────────

def get_pending_removal_groups(db: Session) -> list[dict]:
    """
    Получить группы демонтажей БЕЗ актов, сгруппированные по (скважина, дата).

    Логика: находим установки с removed_at, но для которых нет акта демонтажа
    (equipment_remove) по этой скважине на эту дату.

    Возвращает список:
    [
      {
        "key": "51_2026-02-15",
        "well_id": 123,
        "well_number": "51",
        "removal_date": "2026-02-15",
        "equipment": [...],
        "has_gateway": False,
      },
      ...
    ]
    """
    from collections import defaultdict
    from backend.models.equipment import Equipment, EquipmentInstallation

    # Установки с датой демонтажа
    removals = (
        db.query(EquipmentInstallation, Equipment, Well)
        .join(Equipment, Equipment.id == EquipmentInstallation.equipment_id)
        .join(Well, Well.id == EquipmentInstallation.well_id)
        .filter(EquipmentInstallation.removed_at.isnot(None))
        .order_by(Well.number, EquipmentInstallation.removed_at)
        .all()
    )

    if not removals:
        return []

    # Находим существующие акты демонтажа
    dt_remove = db.query(DocumentType).filter(DocumentType.code == "equipment_remove").first()
    existing_acts: set[tuple] = set()  # (well_id, removal_date_str)
    if dt_remove:
        acts = (
            db.query(Document)
            .filter(Document.doc_type_id == dt_remove.id, Document.deleted_at.is_(None))
            .all()
        )
        for a in acts:
            if a.well_id and a.meta and a.meta.get("act_date"):
                act_date = str(a.meta["act_date"])[:10]
                existing_acts.add((a.well_id, act_date))

    # Группируем демонтажи по (well_id, date)
    groups: dict[str, dict] = defaultdict(lambda: {
        "well_id": None,
        "well_number": None,
        "removal_date": None,
        "equipment": [],
        "has_gateway": False,
        "install_ids": [],
    })

    for inst, eq, well in removals:
        removal_date = inst.removed_at.date().isoformat()

        # Проверяем — есть ли уже акт на эту дату
        if (well.id, removal_date) in existing_acts:
            continue  # Акт уже существует

        key = f"{well.number}_{removal_date}"
        g = groups[key]
        g["well_id"] = well.id
        g["well_number"] = str(well.number)
        g["removal_date"] = removal_date
        g["install_ids"].append(inst.id)

        eq_type = eq.equipment_type or eq.name or "Оборудование"
        is_gateway = "шлюз" in eq_type.lower() or "gateway" in eq_type.lower()
        if is_gateway:
            g["has_gateway"] = True

        g["equipment"].append({
            "id": eq.id,
            "install_id": inst.id,
            "type": eq_type,
            "serial": eq.serial_number or "",
            "location": inst.installation_location or "",
            "removal_reason": inst.removal_reason or "",
            "condition": inst.condition_on_removal or "",
        })

    # Преобразуем в список
    result = []
    for key, g in sorted(groups.items()):
        result.append({
            "key": key,
            "well_id": g["well_id"],
            "well_number": g["well_number"],
            "removal_date": g["removal_date"],
            "equipment": g["equipment"],
            "has_gateway": g["has_gateway"],
            "install_ids": g["install_ids"],
        })

    return result


def auto_create_removal_acts(db: Session, group_keys: list[str],
                             add_gateway_row: bool = True) -> dict:
    """
    Автоматически создать акты демонтажа для выбранных групп.

    Args:
        db: сессия БД
        group_keys: список ключей групп (например ["51_2026-02-15"])
        add_gateway_row: если True и в группе нет шлюза — добавить пустую строку

    Returns:
        {"created": [...], "skipped": [...], "errors": [...]}
    """
    from datetime import datetime
    from backend.models.equipment import EquipmentInstallation

    # Получаем все группы
    all_groups = get_pending_removal_groups(db)
    groups_by_key = {g["key"]: g for g in all_groups}

    # Получаем DocumentType для remove
    dt_remove = db.query(DocumentType).filter(DocumentType.code == "equipment_remove").first()
    if not dt_remove:
        dt_remove = DocumentType(
            code="equipment_remove",
            name_ru="Акт демонтажа оборудования",
            category="operational",
            is_periodic=False,
        )
        db.add(dt_remove)
        db.commit()
        db.refresh(dt_remove)

    created = []
    skipped = []
    errors = []

    for key in group_keys:
        if key not in groups_by_key:
            skipped.append({"key": key, "reason": "группа не найдена"})
            continue

        g = groups_by_key[key]
        well_id = g["well_id"]
        well_number = g["well_number"]
        removal_date = g["removal_date"]

        try:
            # Генерируем номер документа
            doc_number = _next_removal_doc_number(db, well_number)

            # Формируем equipment_items
            equipment_items = []
            for eq_info in g["equipment"]:
                equipment_items.append({
                    "equipment_id": eq_info["id"],
                    "name": eq_info["type"],
                    "equipment_type": eq_info["type"],
                    "serial_number": eq_info["serial"],
                    "installation_location": eq_info["location"],
                    "quantity": 1,
                })

            # Если нет шлюза — добавляем пустую строку
            if add_gateway_row and not g["has_gateway"]:
                equipment_items.append({
                    "equipment_id": None,
                    "name": "Шлюз устьевой",
                    "equipment_type": "Шлюз устьевой",
                    "serial_number": "",
                    "installation_location": "",
                    "quantity": 1,
                })

            # Создаём Document
            meta = {
                "act_date": removal_date,
                "event_dt": f"{removal_date}T10:00:00",
                "contract_number": "2/24-09 от 24.09.2024",
                "territory_state": "",
                "tube_pressure": None,
                "line_pressure": None,
                "note": "",
                "equipment_items": equipment_items,
                "kind": "remove",
                "auto_generated": True,
            }

            doc = Document(
                doc_type_id=dt_remove.id,
                well_id=well_id,
                doc_number=doc_number,
                status="draft",
                meta=meta,
            )
            db.add(doc)
            db.commit()

            created.append({
                "key": key,
                "doc_id": doc.id,
                "doc_number": doc_number,
                "well_number": well_number,
                "removal_date": removal_date,
                "equipment_count": len(g["equipment"]),
            })

        except Exception as e:
            db.rollback()
            errors.append({
                "key": key,
                "error": str(e),
            })

    return {
        "created": created,
        "skipped": skipped,
        "errors": errors,
        "summary": {
            "created_count": len(created),
            "skipped_count": len(skipped),
            "error_count": len(errors),
        }
    }


def _next_removal_doc_number(db: Session, well_number: str) -> str:
    """Генерация номера акта демонтажа: АДО-51-202607-001"""
    from datetime import datetime

    prefix = "АДО"
    now = datetime.now()
    year_month = now.strftime("%Y%m")
    pattern = f"{prefix}-{well_number}-{year_month}-%"

    last_doc = (
        db.query(Document)
        .filter(Document.doc_number.like(pattern))
        .order_by(Document.doc_number.desc())
        .first()
    )

    if last_doc and last_doc.doc_number:
        parts = last_doc.doc_number.split("-")
        if len(parts) == 4:
            try:
                seq = int(parts[3]) + 1
            except ValueError:
                seq = 1
        else:
            seq = 1
    else:
        seq = 1

    return f"{prefix}-{well_number}-{year_month}-{seq:03d}"


# ─────────────────────── создание акта по этапу скважины ───────────────────────

def get_stage_dates_for_well(db: Session, well_id: int) -> dict:
    """
    Получить данные для создания актов монтажа/демонтажа по этапам скважины.

    Returns:
        {
            "well_id": 123,
            "well_number": "51",
            "stages": [...],
            "has_adaptation": True,
            "install_date": "2025-11-05",  # начало Наблюдения
            "install_stage": "Наблюдение",
            "removal_date": "2026-03-15",  # конец последнего завершённого этапа
            "removal_stage": "Адаптация",
            "removal_needed": True,        # False если последний этап не завершён
        }
    """
    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return {"error": "Скважина не найдена"}

    stages = (
        db.query(WellStatus)
        .filter(WellStatus.well_id == well_id)
        .order_by(WellStatus.dt_start)
        .all()
    )

    has_adaptation = any(s.status == "Адаптация" for s in stages)

    # Дата монтажа: начало Наблюдения
    install_date = None
    install_stage = None
    for s in stages:
        if s.status == "Наблюдение" and s.dt_start:
            install_date = s.dt_start.strftime("%Y-%m-%d")
            install_stage = "Наблюдение"
            break

    # Дата демонтажа: конец последнего ЗАВЕРШЁННОГО этапа
    # Приоритет: Оптимизация > Адаптация > Наблюдение
    removal_date = None
    removal_stage = None
    removal_needed = True

    # Проверяем в порядке приоритета
    stage_priority = ["Оптимизация", "Адаптация", "Наблюдение"]
    last_stage = None
    for s in reversed(stages):  # с конца
        if s.status in stage_priority:
            last_stage = s
            break

    if last_stage:
        if last_stage.dt_end:
            # Этап завершён — берём его дату окончания
            removal_date = last_stage.dt_end.strftime("%Y-%m-%d")
            removal_stage = last_stage.status
            removal_needed = True
        else:
            # Последний этап НЕ завершён — акт демонтажа не нужен
            removal_needed = False
            removal_stage = last_stage.status

    return {
        "well_id": well_id,
        "well_number": str(well.number),
        "stages": [
            {
                "id": s.id,
                "status": s.status,
                "dt_start": s.dt_start.strftime("%Y-%m-%d") if s.dt_start else None,
                "dt_end": s.dt_end.strftime("%Y-%m-%d") if s.dt_end else None,
            }
            for s in stages
        ],
        "has_adaptation": has_adaptation,
        "install_date": install_date,
        "install_stage": install_stage,
        "removal_date": removal_date,
        "removal_stage": removal_stage,
        "removal_needed": removal_needed,
    }


def _find_sensors_for_well(db: Session, well_id: int, stage_date: date) -> dict:
    """
    Найти серийные номера датчиков для скважины на дату этапа.

    Логика:
    1. Сначала ищем sensor_id в pressure_readings на дату этапа
    2. Если не найдено — fallback на equipment_installation (датчики, установленные
       на скважину и активные на эту дату)

    Returns:
        {"tube": {"serial": "U2401-001", "name": "SMOD-PT-60", "type": "Датчик давления"},
         "line": {"serial": "U2401-002", "name": "SMOD-PT-60", "type": "Датчик давления"}}
    """
    from sqlalchemy import text
    from backend.db_pressure import PressureSessionLocal
    from backend.models.lora_sensor import LoRaSensor
    from backend.models.equipment import Equipment, EquipmentInstallation
    from datetime import datetime

    result = {"tube": None, "line": None}
    sensor_ids = {"tube": None, "line": None}

    try:
        # ═══ Шаг 1: Ищем sensor_id в pressure_readings на дату этапа ═══
        pdb = PressureSessionLocal()
        stage_str = stage_date.strftime("%Y-%m-%d")

        query = text("""
            SELECT sensor_id_tube, sensor_id_line, p_tube, p_line
            FROM pressure_readings
            WHERE well_id = :well_id
              AND measured_at >= :start_dt
              AND measured_at < :end_dt
            ORDER BY measured_at
            LIMIT 20 OFFSET 5
        """)
        rows = pdb.execute(query, {
            "well_id": well_id,
            "start_dt": f"{stage_str} 00:00:00",
            "end_dt": f"{stage_str} 23:59:59",
        }).fetchall()

        for row in rows:
            sid_tube, sid_line, p_tube, p_line = row
            if sensor_ids["tube"] is None and sid_tube is not None and p_tube is not None and p_tube > 0:
                sensor_ids["tube"] = sid_tube
            if sensor_ids["line"] is None and sid_line is not None and p_line is not None and p_line > 0:
                sensor_ids["line"] = sid_line
            if sensor_ids["tube"] is not None and sensor_ids["line"] is not None:
                break

        pdb.close()

        # Шаг 2: Получаем серийные номера из lora_sensors
        if sensor_ids["tube"]:
            lora = db.query(LoRaSensor).filter(LoRaSensor.id == sensor_ids["tube"]).first()
            if lora:
                equip = db.query(Equipment).filter(Equipment.serial_number == lora.serial_number).first()
                model = equip.name if equip and equip.name else "SMOD-PT-60"
                result["tube"] = {
                    "serial": lora.serial_number,
                    "name": model,
                    "type": "Датчик давления",
                    "location": "Устье",
                }

        if sensor_ids["line"]:
            lora = db.query(LoRaSensor).filter(LoRaSensor.id == sensor_ids["line"]).first()
            if lora:
                equip = db.query(Equipment).filter(Equipment.serial_number == lora.serial_number).first()
                model = equip.name if equip and equip.name else "SMOD-PT-60"
                result["line"] = {
                    "serial": lora.serial_number,
                    "name": model,
                    "type": "Датчик давления",
                    "location": "Шлейф",
                }

        # ═══ Шаг 3: Fallback — ищем в equipment_installation ═══
        # Если датчики не найдены через pressure_readings.sensor_id, ищем через
        # таблицу equipment_installation: какие датчики были установлены на
        # скважину и активны на дату stage_date.
        if result["tube"] is None or result["line"] is None:
            stage_dt = datetime.combine(stage_date, datetime.min.time())
            # Ищем установки датчиков (equipment.type_id для датчиков = 5)
            # которые были активны на дату этапа
            installs = (
                db.query(EquipmentInstallation, Equipment, LoRaSensor)
                .join(Equipment, EquipmentInstallation.equipment_id == Equipment.id)
                .join(LoRaSensor, Equipment.serial_number == LoRaSensor.serial_number)
                .filter(
                    EquipmentInstallation.well_id == well_id,
                    EquipmentInstallation.installed_at <= stage_dt,
                    # removed_at NULL = активен, или removed_at > stage_date
                    (EquipmentInstallation.removed_at.is_(None)) |
                    (EquipmentInstallation.removed_at > stage_dt)
                )
                .all()
            )

            for inst, equip, lora in installs:
                # Определяем позицию по csv_column: 'Ptr' = tube, 'Pshl' = line
                if lora.csv_column == "Ptr" and result["tube"] is None:
                    result["tube"] = {
                        "serial": lora.serial_number,
                        "name": equip.name if equip.name else "SMOD-PT-60",
                        "type": "Датчик давления",
                        "location": "Устье",
                    }
                elif lora.csv_column == "Pshl" and result["line"] is None:
                    result["line"] = {
                        "serial": lora.serial_number,
                        "name": equip.name if equip.name else "SMOD-PT-60",
                        "type": "Датчик давления",
                        "location": "Шлейф",
                    }

    except Exception as e:
        import traceback
        traceback.print_exc()

    return result


def _get_pressure_on_date(well_id: int, stage_date: date) -> dict:
    """
    Получить показания давления для скважины на дату этапа.
    Пропускаем первые 10 значений (артефакты) и берём 11-е.
    Фильтруем нулевые значения.

    Returns:
        {"p_tube": 17.6, "p_line": 12.3} или {"p_tube": None, "p_line": None}
    """
    from datetime import datetime, timedelta
    from sqlalchemy import text
    from backend.db_pressure import PressureSessionLocal

    result = {"p_tube": None, "p_line": None}

    try:
        pdb = PressureSessionLocal()
        # Берём первые 20 значений за день и выбираем 11-е (индекс 10)
        stage_str = stage_date.strftime("%Y-%m-%d")
        query = text("""
            SELECT p_tube, p_line
            FROM pressure_readings
            WHERE well_id = :well_id
              AND measured_at >= :start_dt
              AND measured_at < :end_dt
            ORDER BY measured_at
            LIMIT 20 OFFSET 10
        """)
        rows = pdb.execute(query, {
            "well_id": well_id,
            "start_dt": f"{stage_str} 00:00:00",
            "end_dt": f"{stage_str} 23:59:59",
        }).fetchall()

        # Ищем первое ненулевое значение
        for row in rows:
            p_tube, p_line = row
            if result["p_tube"] is None and p_tube is not None and p_tube > 0:
                result["p_tube"] = round(float(p_tube), 1)
            if result["p_line"] is None and p_line is not None and p_line > 0:
                result["p_line"] = round(float(p_line), 1)
            if result["p_tube"] is not None and result["p_line"] is not None:
                break
        pdb.close()
    except Exception as e:
        import traceback
        traceback.print_exc()

    return result


def _find_gateway_serial(db: Session, well_id: int, after_date: date) -> str | None:
    """
    Найти серийный номер шлюза из событий скважины.
    Ищем в description паттерн "Шлюз [serial]" или "шлюз [serial]".

    Returns:
        Серийный номер шлюза или None
    """
    import re
    from backend.models.events import Event
    from backend.models.wells import Well

    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return None

    well_number = str(well.number)

    # Ищем события с упоминанием шлюза после даты этапа
    events = (
        db.query(Event)
        .filter(
            Event.well == well_number,
            Event.description.ilike("%шлюз%"),
            Event.event_time >= after_date,
        )
        .order_by(Event.event_time)
        .limit(10)
        .all()
    )

    # Паттерны для извлечения серийного номера:
    # "Шлюз WL22-005" или "WL22-003 шлюз" или "ШУ-1.00.00.000-02 шлюз"
    patterns = [
        re.compile(r"[Шш]люз\s+([A-Za-z0-9\-\.]+)", re.IGNORECASE),  # "Шлюз WL22-005"
        re.compile(r"([A-Za-z0-9\-\.]+)\s+[Шш]люз", re.IGNORECASE),  # "WL22-003 шлюз"
    ]

    for event in events:
        if event.description:
            for pattern in patterns:
                match = pattern.search(event.description)
                if match:
                    serial = match.group(1)
                    # Исключаем слова типа "установлен", "снято"
                    if len(serial) >= 5 and serial.lower() not in ("установлен", "установлено", "снято", "снят"):
                        return serial

    return None


def create_act_from_stage(
    db: Session,
    well_id: int,
    stage_date: str,
    kind: str,  # 'install' | 'remove'
    include_gateway: bool = False,
) -> dict:
    """
    Создать акт монтажа/демонтажа по дате этапа скважины.

    Args:
        well_id: ID скважины
        stage_date: дата этапа (YYYY-MM-DD) - для монтажа это начало, для демонтажа - конец
        kind: 'install' или 'remove'
        include_gateway: добавить шлюз устьевой (для Адаптации)

    Returns:
        {"doc_id": 123, "doc_number": "АУО-51-202607-001", ...} или {"error": "..."}
    """
    from datetime import datetime
    from backend.models.equipment import Equipment, EquipmentInstallation
    from backend.documents.models import DocumentType

    well = db.query(Well).filter(Well.id == well_id).first()
    if not well:
        return {"error": "Скважина не найдена"}

    well_number = str(well.number)
    act_date = datetime.strptime(stage_date, "%Y-%m-%d").date()

    if kind == "install":
        # Акт монтажа
        dt_type = db.query(DocumentType).filter(DocumentType.code == "equipment_install").first()
        if not dt_type:
            dt_type = DocumentType(
                code="equipment_install",
                name_ru="Акт монтажа оборудования",
                category="operational",
                is_periodic=False,
            )
            db.add(dt_type)
            db.commit()
            db.refresh(dt_type)

        doc_number = _next_install_doc_number(db, well_number)

        # Ищем серийные номера датчиков (100% точность через LoRaSensor)
        sensors = _find_sensors_for_well(db, well_id, act_date)

        # Получаем показания давления на дату (пропускаем первые 10 артефактов)
        pressures = _get_pressure_on_date(well_id, act_date)

        # Ищем серийный номер шлюза в событиях
        gateway_serial = _find_gateway_serial(db, well_id, act_date) if include_gateway else None

        # Получаем модель шлюза из equipment (если найден серийный номер)
        gateway_model = "ШУ 50-36-550"  # по умолчанию
        if gateway_serial:
            gw_equip = db.query(Equipment).filter(Equipment.serial_number == gateway_serial).first()
            if gw_equip and gw_equip.name:
                gateway_model = gw_equip.name

        # Формируем оборудование: 2 датчика (устье + шлейф)
        equipment_items = []

        # Датчик устья
        tube_info = sensors.get("tube") or {}
        equipment_items.append({
            "equipment_id": None,
            "name": tube_info.get("name", "SMOD-PT-60"),  # модель из equipment.name
            "equipment_type": "Датчик давления",
            "serial_number": tube_info.get("serial", ""),  # из pressure_readings → lora_sensors
            "installation_location": "Устье",
            "quantity": 1,
        })

        # Датчик шлейфа
        line_info = sensors.get("line") or {}
        equipment_items.append({
            "equipment_id": None,
            "name": line_info.get("name", "SMOD-PT-60"),
            "equipment_type": "Датчик давления",
            "serial_number": line_info.get("serial", ""),
            "installation_location": "Шлейф",
            "quantity": 1,
        })

        # Шлюз устьевой (если есть Адаптация)
        if include_gateway:
            equipment_items.append({
                "equipment_id": None,
                "name": gateway_model,  # "ШУ 50-36-550" из equipment.name
                "equipment_type": "Шлюз",
                "serial_number": gateway_serial or "",  # из событий или пусто
                "installation_location": "",
                "quantity": 1,
            })

        meta = {
            "act_date": stage_date,
            "event_dt": f"{stage_date}T10:00:00",
            "contract_number": "2/24-09 от 24.09.2024",
            "territory_state": "",
            "tube_pressure": pressures.get("p_tube"),
            "line_pressure": pressures.get("p_line"),
            "note": "",
            "equipment_items": equipment_items,
            "kind": "install",
            "auto_generated": True,
            "from_stage": True,
        }

    else:
        # Акт демонтажа - берём оборудование из последнего акта монтажа
        dt_type = db.query(DocumentType).filter(DocumentType.code == "equipment_remove").first()
        if not dt_type:
            dt_type = DocumentType(
                code="equipment_remove",
                name_ru="Акт демонтажа оборудования",
                category="operational",
                is_periodic=False,
            )
            db.add(dt_type)
            db.commit()
            db.refresh(dt_type)

        doc_number = _next_removal_doc_number(db, well_number)

        # Ищем последний акт монтажа для этой скважины
        dt_install = db.query(DocumentType).filter(DocumentType.code == "equipment_install").first()
        last_install_doc = None
        if dt_install:
            last_install_doc = (
                db.query(Document)
                .filter(
                    Document.well_id == well_id,
                    Document.doc_type_id == dt_install.id,
                    Document.deleted_at.is_(None),
                )
                .order_by(Document.created_at.desc())
                .first()
            )

        if last_install_doc and last_install_doc.meta:
            # Копируем оборудование из акта монтажа
            equipment_items = last_install_doc.meta.get("equipment_items", [])
        else:
            # Нет акта монтажа - ищем датчики напрямую
            sensors = _find_sensors_for_well(db, well_id, act_date)
            tube_info = sensors.get("tube") or {}
            line_info = sensors.get("line") or {}
            equipment_items = [
                {
                    "equipment_id": None,
                    "name": "Датчик давления",
                    "equipment_type": "Датчик давления",
                    "serial_number": tube_info.get("serial", ""),
                    "installation_location": "Устье",
                    "quantity": 1,
                },
                {
                    "equipment_id": None,
                    "name": "Датчик давления",
                    "equipment_type": "Датчик давления",
                    "serial_number": line_info.get("serial", ""),
                    "installation_location": "Шлейф",
                    "quantity": 1,
                },
            ]

        # Получаем показания давления на дату демонтажа
        pressures = _get_pressure_on_date(well_id, act_date)

        meta = {
            "act_date": stage_date,
            "event_dt": f"{stage_date}T10:00:00",
            "contract_number": "2/24-09 от 24.09.2024",
            "territory_state": "",
            "tube_pressure": pressures.get("p_tube"),
            "line_pressure": pressures.get("p_line"),
            "note": "",
            "equipment_items": equipment_items,
            "kind": "remove",
            "auto_generated": True,
            "from_stage": True,
            "source_install_doc_id": last_install_doc.id if last_install_doc else None,
        }

    # Создаём документ
    doc = Document(
        doc_type_id=dt_type.id,
        well_id=well_id,
        doc_number=doc_number,
        status="draft",
        meta=meta,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    return {
        "doc_id": doc.id,
        "doc_number": doc.doc_number,
        "well_number": well_number,
        "kind": kind,
        "date": stage_date,
        "equipment_count": len(equipment_items),
    }


# ─────────────────────── помесячный контроль документов ───────────────────────

def _months_in_stage(start: date, end: date | None) -> list[tuple[int, int]]:
    """Возвращает список (year, month) для всех месяцев в диапазоне этапа."""
    if not start:
        return []
    end_date = end or date.today()
    months = []
    cur = date(start.year, start.month, 1)
    while cur <= end_date:
        months.append((cur.year, cur.month))
        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)
    return months


def _check_financial_doc(db: Session, doc_type_code: str, well_number: str,
                         work_group: str, year: int, month: int) -> dict | None:
    """Проверить наличие строки в финансовом документе за месяц.

    Ищет DocumentItem с указанным well_number и work_group в документе
    заданного типа за указанный период.

    Возвращает {"doc_id", "doc_number", "days", "amount"} если найдено, иначе None.
    """
    doc = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == doc_type_code)
        .filter(Document.period_year == year, Document.period_month == month)
        .filter(Document.deleted_at.is_(None))
        .first()
    )
    if not doc:
        return None

    # Ищем строку с указанной скважиной и типом работ
    item = (
        db.query(DocumentItem)
        .filter(DocumentItem.document_id == doc.id)
        .filter(DocumentItem.well_number == well_number)
        .filter(DocumentItem.work_group == work_group)
        .first()
    )
    if item:
        return {
            "doc_id": doc.id,
            "doc_number": doc.doc_number,
            "days": getattr(item, "days", None),
            "amount": float(item.amount) if getattr(item, "amount", None) else None,
        }
    return None


def get_monthly_doc_status(db: Session) -> dict:
    """Получить помесячный статус документов для всех скважин и этапов.

    Возвращает:
    {
        "wells": [
            {
                "well_id": 123,
                "well_number": "51",
                "stages": {
                    "adaptation": {
                        "period": "01.01.2026 — 01.03.2026",
                        "completed": true,
                        "months": [
                            {
                                "year": 2026, "month": 1, "label": "01.2026",
                                "report_ready": false, "report_approved": false,
                                "has_act": true, "act_doc_number": "АКТ-001",
                                "has_invoice": true, "invoice_doc_number": "СФ-001"
                            },
                            ...
                        ]
                    },
                    "optimization": {...}
                }
            },
            ...
        ]
    }
    """
    from backend.models.monthly_report_status import MonthlyReportStatus

    wells_data = _get_all_wells_with_stages(db)

    # Загружаем все ручные статусы отчётов
    report_statuses = {}
    for rs in db.query(MonthlyReportStatus).all():
        key = (rs.well_id, rs.stage, rs.year, rs.month)
        report_statuses[key] = {
            "report_ready": rs.report_ready,
            "report_approved": rs.report_approved,
        }

    result = []
    for w in wells_data:
        well_id = w["well_id"]
        wkey = w["well_number"]

        stages_result = {}

        # Адаптация
        adapt = w.get("adaptation")
        if adapt:
            months_list = _months_in_stage(adapt["start"], adapt["end"])
            months_data = []
            for year, month in months_list:
                key = (well_id, "adaptation", year, month)
                rs = report_statuses.get(key, {"report_ready": False, "report_approved": False})

                # Проверяем акт
                act_info = _check_financial_doc(db, "financial_act", wkey, "adaptation", year, month)
                # Проверяем счёт-фактуру
                invoice_info = _check_financial_doc(db, "financial_invoice", wkey, "adaptation", year, month)

                months_data.append({
                    "year": year,
                    "month": month,
                    "label": f"{month:02d}.{year}",
                    "report_ready": rs["report_ready"],
                    "report_approved": rs["report_approved"],
                    "has_act": act_info is not None,
                    "act_doc_number": act_info["doc_number"] if act_info else None,
                    "has_invoice": invoice_info is not None,
                    "invoice_doc_number": invoice_info["doc_number"] if invoice_info else None,
                })

            stages_result["adaptation"] = {
                "period": f"{adapt['start'].strftime('%d.%m.%Y')} — {adapt['end'].strftime('%d.%m.%Y') if adapt['end'] else 'н.в.'}",
                "completed": adapt["completed"],
                "months": months_data,
            }

        # Оптимизация
        opt = w.get("optimization")
        if opt:
            months_list = _months_in_stage(opt["start"], opt["end"])
            months_data = []
            for year, month in months_list:
                key = (well_id, "optimization", year, month)
                rs = report_statuses.get(key, {"report_ready": False, "report_approved": False})

                # Проверяем акт
                act_info = _check_financial_doc(db, "financial_act", wkey, "optimization", year, month)
                # Проверяем счёт-фактуру
                invoice_info = _check_financial_doc(db, "financial_invoice", wkey, "optimization", year, month)

                months_data.append({
                    "year": year,
                    "month": month,
                    "label": f"{month:02d}.{year}",
                    "report_ready": rs["report_ready"],
                    "report_approved": rs["report_approved"],
                    "has_act": act_info is not None,
                    "act_doc_number": act_info["doc_number"] if act_info else None,
                    "has_invoice": invoice_info is not None,
                    "invoice_doc_number": invoice_info["doc_number"] if invoice_info else None,
                })

            stages_result["optimization"] = {
                "period": f"{opt['start'].strftime('%d.%m.%Y')} — {opt['end'].strftime('%d.%m.%Y') if opt['end'] else 'н.в.'}",
                "completed": opt["completed"],
                "months": months_data,
            }

        if stages_result:
            result.append({
                "well_id": well_id,
                "well_number": wkey,
                "stages": stages_result,
            })

    return {
        "wells": sorted(result, key=lambda w: (len(w["well_number"]), w["well_number"])),
    }


def update_monthly_report_status(db: Session, well_id: int, stage: str,
                                  year: int, month: int,
                                  report_ready: bool | None = None,
                                  report_approved: bool | None = None) -> dict:
    """Обновить ручной статус отчёта за месяц."""
    from backend.models.monthly_report_status import MonthlyReportStatus

    if stage not in ("adaptation", "optimization"):
        raise ValueError(f"Invalid stage: {stage}")
    if not (1 <= month <= 12):
        raise ValueError(f"Invalid month: {month}")

    # Ищем или создаём запись
    existing = (
        db.query(MonthlyReportStatus)
        .filter(
            MonthlyReportStatus.well_id == well_id,
            MonthlyReportStatus.stage == stage,
            MonthlyReportStatus.year == year,
            MonthlyReportStatus.month == month,
        )
        .first()
    )

    if existing:
        if report_ready is not None:
            existing.report_ready = report_ready
        if report_approved is not None:
            existing.report_approved = report_approved
        db.commit()
        return {"ok": True, "id": existing.id}
    else:
        new_status = MonthlyReportStatus(
            well_id=well_id,
            stage=stage,
            year=year,
            month=month,
            report_ready=report_ready if report_ready is not None else False,
            report_approved=report_approved if report_approved is not None else False,
        )
        db.add(new_status)
        db.commit()
        return {"ok": True, "id": new_status.id}


# ═══════════════════════════════════════════════════════════════════
#  Вкладка «Работы по месяцам» (ТЗ: docs/tz/TZ_monthly_works_tab.md)
#  Не путать с get_monthly_doc_status выше: та про ДОКУМЕНТЫ за месяц
#  (Отчёт/Акт/СФ), эта — про ФАКТИЧЕСКИЕ РАБОТЫ (вбросы, продувки, этапы).
# ═══════════════════════════════════════════════════════════════════

def _kungrad_now():
    """Время для записи в БД — naive, Кунград (UTC+5), как `_now_db` в app.py.

    Дублируется локально, а не импортируется: импорт из `backend.app` в сервис
    даёт циклическую зависимость.
    """
    from datetime import datetime, timedelta
    return datetime.utcnow() + timedelta(hours=5)


def compute_monthly_works(db: Session, year: int, month: int) -> dict:
    """Свод работ за месяц по скважинам.

    Строка = скважина, на которой в этом месяце был хотя бы один вброс ИЛИ
    хотя бы один час показаний датчика. Скважины без того и другого
    скрываются (решение §9 п.1) — например разовая отметка оборудования.

    `events.well` — НОМЕР скважины текстом, поэтому связь с wells идёт по
    `wells.number`, а не по id.
    """
    rows = db.execute(sa.text("""
        WITH bounds AS (
            SELECT make_date(:y, :m, 1) AS d_from,
                   (make_date(:y, :m, 1) + interval '1 month') AS d_to
        ),
        ev AS (
            SELECT e.well AS well_no,
                   min(e.event_time) AS first_at,
                   max(e.event_time) AS last_at,
                   count(*) FILTER (WHERE e.event_type = 'reagent') AS n_reagent,
                   coalesce(sum(e.qty) FILTER (WHERE e.event_type = 'reagent'), 0) AS qty_reagent,
                   min(e.event_time) FILTER (WHERE e.event_type = 'reagent') AS first_reagent,
                   max(e.event_time) FILTER (WHERE e.event_type = 'reagent') AS last_reagent,
                   count(*) FILTER (WHERE e.event_type = 'purge')    AS n_purge,
                   count(*) FILTER (WHERE e.event_type = 'pressure') AS n_pressure,
                   count(*) FILTER (WHERE e.event_type = 'equip')    AS n_equip,
                   count(*) FILTER (WHERE e.event_type = 'other')    AS n_other
            FROM events e, bounds b
            WHERE e.event_time >= b.d_from AND e.event_time < b.d_to
              AND e.well IS NOT NULL AND e.well <> ''
            GROUP BY e.well
        ),
        ph AS (
            SELECT p.well_id, sum(p.reading_count) AS readings, count(*) AS hours
            FROM pressure_hourly p, bounds b
            WHERE p.hour_start >= b.d_from AND p.hour_start < b.d_to
            GROUP BY p.well_id
        )
        SELECT w.id, w.number,
               ev.first_at, ev.last_at,
               coalesce(ev.n_reagent, 0), coalesce(ev.qty_reagent, 0),
               ev.first_reagent, ev.last_reagent,
               coalesce(ev.n_purge, 0), coalesce(ev.n_pressure, 0),
               coalesce(ev.n_equip, 0), coalesce(ev.n_other, 0),
               coalesce(ph.hours, 0), coalesce(ph.readings, 0),
               n.effectiveness_mark, n.comment, n.updated_at, u.username,
               w.effectiveness_status
        FROM wells w
        LEFT JOIN ev ON ev.well_no = w.number::text
        LEFT JOIN ph ON ph.well_id = w.id
        LEFT JOIN doc_control_monthly_note n
               ON n.well_id = w.id AND n.year = :y AND n.month = :m
        LEFT JOIN dashboard_users u ON u.id = n.author_user_id
        WHERE coalesce(ev.n_reagent, 0) > 0 OR coalesce(ph.hours, 0) > 0
        ORDER BY w.number
    """), {"y": year, "m": month}).fetchall()

    # Реагенты, манометры и этапы — тремя отдельными запросами, чтобы не
    # раздувать основной агрегат дублями строк.
    reagents: dict[str, list] = {}
    for well_no, name, cnt in db.execute(sa.text("""
        SELECT e.well, e.reagent, count(*)
        FROM events e
        WHERE e.event_type = 'reagent' AND e.reagent IS NOT NULL
          AND e.event_time >= make_date(:y, :m, 1)
          AND e.event_time <  make_date(:y, :m, 1) + interval '1 month'
        GROUP BY 1, 2 ORDER BY 3 DESC
    """), {"y": year, "m": month}).fetchall():
        reagents.setdefault(str(well_no), []).append({"name": name, "count": cnt})

    sensors: dict[int, list] = {}
    for wid, serial, loc in db.execute(sa.text("""
        SELECT ei.well_id, e.serial_number, coalesce(ei.installation_location, '?')
        FROM equipment_installation ei
        JOIN equipment e ON e.id = ei.equipment_id
                        AND e.equipment_type = 'Датчик давления'
        WHERE ei.installed_at < make_date(:y, :m, 1) + interval '1 month'
          AND (ei.removed_at IS NULL OR ei.removed_at >= make_date(:y, :m, 1))
        GROUP BY 1, 2, 3
    """), {"y": year, "m": month}).fetchall():
        sensors.setdefault(wid, []).append({"serial": serial, "location": loc})

    stages: dict[int, list] = {}
    for wid, status, dt_start, dt_end in db.execute(sa.text("""
        SELECT ws.well_id, ws.status, ws.dt_start, ws.dt_end
        FROM well_status ws
        WHERE ws.dt_start < make_date(:y, :m, 1) + interval '1 month'
          AND (ws.dt_end IS NULL OR ws.dt_end >= make_date(:y, :m, 1))
        ORDER BY ws.dt_start
    """), {"y": year, "m": month}).fetchall():
        stages.setdefault(wid, []).append({
            "status": status,
            "from": dt_start.isoformat() if dt_start else None,
            "to": dt_end.isoformat() if dt_end else None,
        })

    out = []
    for r in rows:
        (wid, number, first_at, last_at, n_rg, qty, f_rg, l_rg,
         n_pu, n_pr, n_eq, n_ot, hours, readings,
         mark, comment, upd, author, well_status) = r
        snr = sensors.get(wid, [])
        out.append({
            "well_id": wid,
            "well_number": str(number),
            "first_event": first_at.isoformat() if first_at else None,
            "last_event": last_at.isoformat() if last_at else None,
            "n_reagent": n_rg,
            "qty_reagent": float(qty or 0),
            "first_reagent": f_rg.isoformat() if f_rg else None,
            "last_reagent": l_rg.isoformat() if l_rg else None,
            "n_purge": n_pu, "n_pressure": n_pr,
            "n_equip": n_eq, "n_other": n_ot,
            "sensor_hours": hours,
            # Установка числится, а показаний нет — повод проверить датчик.
            "sensor_discrepancy": bool(snr) and hours == 0,
            "sensors": snr,
            "stages": stages.get(wid, []),
            "reagents": reagents.get(str(number), []),
            "note": {
                "effectiveness_mark": mark,
                "comment": comment,
                "updated_at": upd.isoformat() if upd else None,
                "author": author,
            },
            "well_effectiveness_status": well_status,
        })

    # Скважины, скрытые фильтром, у которых манометр ЧИСЛИТСЯ установленным,
    # но за месяц нет ни одного часа показаний. Сами строки не показываем
    # (решение §9 п.1), но сигнал терять нельзя — иначе неисправный датчик
    # молча выпадает из поля зрения. Выводится отдельной строкой под таблицей.
    hidden = [
        {"well_id": wid, "well_number": str(num), "sensors": sensors.get(wid, [])}
        for wid, num in db.execute(sa.text("""
            SELECT w.id, w.number FROM wells w
            WHERE NOT EXISTS (
                    SELECT 1 FROM events e
                    WHERE e.well = w.number::text AND e.event_type = 'reagent'
                      AND e.event_time >= make_date(:y, :m, 1)
                      AND e.event_time <  make_date(:y, :m, 1) + interval '1 month')
              AND NOT EXISTS (
                    SELECT 1 FROM pressure_hourly p
                    WHERE p.well_id = w.id
                      AND p.hour_start >= make_date(:y, :m, 1)
                      AND p.hour_start <  make_date(:y, :m, 1) + interval '1 month')
              AND EXISTS (
                    SELECT 1 FROM equipment_installation ei
                    JOIN equipment eq ON eq.id = ei.equipment_id
                                     AND eq.equipment_type = 'Датчик давления'
                    WHERE ei.well_id = w.id
                      AND ei.installed_at < make_date(:y, :m, 1) + interval '1 month'
                      AND (ei.removed_at IS NULL
                           OR ei.removed_at >= make_date(:y, :m, 1)))
            ORDER BY w.number
        """), {"y": year, "m": month}).fetchall()
    ]
    return {"year": year, "month": month, "wells": out,
            "hidden_sensor_discrepancy": hidden}


def get_previous_month_notes(db: Session, year: int, month: int) -> dict:
    """Пометки за предыдущий месяц — подставляются как ЧЕРНОВИК (§9 п.4).

    В БД ничего не пишется: черновик попадает в базу только если оператор
    нажмёт «Сохранить».
    """
    py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
    rows = db.execute(sa.text("""
        SELECT well_id, effectiveness_mark, comment
        FROM doc_control_monthly_note
        WHERE year = :y AND month = :m
          AND (comment IS NOT NULL OR effectiveness_mark IS NOT NULL)
    """), {"y": py, "m": pm}).fetchall()
    return {str(w): {"effectiveness_mark": mk, "comment": c} for w, mk, c in rows}


def save_monthly_note(db: Session, well_id: int, year: int, month: int,
                      effectiveness_mark: str | None, comment: str | None,
                      author_user_id: int | None) -> dict:
    """Upsert пометки + синхронизация `wells.effectiveness_status` (§9 п.2).

    Синхронизация ОДНОСТОРОННЯЯ (журнал → скважина): статус скважины получает
    оценку самого позднего помеченного месяца. Обратно не работает — правка
    статуса в карточке скважины журнал не меняет.
    """
    from backend.models.doc_control_monthly_note import (
        EFFECTIVENESS_MARKS, DocControlMonthlyNote,
    )

    if not 1 <= month <= 12:
        raise ValueError(f"month должен быть 1..12, получено {month}")
    if effectiveness_mark and effectiveness_mark not in EFFECTIVENESS_MARKS:
        raise ValueError(
            f"effectiveness_mark должен быть одним из {EFFECTIVENESS_MARKS} или пустым",
        )

    note = (db.query(DocControlMonthlyNote)
            .filter(DocControlMonthlyNote.well_id == well_id,
                    DocControlMonthlyNote.year == year,
                    DocControlMonthlyNote.month == month).first())
    if note is None:
        note = DocControlMonthlyNote(well_id=well_id, year=year, month=month)
        db.add(note)
    note.effectiveness_mark = effectiveness_mark or None
    note.comment = (comment or "").strip() or None
    note.author_user_id = author_user_id
    note.updated_at = _kungrad_now()
    db.flush()

    # Последний ПОМЕЧЕННЫЙ месяц этой скважины (пустые пометки не считаются).
    latest = db.execute(sa.text("""
        SELECT effectiveness_mark FROM doc_control_monthly_note
        WHERE well_id = :w AND effectiveness_mark IS NOT NULL
        ORDER BY year DESC, month DESC LIMIT 1
    """), {"w": well_id}).scalar()

    # ⚠️ `wells.effectiveness_status` — СТАРОЕ поле с ДРУГИМ словарём:
    # null | "observation_only" | "ineffective" (см. models/wells.py:19).
    # Его уже правят радиокнопками во вкладке «Матрица документов»
    # (dcSetEffectiveness), и на нём завязана окраска матрицы.
    # Наши значения "effective"/"unclear" этот UI не понимает — запись их
    # сломала бы матрицу молча. Поэтому синхронизируем ТОЛЬКО общее для обоих
    # словарей значение "ineffective" и никогда не затираем чужое
    # "observation_only". Расширение словаря — отдельное решение пользователя.
    synced = None
    if latest == "ineffective":
        well = db.query(Well).filter(Well.id == well_id).first()
        if well is not None and well.effectiveness_status != "observation_only":
            well.effectiveness_status = "ineffective"
            synced = "ineffective"
    db.commit()
    return {"ok": True, "id": note.id, "latest_mark": latest,
            "well_effectiveness_status_synced": synced}


_MONTHS_RU = ("", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
              "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
_MARK_RU = {"effective": "Эффективно", "ineffective": "Неэффективно",
            "unclear": "Спорно"}


def export_monthly_works_xlsx(db: Session, year: int, month: int) -> Path:
    """Выгрузка вкладки «Работы по месяцам» в .xlsx (§9 п.5).

    Состав — те же строки и колонки, что на вкладке, включая комментарий
    и оценку оператора.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    data = compute_monthly_works(db, year, month)
    wb = Workbook()
    ws = wb.active
    ws.title = f"{_MONTHS_RU[month]} {year}"[:31]
    headers = ["Скв.", "Начало", "Окончание", "Вбросов", "Объём, л",
               "Первый вброс", "Последний вброс", "Продувок", "Часов замеров",
               "Манометр устье", "Манометр шлейф", "Этапы", "Реагенты",
               "Оценка", "Комментарий", "Автор"]
    ws.append(headers)
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="0F766E")
    for c in ws[1]:
        c.font = head_font
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center", vertical="center",
                                wrap_text=True)

    def _d(iso):
        return iso[:10] if iso else None

    for w in data["wells"]:
        ust = ", ".join(s["serial"] for s in w["sensors"] if s["location"] == "Устье")
        shl = ", ".join(s["serial"] for s in w["sensors"] if s["location"] == "Шлейф")
        ws.append([
            int(w["well_number"]) if w["well_number"].isdigit() else w["well_number"],
            _d(w["first_event"]), _d(w["last_event"]),
            w["n_reagent"] or None, w["qty_reagent"] or None,
            _d(w["first_reagent"]), _d(w["last_reagent"]),
            w["n_purge"] or None, w["sensor_hours"] or None,
            ust, shl,
            ", ".join(s["status"] for s in w["stages"]),
            ", ".join(f"{r['name']}×{r['count']}" for r in w["reagents"]),
            _MARK_RU.get(w["note"]["effectiveness_mark"] or "", ""),
            w["note"]["comment"] or "",
            w["note"]["author"] or "",
        ])
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"
    for i, width in enumerate([7, 12, 12, 9, 10, 13, 15, 10, 13, 18, 18, 22, 46,
                               14, 46, 14], 1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.row_dimensions[1].height = 30

    # Скрытые скважины с расхождением по датчику — отдельным блоком, чтобы
    # сигнал не терялся в выгрузке так же, как он не теряется на вкладке.
    if data["hidden_sensor_discrepancy"]:
        ws.append([])
        ws.append(["Скрыты (манометр числится, показаний нет): "
                   + ", ".join(h["well_number"]
                               for h in data["hidden_sensor_discrepancy"])])

    out_dir = Path("backend/static/generated/xlsx")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"Работы_{year}-{month:02d}.xlsx"
    wb.save(path)
    return path
