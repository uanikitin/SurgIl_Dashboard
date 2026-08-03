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

import shutil
from calendar import monthrange
from datetime import date
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session

from backend.documents.models import Document, DocumentItem, DocumentType
from backend.documents.services.financial_act import _build_rows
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
    wp = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == "work_plan", Document.deleted_at.is_(None))
        .filter(Document.period_year == s.year)
        .filter(Document.meta["well_no"].astext == str(well_number))
        .first()
    )
    if wp:
        checks.append(_check("work_plan", "План работ", OK, wp.doc_number or ""))
    else:
        checks.append(_check("work_plan", "План работ", MISS,
                             f"план работ на {s.year} г. не найден", fix["work_plan"]))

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
    items = (
        db.query(DocumentItem)
        .filter(DocumentItem.document_id.in_(act_ids),
                DocumentItem.work_group.in_(["optimization", "adaptation"]))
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

    return opt_result, adapt_result


# ─────────────────────── полный чек-лист документов ───────────────────────

def _get_all_wells_with_stages(db: Session) -> list[dict]:
    """Все скважины с их этапами (полный жизненный цикл)."""
    stages = (
        db.query(WellStatus, Well)
        .join(Well, Well.id == WellStatus.well_id)
        .filter(WellStatus.status.in_(STAGES))
        .order_by(Well.number.asc(), WellStatus.dt_start.asc())
        .all()
    )
    wells: dict[int, dict] = {}
    for st, well in stages:
        w = wells.setdefault(well.id, {
            "well_id": well.id,
            "well_number": str(well.number).strip(),
            "observation": None,
            "adaptation": None,
            "optimization": None,
            # Эффективность
            "effectiveness_status": getattr(well, "effectiveness_status", None) or "",
            "effectiveness_note": getattr(well, "effectiveness_note", None) or "",
            # Ручные галочки для отчётов
            "has_report": getattr(well, "has_report", False) or False,
            "report_approved": getattr(well, "report_approved", False) or False,
        })
        stage_data = {
            "id": st.id,
            "start": st.dt_start.date(),
            "end": st.dt_end.date() if st.dt_end else None,
            "completed": st.dt_end is not None,
        }
        if st.status == "Наблюдение":
            w["observation"] = stage_data
        elif st.status == "Адаптация":
            w["adaptation"] = stage_data
        elif st.status == "Оптимизация":
            w["optimization"] = stage_data
    return list(wells.values())


def _find_doc(db: Session, well_id: int, code: str, stage: str | None = None,
              meta_stage: str | None = None) -> Document | None:
    """Найти документ по типу и опционально этапу в meta."""
    q = (
        db.query(Document)
        .join(DocumentType, DocumentType.id == Document.doc_type_id)
        .filter(DocumentType.code == code, Document.well_id == well_id,
                Document.deleted_at.is_(None))
    )
    if meta_stage:
        q = q.filter(Document.meta["stage_status"].astext == meta_stage)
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
    ev = (
        db.query(Event)
        .filter(Event.well == well_number, Event.event_type == "reagent_injection")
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
    """Полный чек-лист обязательных документов по всем скважинам."""
    wells_data = _get_all_wells_with_stages(db)
    opt_history, adapt_history = _get_financial_history(db)
    today = date.today()

    result = []
    for w in wells_data:
        well_id = w["well_id"]
        wkey = w["well_number"]

        obs = w["observation"]
        adapt = w["adaptation"]
        opt = w["optimization"]

        # Определяем сценарий
        has_obs = obs is not None
        has_adapt = adapt is not None
        has_opt = opt is not None
        obs_completed = obs["completed"] if obs else False
        adapt_completed = adapt["completed"] if adapt else False
        opt_completed = opt["completed"] if opt else False

        # Последний этап
        last_stage = "optimization" if has_opt else ("adaptation" if has_adapt else "observation")
        last_completed = opt_completed if has_opt else (adapt_completed if has_adapt else obs_completed)

        # ─── НАБЛЮДЕНИЕ ───
        obs_docs = []
        if has_obs:
            # Акт приёма скважины
            doc = _find_doc(db, well_id, "well_acceptance")
            obs_docs.append(_doc_item(
                "well_acceptance", "Акт приёма скважины", "observation",
                OK if doc else MISS, doc,
                create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_acceptance"
            ))
            # Акт монтажа оборудования
            doc = _find_doc(db, well_id, "equipment_install")
            obs_docs.append(_doc_item(
                "equipment_install", "Акт монтажа оборудования", "observation",
                OK if doc else MISS, doc,
                create_url=f"/documents/equipment/new?well_id={well_id}&kind=install"
            ))

        # ─── АДАПТАЦИЯ ───
        adapt_docs = []
        if has_adapt:
            # Акт приёма на этап Адаптация
            doc = _find_doc(db, well_id, "well_stage_accept", meta_stage="Адаптация")
            adapt_docs.append(_doc_item(
                "stage_accept_adapt", "Акт приёма на этап Адаптация", "adaptation",
                OK if doc else MISS, doc,
                create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_stage_accept&stage=Адаптация"
            ))
            # План работ: по номеру скважины + году начала адаптации
            wp = (
                db.query(Document)
                .join(DocumentType, DocumentType.id == Document.doc_type_id)
                .filter(DocumentType.code == "work_plan", Document.deleted_at.is_(None))
                .filter(Document.period_year == adapt["start"].year)
                .filter(Document.meta["well_no"].astext == wkey)
                .first()
            )
            adapt_docs.append(_doc_item(
                "work_plan", "План работ", "adaptation",
                OK if wp else MISS, wp,
                create_url="/documents/work-plans"
            ))
            # Отчёт адаптации — ищем по названию (содержит "адаптац")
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
                state = OK if report.status == "approved" else WARN
                detail = f"«{report.title}» — {report.status}"
            else:
                state = MISS if adapt_completed else NA
                detail = "не сформирован" if adapt_completed else "в работе"
            adapt_docs.append({
                "id": "report_adapt", "label": "Отчёт Адаптации", "stage": "adaptation",
                "state": state, "doc_number": None, "doc_date": None, "detail": detail,
                "create_url": f"/adaptation-report/wizard?well_id={well_id}"
            })

            # Финансовый акт Адаптации (при завершении)
            adapt_acts = adapt_history.get(wkey, [])
            if adapt_acts:
                for ah in adapt_acts:
                    adapt_docs.append({
                        "id": "fin_act_adapt", "label": "Строка в фин. акте", "stage": "adaptation",
                        "state": OK, "doc_number": ah["act_number"],
                        "doc_date": f"{ah['month']:02d}.{ah['year']}",
                        "detail": f"{ah['amount']:,.0f} сум".replace(",", " ") if ah.get("amount") else ""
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
            # Акт приёма на этап Оптимизация
            doc = _find_doc(db, well_id, "well_stage_accept", meta_stage="Оптимизация")
            opt_docs.append(_doc_item(
                "stage_accept_opt", "Акт приёма на этап Оптимизация", "optimization",
                OK if doc else MISS, doc,
                create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_stage_accept&stage=Оптимизация"
            ))
            # Ежемесячные акты оптимизации
            opt_acts = opt_history.get(wkey, [])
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
        close_docs = []
        if last_completed:
            # Акт демонтажа
            doc = _find_doc(db, well_id, "equipment_remove")
            close_docs.append(_doc_item(
                "equipment_remove", "Акт демонтажа оборудования", "close",
                OK if doc else MISS, doc,
                create_url=f"/documents/equipment/new?well_id={well_id}&kind=remove"
            ))
            # Акт передачи/возврата скважины (оба кода эквивалентны)
            doc = _find_doc(db, well_id, "well_transfer")
            if not doc:
                doc = _find_doc(db, well_id, "well_stage_return")
            close_docs.append(_doc_item(
                "well_transfer", "Акт передачи/возврата скважины", "close",
                OK if doc else MISS, doc,
                create_url=f"/documents/well-handover/new?well_id={well_id}&kind=well_transfer"
            ))

        # ─── РЕАГЕНТЫ (ежемесячные акты дозирования) ───
        reagent_docs = []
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

            # Генерируем список месяцев
            cur = date(first_inj.year, first_inj.month, 1)
            while cur <= end_date:
                if (cur.year, cur.month) in reagent_months:
                    act = next((a for a in reagent_acts if a["year"] == cur.year and a["month"] == cur.month), None)
                    reagent_docs.append({
                        "id": f"reagent_{cur.year}_{cur.month}",
                        "label": f"Акт дозирования {cur.month:02d}.{cur.year}",
                        "stage": "reagent",
                        "state": OK,
                        "doc_number": act["doc_number"] if act else None,
                        "doc_date": None,
                        "detail": ""
                    })
                else:
                    reagent_docs.append({
                        "id": f"reagent_{cur.year}_{cur.month}",
                        "label": f"Акт дозирования {cur.month:02d}.{cur.year}",
                        "stage": "reagent",
                        "state": MISS,
                        "doc_number": None,
                        "doc_date": None,
                        "detail": "",
                        "create_url": f"/documents/reagent-expense/new?well_id={well_id}&year={cur.year}&month={cur.month}"
                    })
                # Следующий месяц
                if cur.month == 12:
                    cur = date(cur.year + 1, 1, 1)
                else:
                    cur = date(cur.year, cur.month + 1, 1)

        # Помесячный контроль ТОЛЬКО для оптимизации
        # Адаптация выставляется один раз при завершении (скважино-операция)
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

        result.append({
            "well_id": well_id,
            "well_number": wkey,
            "effectiveness_status": w.get("effectiveness_status", ""),
            "effectiveness_note": w.get("effectiveness_note", ""),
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
            exp_days = sum((e - s).days for s, e in intervals)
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

# Маппинг code → подпапка
_STAGE_FOLDER = {
    "well_acceptance": "наблюдение",
    "equipment_install": "наблюдение",
    "equipment_remove": "наблюдение",
    "well_transfer": "наблюдение",
    "well_stage_accept": None,  # зависит от meta.stage
    "work_plan": "адаптация",
    "financial_act": "финансовые_акты",
    "financial_invoice": "финансовые_акты",
    "reagent_expense": "реагенты",
}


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
        <well_number>/
          наблюдение/
          адаптация/
          оптимизация/
          реагенты/
          финансовые_акты/

    Возвращает:
      {"exported": [...], "updated": [...], "missing_pdf": [...], "errors": [...]}
    """
    from backend.models.wells import Well

    base = Path(base_path)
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

    exported = []
    updated = []
    missing_pdf = []
    errors = []

    for doc in docs:
        # Определяем номер скважины
        well_number = None
        if doc.well_id and doc.well_id in wells:
            well_number = wells[doc.well_id]
        elif doc.meta and doc.meta.get("well_no"):
            well_number = str(doc.meta["well_no"])

        if not well_number:
            continue  # Пропускаем документы без привязки к скважине

        # Фильтр по выбранным скважинам
        if selected_wells and well_number not in selected_wells:
            continue

        # Определяем папку этапа
        doc_code = doc.doc_type.code if doc.doc_type else None
        stage_folder = _STAGE_FOLDER.get(doc_code)

        # Для акта приёма на этап — смотрим meta.stage
        if doc_code == "well_stage_accept" and doc.meta:
            meta_stage = doc.meta.get("stage", "")
            if "адаптац" in meta_stage.lower():
                stage_folder = "адаптация"
            elif "оптимиз" in meta_stage.lower():
                stage_folder = "оптимизация"
            else:
                stage_folder = "наблюдение"

        if not stage_folder:
            stage_folder = "прочее"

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

        # Создаём папку назначения
        dest_dir = base / str(well_number) / stage_folder
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / filename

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

    # Уникальные скважины в результате
    exported_wells = set(e["well"] for e in exported) | set(u["well"] for u in updated)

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

    Логика: смотрим в pressure_readings какие sensor_id_tube и sensor_id_line
    записывали данные на эту дату. Это 100% точный источник — если есть давление,
    значит был датчик.

    Returns:
        {"tube": {"serial": "U2401-001", "type": "Датчик давления"},
         "line": {"serial": "U2401-002", "type": "Датчик давления"}}
    """
    from sqlalchemy import text
    from backend.db_pressure import PressureSessionLocal

    result = {"tube": None, "line": None}
    sensor_ids = {"tube": None, "line": None}

    try:
        # Шаг 1: Получаем sensor_id из pressure_readings на дату этапа
        pdb = PressureSessionLocal()
        stage_str = stage_date.strftime("%Y-%m-%d")

        # Берём первые 20 записей после пропуска первых 5 артефактов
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

        # Ищем первые ненулевые sensor_id с ненулевым давлением
        for row in rows:
            sid_tube, sid_line, p_tube, p_line = row
            if sensor_ids["tube"] is None and sid_tube is not None and p_tube is not None and p_tube > 0:
                sensor_ids["tube"] = sid_tube
            if sensor_ids["line"] is None and sid_line is not None and p_line is not None and p_line > 0:
                sensor_ids["line"] = sid_line
            if sensor_ids["tube"] is not None and sensor_ids["line"] is not None:
                break

        pdb.close()

        # Шаг 2: Получаем серийные номера из lora_sensors и модель из equipment
        from backend.models.lora_sensor import LoRaSensor
        from backend.models.equipment import Equipment

        if sensor_ids["tube"]:
            lora = db.query(LoRaSensor).filter(LoRaSensor.id == sensor_ids["tube"]).first()
            if lora:
                # Получаем модель из equipment.name (например "SMOD-PT-60")
                equip = db.query(Equipment).filter(Equipment.serial_number == lora.serial_number).first()
                model = equip.name if equip and equip.name else "SMOD-PT-60"
                result["tube"] = {
                    "serial": lora.serial_number,
                    "name": model,  # модель оборудования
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
