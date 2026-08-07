"""Сервис финансового акта («Акт приёма-передачи выполненных работ»).

Мульти-скважинный ежемесячный акт: собирает 3 группы работ за календарный месяц
из БД (WellStatus + Event), считает стоимость/НДС/итоги, создаёт Document +
DocumentItems (well_id=NULL, скважина хранится построчно в DocumentItem.well_number).

Правила (согласованы с пользователем):
- Адаптация     — фикс. цена за скважино-операцию (кол-во справочно, на сумму не влияет).
- Оптимизация   — цена_за_месяц / дней_в_месяце × отработанных суток (с разбивкой по ценам).
- Дозирование   — счёт Event по реагентам группы 'foam' × цена/операцию.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_EVEN

import sqlalchemy as sa
from sqlalchemy.orm import Session

from num2words import num2words

from backend.documents.models import Document, DocumentItem, DocumentType
from backend.models.wells import Well
from backend.models.well_status import WellStatus
from backend.models.events import Event
from backend.models.reagent_catalog import ReagentCatalog

VAT_RATE = Decimal("0.12")
CONTRACT_REF = "2/24-09 от 24.09.2024"
Q2 = Decimal("0.01")


def _money(x) -> Decimal:
    return Decimal(str(x)).quantize(Q2, rounding=ROUND_HALF_EVEN)


def _period(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def _fmt_range(d1: date, d2: date) -> str:
    """Компактный диапазон дат: '22-30.04.2026' (в одном месяце),
    '09.03-21.04.2026' (в одном году), иначе полные даты."""
    if d1 > d2:
        d1, d2 = d2, d1
    if (d1.year, d1.month) == (d2.year, d2.month):
        return f"{d1.day:02d}-{d2.day:02d}.{d1.month:02d}.{d1.year}"
    if d1.year == d2.year:
        return f"{d1.day:02d}.{d1.month:02d}-{d2.day:02d}.{d2.month:02d}.{d1.year}"
    return f"{d1.strftime('%d.%m.%Y')}-{d2.strftime('%d.%m.%Y')}"


_MONTH_RU = ["", "января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря"]


def _period_label_ru(year: int, month: int) -> str:
    """Русский период: '01-30 июня 2026'."""
    _, last = monthrange(year, month)
    return f"01-{last:02d} {_MONTH_RU[month]} {year}"


# ─────────────────────────── пропись (сум/тийин) ───────────────────────────

def _tiyin_word(n: int) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return "тийинов"
    d = n % 10
    if d == 1:
        return "тийин"
    if d in (2, 3, 4):
        return "тийна"
    return "тийнов"


def amount_in_words_ru(amount: Decimal) -> str:
    amount = _money(amount)
    whole = int(amount)
    kop = int((amount - whole) * 100)
    words = num2words(whole, lang="ru")
    words = words[:1].upper() + words[1:]
    return f"{words} сум {kop:02d} {_tiyin_word(kop)}"


def amount_in_words_en(amount: Decimal) -> str:
    amount = _money(amount)
    whole = int(amount)
    kop = int((amount - whole) * 100)
    words = num2words(whole, lang="en").replace(" and ", " ").replace(",", "")
    words = words[:1].upper() + words[1:]
    return f"{words} UZS and {kop:02d} tiyins"


# ─────────────────────────── цены ───────────────────────────

def _price_for(db: Session, work_type: str, well_id: int | None, on_date: date) -> Decimal | None:
    """Цена на дату: приоритет строки по скважине над общей (well_id IS NULL)."""
    row = db.execute(sa.text("""
        SELECT price_per_unit FROM contract_price
        WHERE work_type = :wt AND effective_from <= :d
          AND (well_id = :wid OR well_id IS NULL)
        ORDER BY (well_id IS NULL) ASC, effective_from DESC
        LIMIT 1
    """), {"wt": work_type, "d": on_date, "wid": well_id}).fetchone()
    return Decimal(str(row[0])) if row else None


def _opt_monthly_on(db: Session, well_id: int | None, on_date: date) -> Decimal | None:
    return _price_for(db, "optimization", well_id, on_date)


# ─────────────────────────── сборка строк ───────────────────────────

def _load_transition_starts(db: Session, dt_from: datetime, dt_to: datetime) -> set[tuple[int, date]]:
    """Множество (well_id, дата) стартов ЛЮБЫХ статусов скважин в окне
    [dt_from-1д, dt_to+1д] (запас на случай, если dt_end статуса попадает
    на границу окна). Используется, чтобы понять: день dt_end.date() уже
    принадлежит СЛЕДУЮЩЕМУ статусу той же скважины (тогда факт. последний
    день предыдущего статуса = dt_end.date() - 1), или это разрыв
    (следующий статус начался позже) — тогда dt_end.date() ещё принадлежит
    текущему статусу."""
    lo = dt_from - timedelta(days=1)
    hi = dt_to + timedelta(days=1)
    rows = db.execute(sa.text(
        "SELECT well_id, dt_start FROM well_status WHERE dt_start >= :lo AND dt_start <= :hi"
    ), {"lo": lo, "hi": hi}).fetchall()
    return {(r[0], r[1].date()) for r in rows}


def _last_status_day(well_id: int, dt_end: datetime | None, window_end: date,
                     transition_starts: set[tuple[int, date]]) -> date:
    """Последний ФАКТИЧЕСКИЙ (отработанный) календарный день статуса.

    `dt_end` в WellStatus — момент фиксации перехода, но не всегда «полночь
    следующего дня»: иногда это конец последнего рабочего дня (тогда
    dt_end.date() и есть последний факт. день), а иногда — начало разрыва
    перед следующим статусом, который стартует В ТОТ ЖЕ календарный день
    (тогда день уже принадлежит следующему статусу, последний факт. день =
    dt_end.date() - 1). Отличает эти случаи наличие ДРУГОГО статуса той же
    скважины с dt_start.date() == dt_end.date() — см. `transition_starts`.
    Если статус ещё не завершён (dt_end is None) — статус длится до конца окна.
    """
    if dt_end is None:
        return window_end
    end_date = dt_end.date()
    if (well_id, end_date) in transition_starts:
        return end_date - timedelta(days=1)
    return end_date


def _clip(status: WellStatus, p_start: date, p_end: date,
         transition_starts: set[tuple[int, date]]) -> tuple[date, date] | None:
    s = max(status.dt_start.date(), p_start)
    e = min(_last_status_day(status.well_id, status.dt_end, p_end, transition_starts), p_end)
    if e < s:
        return None
    return s, e


def _merge_intervals(intervals: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Объединяет пересекающиеся/смежные интервалы [(s1,e1), ...] → [(S,E), ...]."""
    if not intervals:
        return []
    sorted_ivs = sorted(intervals, key=lambda x: x[0])
    merged: list[list[date]] = [[sorted_ivs[0][0], sorted_ivs[0][1]]]
    for s, e in sorted_ivs[1:]:
        # смежные (s <= prev_end + 1 день) или пересекающиеся
        if s <= merged[-1][1] + timedelta(days=1):
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def _wells_by_status(db: Session, status_name: str, dt_from: datetime, dt_to: datetime):
    """WellStatus нужного статуса, пересекающиеся с периодом, с номером скважины."""
    return (
        db.query(WellStatus, Well.number)
        .join(Well, Well.id == WellStatus.well_id)
        .filter(WellStatus.status == status_name)
        .filter(WellStatus.dt_start <= dt_to)
        .filter(sa.or_(WellStatus.dt_end.is_(None), WellStatus.dt_end >= dt_from))
        .order_by(Well.number.asc(), WellStatus.dt_start.asc())
        .all()
    )


ADAPT_MIN_DAYS = 1    # адаптация < 1 дня = ошибка (исключаем)
ADAPT_WARN_DAYS = 5   # адаптация < 5 дней = предупреждение (ориентир ~10)

DOSING_CFG = [
    ("foam", "foam_dosing", "Дозирование пенных реагентов / Foam reagent dosing"),
    ("inhibitor", "inhibitor_dosing", "Дозирование ингибирующих реагентов / Inhibitor reagent dosing"),
]


def _adaptation_by_well(db: Session, dt_from, dt_to) -> dict:
    """Завершённые в периоде адаптации по скважине + валидация длительности."""
    completed = (
        db.query(WellStatus, Well.number)
        .join(Well, Well.id == WellStatus.well_id)
        .filter(WellStatus.status == "Адаптация")
        .filter(WellStatus.dt_end.isnot(None))
        .filter(WellStatus.dt_end >= dt_from, WellStatus.dt_end <= dt_to)
        .order_by(Well.number.asc(), WellStatus.dt_end.asc())
        .all()
    )
    transition_starts = _load_transition_starts(db, dt_from, dt_to)
    out: dict[str, dict] = {}
    for st, well_no in completed:
        # dt_end у завершённой адаптации всегда задан — window_end здесь не
        # используется (запасное значение на случай None, которого не бывает)
        end_day = _last_status_day(st.well_id, st.dt_end, st.dt_end.date(), transition_starts)
        d = out.setdefault(str(well_no), {
            "well_id": st.well_id, "count": 0,
            "start": st.dt_start.date(), "end": end_day,
        })
        d["count"] += 1
        d["start"] = min(d["start"], st.dt_start.date())
        d["end"] = max(d["end"], end_day)
    for d in out.values():
        d["days"] = (d["end"] - d["start"]).days + 1
        d["valid"] = d["days"] >= ADAPT_MIN_DAYS
        d["warn_short"] = d["valid"] and d["days"] < ADAPT_WARN_DAYS
    return out


def _opt_by_well(db: Session, p_start, p_end, dt_from, dt_to) -> dict:
    """Интервалы оптимизации по скважине (клип по месяцу)."""
    transition_starts = _load_transition_starts(db, dt_from, dt_to)
    out: dict[str, dict] = {}
    for st, well_no in _wells_by_status(db, "Оптимизация", dt_from, dt_to):
        s = max(st.dt_start.date(), p_start)
        e = min(_last_status_day(st.well_id, st.dt_end, p_end, transition_starts), p_end)
        if e >= s:
            o = out.setdefault(str(well_no), {"well_id": st.well_id, "intervals": []})
            o["intervals"].append((s, e))
    return out


def _optimization_continuation(db: Session, well_id: int, well_number: str,
                               year: int, month: int) -> dict:
    """Сверка «продолжить/прекратить» для скважины из акта месяца (year, month):
    сравнивает членство в статусе «Оптимизация» с месяцем N+1
    (ТЗ docs/tz/TZ_work_termination_control.md §2, §8 — приоритетные решения
    заказчика). Чистая функция, только чтение WellStatus через `_wells_by_status`,
    ничего не пересчитывает задним числом и не хранит — on-the-fly, как весь
    остальной `get_well_catalog`.

    Возвращает {"status": "continue"|"stop"|"unknown",
                "other_stage_active": "adaptation"|"observation"|None,
                "returned_in": "MM.YYYY"|None}.
    other_stage_active/returned_in — только информационные пометки (§2.3, ОВ-2),
    на "status" не влияют (скоуп сверки — только категория «Оптимизация», ОВ-1).
    """
    year_n1, month_n1 = (year + 1, 1) if month == 12 else (year, month + 1)
    p_start_n1, p_end_n1 = _period(year_n1, month_n1)
    today = date.today()
    if today < p_start_n1:
        return {"status": "unknown", "other_stage_active": None, "returned_in": None}

    # используем только то, что уже накопилось в WellStatus на дату проверки —
    # если месяц N+1 ещё не закончился, окно клипуется по today (§2.1 ТЗ)
    window_end = min(p_end_n1, today)
    dt_from_n1 = datetime.combine(p_start_n1, time.min)
    dt_to_n1 = datetime.combine(window_end, time.max)

    wkey = str(well_number).strip()
    in_opt_n1 = any(str(no).strip() == wkey
                    for _, no in _wells_by_status(db, "Оптимизация", dt_from_n1, dt_to_n1))
    if in_opt_n1:
        return {"status": "continue", "other_stage_active": None, "returned_in": None}

    other_stage_active = None
    for status_name, tag in (("Адаптация", "adaptation"), ("Наблюдение", "observation")):
        if any(str(no).strip() == wkey
               for _, no in _wells_by_status(db, status_name, dt_from_n1, dt_to_n1)):
            other_stage_active = tag
            break

    # ОВ-2: скважина вернулась в Оптимизацию позже (N+2 и далее) — только
    # информационная пометка, "status" остаётся "stop" для акта месяца N.
    returned = (db.query(WellStatus)
                .filter(WellStatus.well_id == well_id, WellStatus.status == "Оптимизация",
                        WellStatus.dt_start > dt_to_n1)
                .order_by(WellStatus.dt_start.asc()).first())
    returned_in = f"{returned.dt_start.month:02d}.{returned.dt_start.year}" if returned else None

    return {"status": "stop", "other_stage_active": other_stage_active, "returned_in": returned_in}


def _build_rows(db: Session, year: int, month: int, decisions: dict | None = None):
    """Строит строки акта с учётом ПО-СКВАЖИННЫХ решений.

    decisions: {well_number: {"mode": "adaptation"|"ineffective"|"exclude",
                              "reagents": bool, "time": bool}}
    Возвращает (rows, catalog, warnings). catalog — данные для панели «Скважины и этапы».
    Без decisions вывод = поведению по умолчанию (адаптация оплачивается, реагенты — в оптимизации).
    """
    decisions = decisions or {}
    p_start, p_end = _period(year, month)
    dim = monthrange(year, month)[1]
    dt_from = datetime.combine(p_start, time.min)
    dt_to = datetime.combine(p_end, time.max)

    adapt = _adaptation_by_well(db, dt_from, dt_to)
    opt = _opt_by_well(db, p_start, p_end, dt_from, dt_to)

    # Реагентные события по скважине (для гейтинга по периодам).
    # Окно шире месяца акта: адаптация относится к акту ПО ДАТЕ ОКОНЧАНИЯ, но
    # может начаться в прошлом месяце, и при «неэффективна» химию возвращаем за
    # ВЕСЬ период адаптации. Скв.103: адаптация 07.04–06.05, все 48 вбросов —
    # в апреле; при окне «только май» они терялись и скважина выпадала из акта.
    ev_from = dt_from
    if adapt:
        earliest = min(d["start"] for d in adapt.values())
        ev_from = min(ev_from, datetime.combine(earliest, time.min))

    grp_of = dict(db.query(ReagentCatalog.name, ReagentCatalog.act_group)
                  .filter(ReagentCatalog.act_group.in_(["foam", "inhibitor"])).all())
    events_by_well: dict[str, list] = {}
    if grp_of:
        for well, reagent, et in (db.query(Event.well, Event.reagent, Event.event_time)
                .filter(Event.event_time >= ev_from, Event.event_time <= dt_to)
                .filter(Event.reagent.in_(list(grp_of.keys())))
                .filter(Event.qty.isnot(None), Event.qty > 0).all()):
            wkey = str(well).strip()
            if wkey:
                events_by_well.setdefault(wkey, []).append((et, grp_of.get(reagent)))

    def opt_row(well_id, wkey, s, e):
        worked = (e - s).days + 1
        if worked <= 0:
            return None
        amount = Decimal("0")
        for i in range(worked):
            monthly = _opt_monthly_on(db, well_id, s + timedelta(days=i)) or Decimal("0")
            amount += _money(monthly / Decimal(dim))
        daily = (_opt_monthly_on(db, well_id, s) or Decimal("0")) / Decimal(dim)
        return _row("optimization",
                    "Оптимизация (по формуле дни/дней в месяце × ежемесячный платёж) / Optimization",
                    wkey, _fmt_range(s, e), "сут", worked, _money(daily), amount=amount)

    rows: list[dict] = []
    warnings: list[str] = []
    catalog: list[dict] = []
    reagent_intervals: dict[str, list] = {}  # wkey -> интервалы для подсчёта реагентов

    # ── Адаптация: решение по скважине (расчёт по галочкам) ──
    # Галочки: adaptation_fee (185М), time (дни→оптимизация), reagents (дозирование)
    # mode — пункт договора (4.2/4.3.1/4.3.2) для отчётности, НЕ влияет на расчёт
    for wkey in sorted(adapt, key=lambda x: (len(x), x)):
        d = adapt[wkey]
        dec = decisions.get(wkey, {})
        # mode по умолчанию: adaptation (если валидна), иначе exclude
        default_mode = "adaptation" if d["valid"] else "exclude"
        mode = dec.get("mode", default_mode)
        # галочки: по умолчанию для adaptation=185М, для остальных по старой логике
        default_fee = mode in ("adaptation", "4.2", "4.3.1", "effective")
        adaptation_fee = bool(dec.get("adaptation_fee", default_fee))
        reimb_time = bool(dec.get("time", False))
        reimb_reagents = bool(dec.get("reagents", mode in ("ineffective", "4.3.2")))

        w_warn = []
        if not d["valid"]:
            w_warn.append(f"адаптация < {ADAPT_MIN_DAYS} дня ({d['days']} дн) — исключена")
            mode = "exclude"
            adaptation_fee = False
        elif d["warn_short"]:
            w_warn.append(f"адаптация {d['days']} дн (< ориентира {ADAPT_WARN_DAYS}) — проверить")

        # 185М по галочке adaptation_fee
        if adaptation_fee:
            price = _price_for(db, "adaptation", d["well_id"], p_start) or Decimal("0")
            rows.append(_row("adaptation", "Адаптация / Adaptation", wkey,
                             _fmt_range(d["start"], d["end"]), "скв операция",
                             d["count"], price, amount=price * Decimal(d["count"])))

        # ВРЕМЯ — клип по месяцу: сумма считается как дни/дней_в_месяце ×
        # ежемесячный платёж, где dim — дни МЕСЯЦА АКТА. Дни прошлого месяца
        # сюда тянуть нельзя: они либо уже оплачены его актом, либо будут
        # посчитаны по чужому знаменателю.
        clip_start = max(d["start"], p_start)
        clip_end = min(d["end"], p_end)
        if clip_end >= clip_start and reimb_time:
            # добавляем в opt для объединения с оптимизацией → одна строка
            o = opt.setdefault(wkey, {"well_id": d["well_id"], "intervals": []})
            o["intervals"].append((clip_start, clip_end))

        # РЕАГЕНТЫ — за ВЕСЬ период адаптации, без клипа по месяцу.
        # Химия возвращается целиком за этап; если этап захватил прошлый месяц,
        # его вбросы тоже входят в этот акт (акт привязан к дате ОКОНЧАНИЯ
        # этапа, поэтому раньше их не выставлял никто).
        if reimb_reagents:
            reagent_intervals.setdefault(wkey, []).append((d["start"], d["end"]))

        warnings.extend(f"скв.{wkey}: {w}" for w in w_warn)
        catalog.append({"well": wkey, "stage": "adaptation",
                        "period": _fmt_range(d["start"], d["end"]), "days": d["days"],
                        "valid": d["valid"], "mode": mode,
                        "adaptation_fee": adaptation_fee, "reagents": reimb_reagents,
                        "time": reimb_time, "warnings": w_warn})

    # ── Оптимизация (реальный статус): всегда billable, реагенты за период оптимизации ──
    # Интервалы могут включать добавленные из адаптации (exclude/ineffective + time)
    for wkey in sorted(opt, key=lambda x: (len(x), x)):
        o = opt[wkey]
        # объединяем все интервалы (адаптация+оптимизация) → одна строка
        merged = _merge_intervals(o["intervals"])
        if not merged:
            continue
        # считаем сумму по дням всех интервалов
        total_amount = Decimal("0")
        total_days = 0
        for s, e in merged:
            days = (e - s).days + 1
            total_days += days
            for i in range(days):
                monthly = _opt_monthly_on(db, o["well_id"], s + timedelta(days=i)) or Decimal("0")
                total_amount += _money(monthly / Decimal(dim))
        if total_days <= 0:
            continue
        # одна строка с объединённым периодом (от начала первого до конца последнего)
        period_start = merged[0][0]
        period_end = merged[-1][1]
        daily = (_opt_monthly_on(db, o["well_id"], period_start) or Decimal("0")) / Decimal(dim)
        rows.append(_row("optimization",
                         "Оптимизация (по формуле дни/дней в месяце × ежемесячный платёж) / Optimization",
                         wkey, _fmt_range(period_start, period_end), "сут", total_days, _money(daily), amount=total_amount))
        reagent_intervals.setdefault(wkey, []).extend(merged)
        catalog.append({"well": wkey, "stage": "optimization", "period": _fmt_range(period_start, period_end),
                        "days": total_days, "mode": "optimization", "warnings": [],
                        "next_period": _optimization_continuation(db, o["well_id"], wkey, year, month)})

    # ── Дозирование: подсчёт реагентов по собранным интервалам скважин ──
    dosing = {"foam": [], "inhibitor": []}
    for wkey, intervals in reagent_intervals.items():
        foam, inhib = [], []
        for et, g in events_by_well.get(wkey, []):
            if any(s <= et.date() <= e for s, e in intervals):
                (foam if g == "foam" else inhib).append(et)
        if foam:
            dosing["foam"].append((wkey, foam))
        if inhib:
            dosing["inhibitor"].append((wkey, inhib))
    for grp, work_group, title in DOSING_CFG:
        for wkey, ets in sorted(dosing[grp], key=lambda kv: (len(kv[0]), kv[0])):
            w = db.query(Well).filter(sa.cast(Well.number, sa.String) == wkey).first()
            price = _price_for(db, work_group, w.id if w else None, p_start) or Decimal("0")
            rows.append(_row(work_group, title, wkey,
                             _fmt_range(min(ets).date(), max(ets).date()), "операция",
                             len(ets), price, amount=price * Decimal(len(ets))))

    return rows, catalog, warnings


def _row(work_group, work_type, well_number, period_label, unit, qty, price, amount):
    amount = _money(amount)
    vat = _money(amount * VAT_RATE)
    return {
        "work_group": work_group,
        "work_type": work_type,
        "well_number": well_number,
        "period_label": period_label,
        "unit": unit,
        "quantity": int(qty),
        "price_per_unit": _money(price),
        "amount": amount,
        "vat_amount": vat,
        "amount_with_vat": _money(amount + vat),
    }


def create_invoice_from_act(db: Session, act_id: int,
                            created_by_name: str | None = None) -> Document:
    """Счёт-фактура ИЗ акта: копирует строки и итоги (сумма ГАРАНТИРОВАННО = акту),
    свой номер (СФ), привязка parent_id=act. Одна СФ на акт (пересобирается)."""
    act = db.query(Document).filter(Document.id == act_id).first()
    if not act:
        raise ValueError("Акт не найден")
    dt = db.query(DocumentType).filter(DocumentType.code == "financial_invoice").first()
    if not dt:
        raise ValueError("DocumentType 'financial_invoice' не найден (нужен сидинг)")
    year, month = int(act.period_year), int(act.period_month)

    # rebuild: удалить прежние СФ за этот период (сохранив номер)
    existing = (db.query(Document)
                .filter(Document.doc_type_id == dt.id,
                        Document.period_year == year, Document.period_month == month).all())
    old_no = next((e.meta.get("invoice_seq") for e in existing if e.meta and e.meta.get("invoice_seq")), None)
    if existing:
        ids = [e.id for e in existing]
        db.query(DocumentItem).filter(DocumentItem.document_id.in_(ids)).delete(synchronize_session=False)
        db.query(Document).filter(Document.id.in_(ids)).delete(synchronize_session=False)
        db.flush()
    if old_no:
        seq = int(old_no)
    else:
        maxno = db.query(
            sa.func.max(sa.cast(Document.meta["invoice_seq"].astext, sa.Integer))
        ).filter(Document.doc_type_id == dt.id).scalar() or 0
        seq = int(maxno) + 1

    meta = dict(act.meta or {})          # копия итогов/прописи из акта → сумма идентична
    meta["invoice_seq"] = seq
    meta["invoice_no"] = f"{seq}-c"
    meta["act_ref"] = act.doc_number

    inv_doc_number = f"INV-{year % 100:02d}-{month:02d}"
    inv = Document(
        doc_type_id=dt.id, doc_number=inv_doc_number, well_id=None,
        period_start=act.period_start, period_end=act.period_end,
        period_month=month, period_year=year, status="draft",
        created_by_name=created_by_name, parent_id=act.id, meta=meta,
    )
    db.add(inv)
    db.flush()
    for it in act.items:
        db.add(DocumentItem(
            document_id=inv.id, line_number=it.line_number, work_type=it.work_type,
            work_group=it.work_group, well_number=it.well_number, period_label=it.period_label,
            unit=it.unit, quantity=it.quantity, price_per_unit=it.price_per_unit,
            amount=it.amount, vat_amount=it.vat_amount, amount_with_vat=it.amount_with_vat,
        ))
    db.flush()
    return inv


def get_well_catalog(db: Session, year: int, month: int, decisions: dict | None = None):
    """Каталог «Скважины и этапы» + предупреждения (на лету, для панели ревизии)."""
    _, catalog, warnings = _build_rows(db, year, month, decisions)
    return catalog, warnings


# ─────────────────────────── публичное API ───────────────────────────

_DEFAULT_SIGS = [
    {"side": "customer", "position_ru": "Председатель Правления",
     "position_en": "Chairman of the Board", "name_ru": "Исраилов У. Т.", "name_en": "Israilov U. T."},
    {"side": "customer", "position_ru": "Первый Заместитель Председателя Правления",
     "position_en": "First Deputy Chairman of the Board", "name_ru": "Cho Eun Sang", "name_en": "Cho Eun Sang"},
    {"side": "contractor", "position_ru": "Директор",
     "position_en": "Director", "name_ru": "Яцкив А. П.", "name_en": "Yatskiv A. P."},
]


def build_financial_act(db: Session, year: int, month: int,
                        created_by_name: str | None = None,
                        header_sigs: list | None = None,
                        sign_sigs: list | None = None,
                        excluded_wells: list | None = None,
                        continue_clause: str = "3.9",
                        stop_clause: str = "3.17",
                        well_decisions: dict | None = None) -> Document:
    """Создаёт (или пересобирает) черновик финансового акта за месяц.

    header_sigs / sign_sigs: списки подписантов (dict) для ШАПКИ и ПОДПИСЕЙ — независимо.
    excluded_wells: номера скважин, по которым «прекратить работы» (остальные — «продолжить»).
    continue_clause / stop_clause: пункты Договора для решений."""
    dt = db.query(DocumentType).filter(DocumentType.code == "financial_act").first()
    if not dt:
        raise ValueError("DocumentType 'financial_act' не найден (нужен сидинг)")

    p_start, p_end = _period(year, month)

    # rebuild: акт за период уникален по doc_number. Существующий акт ПЕРЕСОБИРАЕМ
    # НА МЕСТЕ (сохраняем id) — иначе id «плывёт» при каждой пересборке и ломаются
    # превью/ссылки («Акт не найден») и привязка СФ (parent_id). Номер акта (act_no) сохраняем.
    existing = (db.query(Document)
                .filter(Document.doc_type_id == dt.id,
                        Document.period_year == year, Document.period_month == month)
                .all())
    # Fallback: ищем также по doc_number (может быть документ с другим doc_type_id)
    new_format = f"ACT-{year % 100:02d}-{month:02d}"
    old_format_pattern = f"Акт №% {_period_label_ru(year, month)}"
    existing_by_number = (db.query(Document)
                          .filter(sa.or_(
                              Document.doc_number == new_format,
                              Document.doc_number.like(old_format_pattern)
                          ))
                          .all())
    # Объединяем (без дубликатов по id)
    all_existing_ids = {e.id for e in existing}
    for e in existing_by_number:
        if e.id not in all_existing_ids:
            existing.append(e)
            all_existing_ids.add(e.id)
    old_act_no = next((e.meta.get("act_no") for e in existing if e.meta and e.meta.get("act_no")), None)
    keep = existing[0] if existing else None
    extras = existing[1:] if existing else []
    if extras:
        # аномалия (>1 акта за период) — лишние удаляем вместе с их дочерними СФ
        ids = [e.id for e in extras]
        child_ids = [c[0] for c in db.query(Document.id)
                     .filter(Document.parent_id.in_(ids)).all()]
        drop_ids = list(dict.fromkeys(ids + child_ids))
        db.query(DocumentItem).filter(DocumentItem.document_id.in_(drop_ids)).delete(synchronize_session=False)
        db.query(Document).filter(Document.id.in_(drop_ids)).delete(synchronize_session=False)
        db.flush()

    # сквозной номер акта: при пересборке периода — прежний; иначе следующий глобальный
    if old_act_no:
        seq = int(old_act_no)
    else:
        max_no = db.query(
            sa.func.max(sa.cast(Document.meta["act_no"].astext, sa.Integer))
        ).filter(Document.doc_type_id == dt.id).scalar() or 0
        seq = int(max_no) + 1

    rows, well_catalog, warnings = _build_rows(db, year, month, well_decisions)
    total = sum((r["amount"] for r in rows), Decimal("0"))
    total_vat = sum((r["vat_amount"] for r in rows), Decimal("0"))
    total_with_vat = sum((r["amount_with_vat"] for r in rows), Decimal("0"))
    # порядок скважин — как в таблице (по группам, порядок первого появления)
    wells = list(dict.fromkeys(r["well_number"] for r in rows if r["well_number"]))
    # решения: по умолчанию все «продолжить», выбранные — «прекратить»
    excl = {str(w).strip() for w in (excluded_wells or [])}
    stop_wells = [w for w in wells if w in excl]
    continue_wells = [w for w in wells if w not in excl]

    meta_val = {
        "act_no": seq,
        "contract_ref": CONTRACT_REF,
        "total_amount": str(_money(total)),
        "total_vat": str(_money(total_vat)),
        "total_with_vat": str(_money(total_with_vat)),
        "total_with_vat_words_ru": amount_in_words_ru(total_with_vat),
        "total_with_vat_words_en": amount_in_words_en(total_with_vat),
        "total_vat_words_ru": amount_in_words_ru(total_vat),
        "total_vat_words_en": amount_in_words_en(total_vat),
        "wells": wells,
        "continue_wells": continue_wells,
        "stop_wells": stop_wells,
        "continue_clause": continue_clause,
        "stop_clause": stop_clause,
        "well_catalog": well_catalog,     # для панели «Скважины и этапы»
        "well_decisions": well_decisions or {},
        "warnings": warnings,
        "header_sigs": header_sigs if header_sigs is not None else _DEFAULT_SIGS,
        "sign_sigs": sign_sigs if sign_sigs is not None else _DEFAULT_SIGS,
    }

    doc_number_new = f"ACT-{year % 100:02d}-{month:02d}"
    if keep is not None:
        # пересборка на месте — id сохраняется, СФ остаётся привязанной
        keep.status = "draft"
        keep.created_by_name = created_by_name
        keep.period_start, keep.period_end = p_start, p_end
        keep.period_month, keep.period_year = month, year
        keep.meta = meta_val
        keep.doc_number = doc_number_new
        db.query(DocumentItem).filter(DocumentItem.document_id == keep.id).delete(synchronize_session=False)
        db.flush()
        doc = keep
    else:
        doc = Document(
            doc_type_id=dt.id,
            doc_number=doc_number_new,
            well_id=None,
            period_start=p_start, period_end=p_end,
            period_month=month, period_year=year,
            status="draft",
            created_by_name=created_by_name,
            meta=meta_val,
        )
        db.add(doc)
        db.flush()

    for i, r in enumerate(rows, start=1):
        db.add(DocumentItem(
            document_id=doc.id, line_number=i,
            work_type=r["work_type"], work_group=r["work_group"],
            well_number=r["well_number"], period_label=r["period_label"],
            unit=r["unit"], quantity=r["quantity"],
            price_per_unit=r["price_per_unit"], amount=r["amount"],
            vat_amount=r["vat_amount"], amount_with_vat=r["amount_with_vat"],
        ))
    db.flush()
    return doc
