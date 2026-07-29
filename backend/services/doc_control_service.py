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

from calendar import monthrange
from datetime import date
from decimal import Decimal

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

    # План работ: по номеру скважины + году начала (упрощение принято, ТЗ §3.2)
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


# ─────────────────────── публичная функция ───────────────────────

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
    return {
        "year": year,
        "month": month,
        "act": ({"id": act.id, "doc_number": act.doc_number} if act is not None else None),
        "amount_source": amount_source,
        "warnings": fa_warnings,
        "wells": sorted(wells.values(), key=lambda w: (len(w["well_number"]), w["well_number"])),
        "totals": {"amount": _num(total), "amount_with_vat": _num(total_vat)},
    }


# ─────────────────────── финансовый контроль ───────────────────────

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
