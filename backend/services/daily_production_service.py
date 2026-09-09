"""Дополнительная добыча газа — материализованный суточный расчёт.

Заменяет прежний вариант (`extra_production_service.py`, УДАЛЁН), который на
каждую пару «скважина × месяц» гонял полный пайплайн давления/дебита
(`compute_general_analysis`) прямо при открытии страницы — минуты ожидания.

Архитектура:
  - `rebuild_daily_production()` — тяжёлый пересчёт, запускается ЯВНО
    (кнопка «Пересчитать» на странице / скрипт), пишет по одной строке на
    сутки в таблицу `daily_production` (UPSERT по (well_id, prod_date)).
  - `get_daily_production_view()` — лёгкое чтение из `daily_production` для
    страницы `/extra-production` — открывается за доли секунды.

Источник фактической суточной добычи — `compute_full_flow()` (тот же пайплайн,
что считает отчёты заказчику и страницу скважины). Его собственный интеграл
`cumulative_flow` (метод трапеций по реальным интервалам замеров,
`flow_rate/calculator.calculate_cumulative`) раскладывается по календарным
суткам Кунграда: добыча за сутки = прирост `cumulative_flow` за эти сутки.

Почему НЕ `_get_daily_avg_flow()` из `daily_report_service.py` (так было
раньше): она усредняет дебит ТОЛЬКО по рабочим часам — час с ΔP ≤ 0.1
не обнуляется, а выбрасывается из выборки (`continue`, daily_report_service.py),
и среднее делится не на сутки, а на число рабочих часов. Получается ставка
«пока скважина давала поток», а не добыча за сутки. При простоях это завышало
добычу пропорционально 1/КИВ: скв 80 за 12–22.10.2025 давала 74.6 тыс.м³
против 30.3 в утверждённом отчёте (КИВ 38%). Проверено на 115 периодах,
по которым есть снапшоты отчётов: расхождение совпадало с долей простоя.
`compute_full_flow` простои не выбрасывает, а обнуляет (`flow_rate = 0`
в периодах простоя/продувки) — они честно входят в интеграл нулями.

Почему не `pressure_hourly` напрямую: эта таблица — L1 (очищено, БЕЗ масок),
маски применяются только в момент чтения `pressure_raw`. Использовать её
напрямую значило бы отдавать L1 там, где инвариант проекта требует L2
(CODEMAP §0a) — пришлось бы писать масочный пересчёт заново, то есть
дублировать пайплайн, что запрещено.

Маски: `compute_full_flow` берёт ВСЕ активные маски (`verified_only=False`,
CODEMAP §0a п.1) — как страница скважины и отчёты.

Вызов ОДИН на скважину за ВЕСЬ диапазон (не помесячно).

Базовый дебит: `customer_baseline.q_total_avg`, закреплённый (`is_pinned`),
иначе последний `source='observation'` ДО начала работ (та же логика, что
была в прежнем помесячном сервисе).

Единицы: `q_fact` — добыча за сутки, тыс.м³ (численно совпадает со
среднесуточным дебитом в тыс.м³/сут); `q_base` — базовый дебит наблюдения,
тыс.м³/сут; `extra` — тыс.м³.
"""
from __future__ import annotations

import re
import time as _time
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from backend.documents.services.financial_act import _clip, _load_transition_starts
from backend.models.customer_baseline import CustomerBaseline
from backend.models.daily_production import DailyProduction
from backend.models.well_status import WellStatus
from backend.models.wells import Well

SERVICE_STATUSES = ("Адаптация", "Оптимизация")

KUNGRAD_OFFSET = timedelta(hours=5)

BASELINE_STATUS_RU = {
    "pinned": "закреплённый",
    "observation_before_start": "наблюдение до начала работ",
    "missing": "нет базового дебита",
}


def _choke_segments(db: Session, well_id: int, d1: date, d2: date) -> list[tuple[date, date]]:
    """Разбить диапазон на отрезки, внутри которых штуцер не менялся.

    `compute_full_flow` берёт штуцер ОДИН раз, на конец переданного периода
    (`get_choke_mm(at=dt_end)`, full_pipeline.py). Если звать его на весь
    диапазон скважины, к старым суткам применится сегодняшний штуцер:
    скв 61 (12 мм до 19.02.2026, потом 8 мм) считалась на 8 мм за всю
    историю и занижала добычу в (8/12)² = 0.44 раза.

    Граница отрезка — `well_construction.data_as_of`: запись действует
    С этой даты (там же, `data_as_of <= at`, побеждает поздняя).
    """
    rows = db.execute(text("""
        SELECT DISTINCT wc.data_as_of
        FROM well_construction wc
        JOIN wells w ON TRIM(wc.well_no) = TRIM(w.number::text)
        WHERE w.id = :wid
          AND wc.choke_diam_mm IS NOT NULL AND wc.choke_diam_mm > 0
          AND wc.data_as_of > :d1 AND wc.data_as_of <= :d2
        ORDER BY wc.data_as_of
    """), {"wid": well_id, "d1": d1, "d2": d2}).fetchall()

    bounds = [r[0] for r in rows if r[0] is not None]
    if not bounds:
        return [(d1, d2)]

    segments = []
    start = d1
    for b in bounds:
        segments.append((start, b - timedelta(days=1)))
        start = b
    segments.append((start, d2))
    return [(s, e) for s, e in segments if s <= e]


# Пик памяти пайплайна ~6× объёма данных: вся история одной скважины
# (599 тыс. точек) давала 511 МБ RSS и роняла инстанс по памяти. Режем на
# квартальные чанки с паддингом на стыках.
#
# Размер чанка и паддинг подобраны сверкой с расчётом за весь отрезок
# (скв. 14/33/46/7, вся история, дата заморожена): 3 мес ±14 сут дают полное
# совпадение на трёх скважинах из четырёх и 0.01 тыс.м³ на одних сутках
# скв. 7. Меньше чанк — больше расхождение (1 мес ±7 сут: −0.20% на скв. 7),
# потому что маски-реконструкции (seasonal/spectral) считаются по всему окну
# и зависят от его длины; паддинг это не лечит, помогает только длина чанка.
_CHUNK_PAD_DAYS = 14
_CHUNK_MONTHS = 3


def _month_chunks(d1: date, d2: date):
    """Разбить [d1, d2] на чанки по `_CHUNK_MONTHS` (границы включительно)."""
    cur = d1
    while cur <= d2:
        y, m = cur.year, cur.month + _CHUNK_MONTHS
        y += (m - 1) // 12
        m = (m - 1) % 12 + 1
        end = min(date(y, m, 1) - timedelta(days=1), d2)
        yield cur, end
        cur = end + timedelta(days=1)


def _daily_volumes(db: Session, well_id: int, d1: date, d2: date,
                   apply_masks: bool = True) -> list[tuple[date, float]]:
    """Фактическая добыча за каждые сутки диапазона, тыс.м³.

    Считает ТОТ ЖЕ пайплайн, что и отчёты заказчику (`compute_full_flow`),
    и раскладывает его интеграл `cumulative_flow` по календарным суткам
    Кунграда: добыча за сутки = прирост накопленного за эти сутки. Простои
    и продувки входят нулями (пайплайн обнуляет в них `flow_rate`), поэтому
    сутки с простоем дают меньше — как в отчёте.

    Сутки без данных в результат не попадают (`q_fact = None` в таблице).

    `apply_masks=False` — считать по сырым показаниям датчика, без ручных
    масок оператора (L1 вместо L2). Дефолт True — L2 источник истины
    (CODEMAP §0a), режим без масок нужен только для сверки.

    Расчёт идёт чанками по `_CHUNK_MONTHS` месяцев — ради памяти; на суточные
    объёмы это практически не влияет, см. комментарий у `_month_chunks`.
    """
    from backend.services.flow_rate.full_pipeline import compute_full_flow
    from backend.services.flow_rate.scenario_service import aggregate_to_daily

    out: list[tuple[date, float]] = []
    for seg_from, seg_to in _choke_segments(db, well_id, d1, d2):
        for ch_from, ch_to in _month_chunks(seg_from, seg_to):
            # Паддинг не выходит за отрезок штуцера: compute_full_flow берёт
            # штуцер на конец периода, выход за границу дал бы чужой диаметр.
            calc_from = max(seg_from, ch_from - timedelta(days=_CHUNK_PAD_DAYS))
            calc_to = min(seg_to, ch_to + timedelta(days=_CHUNK_PAD_DAYS))
            utc_start = datetime.combine(calc_from, datetime.min.time()) - KUNGRAD_OFFSET
            utc_end = (datetime.combine(calc_to, datetime.min.time())
                       + timedelta(days=1) - KUNGRAD_OFFSET)
            try:
                full = compute_full_flow(
                    well_id=well_id,
                    dt_start=utc_start.isoformat(),
                    dt_end=utc_end.isoformat(),
                    apply_masks=apply_masks,
                )
            except ValueError:
                continue  # нет данных давления на отрезке — суток просто не будет
            df = full.get("df")
            if df is None or df.empty:
                continue
            # Индекс df — уже Кунградское время (compute_full_flow, docstring).
            # Сутки паддинга отбрасываем — они посчитаны только ради краёв.
            out.extend(
                (row["result_date"], round(float(row["cumulative_flow"]), 2))
                for row in aggregate_to_daily(df)
                if row.get("cumulative_flow") is not None
                and ch_from <= row["result_date"] <= ch_to
            )
    return out


def _well_sort_key(well_number: str) -> tuple[int, str]:
    m = re.match(r"(\d+)", well_number or "")
    return (int(m.group(1)) if m else 0, well_number or "")


def _resolve_baseline(
    db: Session, well_id: int, first_start: date | None,
) -> tuple[CustomerBaseline | None, str]:
    """Закреплённый (`is_pinned`) baseline скважины, иначе последний
    `source='observation'` ДО начала работ. Возвращает (baseline, статус),
    статус: 'pinned' | 'observation_before_start' | 'missing'."""
    pinned = (
        db.query(CustomerBaseline)
        .filter(CustomerBaseline.well_id == well_id, CustomerBaseline.is_pinned.is_(True))
        .order_by(CustomerBaseline.created_at.desc())
        .first()
    )
    if pinned:
        return pinned, "pinned"
    if first_start is not None:
        cand = (
            db.query(CustomerBaseline)
            .filter(
                CustomerBaseline.well_id == well_id,
                CustomerBaseline.source == "observation",
                CustomerBaseline.period_to <= first_start,
            )
            .order_by(CustomerBaseline.period_to.desc())
            .first()
        )
        if cand:
            return cand, "observation_before_start"
    return None, "missing"


# ═══════════════════════════════════════════════════════════════════
# Пересчёт (тяжёлый, запускается явно)
# ═══════════════════════════════════════════════════════════════════

def rebuild_daily_production(
    db: Session,
    well_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    apply_masks: bool = True,
) -> dict[str, Any]:
    """Пересчитать `daily_production` (UPSERT по (well_id, prod_date)).

    Один вызов `_daily_volumes` на скважину за ВЕСЬ нужный диапазон
    (не помесячно). Запускать явно — кнопка «Пересчитать» / скрипт.
    """
    t0 = _time.monotonic()
    window_end = date_to or date.today()

    transition_starts = _load_transition_starts(
        db, datetime(2000, 1, 1), datetime.combine(window_end, datetime.max.time()),
    )

    wells_q = db.query(Well)
    if well_id is not None:
        wells_q = wells_q.filter(Well.id == well_id)
    wells = wells_q.all()

    status_q = db.query(WellStatus).filter(WellStatus.status.in_(SERVICE_STATUSES))
    if well_id is not None:
        status_q = status_q.filter(WellStatus.well_id == well_id)
    status_rows = status_q.order_by(WellStatus.well_id, WellStatus.dt_start).all()

    status_by_well: dict[int, list[WellStatus]] = {}
    for st in status_rows:
        status_by_well.setdefault(st.well_id, []).append(st)

    wells_processed = 0
    days_upserted = 0
    errors: list[dict] = []

    upsert_sql = text("""
        INSERT INTO daily_production (well_id, prod_date, stage, q_fact, q_base, extra, computed_at)
        VALUES (:well_id, :prod_date, :stage, :q_fact, :q_base, :extra, NOW())
        ON CONFLICT (well_id, prod_date) DO UPDATE SET
            stage = EXCLUDED.stage,
            q_fact = EXCLUDED.q_fact,
            q_base = EXCLUDED.q_base,
            extra = EXCLUDED.extra,
            computed_at = EXCLUDED.computed_at
    """)

    for well in wells:
        st_list = status_by_well.get(well.id)
        if not st_list:
            continue

        # Сутки → этап (день из окна фильтра/дня-перехода, см. _clip).
        day_stage: dict[date, str] = {}
        for st in st_list:
            p_start = date_from or st.dt_start.date()
            clipped = _clip(st, p_start, window_end, transition_starts)
            if clipped is None:
                continue
            s, e = clipped
            d = s
            while d <= e:
                day_stage[d] = st.status
                d += timedelta(days=1)

        if not day_stage:
            continue

        range_start = min(day_stage)
        range_end = max(day_stage)

        try:
            q_daily = _daily_volumes(db, well.id, range_start, range_end,
                                     apply_masks=apply_masks)
        except Exception as exc:  # pragma: no cover - защита от падения всего пересчёта
            errors.append({"well_id": well.id, "well_number": well.number, "error": str(exc)})
            continue

        q_map = {d: q for d, q in q_daily}

        first_start = min(st.dt_start.date() for st in st_list)
        baseline, _status = _resolve_baseline(db, well.id, first_start)
        q_base = baseline.q_total_avg if baseline else None

        rows_payload = []
        for d in sorted(day_stage):
            q_fact = q_map.get(d)
            extra = None
            if q_fact is not None and q_base is not None:
                extra = max(0.0, q_fact - q_base)
            rows_payload.append({
                "well_id": well.id, "prod_date": d, "stage": day_stage[d],
                "q_fact": q_fact, "q_base": q_base, "extra": extra,
            })

        if rows_payload:
            db.execute(upsert_sql, rows_payload)
            db.commit()
            days_upserted += len(rows_payload)
        wells_processed += 1

    duration = _time.monotonic() - t0
    return {
        "wells_processed": wells_processed,
        "days_upserted": days_upserted,
        "duration_sec": round(duration, 1),
        "errors": errors,
    }


# ═══════════════════════════════════════════════════════════════════
# Чтение (лёгкое, для страницы)
# ═══════════════════════════════════════════════════════════════════

def get_daily_production_view(
    db: Session, date_from: date | None = None, date_to: date | None = None,
) -> dict[str, Any]:
    """Данные для страницы `/extra-production` — только SELECT из
    `daily_production`, без пересчёта. Деньги НЕ считаются здесь (цену
    газа оператор вводит на странице) — фронт умножает `extra_day`/
    `extra_cum` на цену."""
    q = (
        db.query(DailyProduction, Well.number)
        .join(Well, Well.id == DailyProduction.well_id)
    )
    if date_from:
        q = q.filter(DailyProduction.prod_date >= date_from)
    if date_to:
        q = q.filter(DailyProduction.prod_date <= date_to)
    rows = q.order_by(DailyProduction.prod_date.asc()).all()

    last_computed_at = db.query(func.max(DailyProduction.computed_at)).scalar()

    first_start_rows = (
        db.query(WellStatus.well_id, func.min(WellStatus.dt_start))
        .filter(WellStatus.status.in_(SERVICE_STATUSES))
        .group_by(WellStatus.well_id)
        .all()
    )
    first_start_by_well = {wid: dt.date() for wid, dt in first_start_rows}

    by_well: dict[int, dict] = {}
    for dp, well_no in rows:
        w = by_well.setdefault(dp.well_id, {"well_number": str(well_no), "rows": []})
        w["rows"].append(dp)

    day_totals: dict[date, float] = {}

    wells_out = []
    grand_extra = 0.0
    grand_days = 0

    for well_id, w in sorted(by_well.items(), key=lambda kv: _well_sort_key(kv[1]["well_number"])):
        baseline, baseline_status = _resolve_baseline(db, well_id, first_start_by_well.get(well_id))

        cum_extra = 0.0
        days_out = []
        for dp in w["rows"]:
            extra_day = dp.extra
            if extra_day is not None:
                cum_extra += extra_day
                day_totals[dp.prod_date] = day_totals.get(dp.prod_date, 0.0) + extra_day
            delta_q = None
            if dp.q_fact is not None and dp.q_base is not None:
                delta_q = dp.q_fact - dp.q_base
            days_out.append({
                "prod_date": dp.prod_date.isoformat(),
                "stage": dp.stage,
                "q_base": dp.q_base,
                "q_fact": dp.q_fact,
                "delta_q": delta_q,
                "extra_day": extra_day,
                "extra_cum": round(cum_extra, 3),
            })

        well_total_days = len(days_out)
        well_total_extra = cum_extra
        wells_out.append({
            "well_id": well_id,
            "well_number": w["well_number"],
            "baseline_status": baseline_status,
            "baseline_status_label": BASELINE_STATUS_RU.get(baseline_status, baseline_status),
            "baseline_q_avg": baseline.q_total_avg if baseline else None,
            "days": days_out,
            "well_total_days": well_total_days,
            "well_total_extra": well_total_extra,
        })
        grand_extra += well_total_extra
        grand_days += well_total_days

    chart_dates = sorted(day_totals)
    chart_labels: list[str] = []
    chart_cum: list[float] = []
    running = 0.0
    for d in chart_dates:
        running += day_totals[d]
        chart_labels.append(d.isoformat())
        chart_cum.append(round(running, 3))

    return {
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "wells": wells_out,
        "grand_total_extra": grand_extra,
        "grand_total_days": grand_days,
        "last_computed_at": last_computed_at.isoformat() if last_computed_at else None,
        "chart": {"labels": chart_labels, "cumulative_extra": chart_cum},
    }


# ═══════════════════════════════════════════════════════════════════
# Отчёт для страницы: деньги, помесячно, метрики, рентабельность
# ═══════════════════════════════════════════════════════════════════

GAS_PRICE_WORK_TYPE = "gas_price_usd"   # USD за 1 тыс.м³
USD_RATE_WORK_TYPE = "usd_rate"         # сум за 1 USD


def get_price_history(db: Session, work_type: str) -> list[dict[str, Any]]:
    """История значения (цена газа / курс) по возрастанию даты."""
    rows = db.execute(text("""
        SELECT id, price_per_unit, effective_from, contract_ref
        FROM contract_price
        WHERE work_type = :wt AND well_id IS NULL
        ORDER BY effective_from
    """), {"wt": work_type}).fetchall()
    return [
        {"id": r[0], "value": float(r[1]), "effective_from": r[2].isoformat(),
         "note": r[3]}
        for r in rows
    ]


def get_effective_price(db: Session, work_type: str, at: date) -> float | None:
    """Значение, действующее НА указанную дату (последнее с
    `effective_from <= at`). Если истории до этой даты нет — самое раннее
    известное (то же правило, что у штуцера: раньше было так же)."""
    row = db.execute(text("""
        SELECT price_per_unit FROM contract_price
        WHERE work_type = :wt AND well_id IS NULL AND effective_from <= :at
        ORDER BY effective_from DESC LIMIT 1
    """), {"wt": work_type, "at": at}).fetchone()
    if row is None:
        row = db.execute(text("""
            SELECT price_per_unit FROM contract_price
            WHERE work_type = :wt AND well_id IS NULL
            ORDER BY effective_from ASC LIMIT 1
        """), {"wt": work_type}).fetchone()
    return float(row[0]) if row else None


def _reagent_events(
    db: Session, date_from: date | None, date_to: date | None,
) -> dict[int, list[tuple[datetime, float]]]:
    """Вбросы реагента по скважинам: {well_id: [(время, шашек), ...]}.

    `events.well` — НОМЕР скважины текстом, поэтому джойн по номеру.
    `qty` — количество шашек за вброс (обычно 1, бывает 2 и больше).
    """
    sql = """
        SELECT w.id, e.event_time, COALESCE(e.qty, 0)
        FROM events e
        JOIN wells w ON TRIM(e.well) = TRIM(w.number::text)
        WHERE e.event_type = 'reagent'
    """
    params: dict[str, Any] = {}
    if date_from:
        sql += " AND e.event_time >= :d1"
        params["d1"] = datetime.combine(date_from, datetime.min.time())
    if date_to:
        sql += " AND e.event_time < :d2"
        params["d2"] = datetime.combine(date_to, datetime.min.time()) + timedelta(days=1)
    sql += " ORDER BY w.id, e.event_time"

    out: dict[int, list[tuple[datetime, float]]] = {}
    for well_id, ts, qty in db.execute(text(sql), params).fetchall():
        if ts is None:
            continue
        out.setdefault(well_id, []).append((ts, float(qty or 0)))
    return out


def _work_segments(days: list[dict[str, Any]]) -> list[tuple[date, date]]:
    """Непрерывные отрезки работ: сутки подряд, разрыв больше суток — новый.

    Между этапами бывают перерывы в несколько месяцев (скв 85 — 184 дня,
    два расчётных отрезка). Средний интервал между вбросами считается ВНУТРИ
    отрезка: пауза, когда по скважине не работали, интервалом не является.
    """
    segments: list[tuple[date, date]] = []
    seg_start = seg_prev = None
    for d in days:
        cur = date.fromisoformat(d["prod_date"])
        if seg_start is None:
            seg_start = seg_prev = cur
            continue
        if (cur - seg_prev).days > 1:
            segments.append((seg_start, seg_prev))
            seg_start = cur
        seg_prev = cur
    if seg_start is not None:
        segments.append((seg_start, seg_prev))
    return segments


def _injection_stats(
    events: list[tuple[datetime, float]], segments: list[tuple[date, date]],
) -> dict[str, Any]:
    """Вбросы, шашки и средний интервал между вбросами в рамках отрезков работ."""
    intervals_h: list[float] = []
    count = 0
    sticks = 0.0
    for seg_from, seg_to in segments:
        in_seg = [(ts, q) for ts, q in events if seg_from <= ts.date() <= seg_to]
        count += len(in_seg)
        sticks += sum(q for _, q in in_seg)
        for prev, cur in zip(in_seg, in_seg[1:]):
            intervals_h.append((cur[0] - prev[0]).total_seconds() / 3600.0)
    return {
        "injections": count,
        "sticks": round(sticks, 1),
        "avg_interval_h": round(sum(intervals_h) / len(intervals_h), 1) if intervals_h else None,
        "work_segments": len(segments),
    }


# Группы работ финансового акта → колонки затрат.
# Дозирование пенных и ингибирующих реагентов заказчик смотрит одной строкой.
COST_GROUPS = {
    "adaptation": "adaptation",
    "optimization": "optimization",
    "foam_dosing": "dosing",
    "inhibitor_dosing": "dosing",
}


def _act_costs_monthly(
    db: Session, date_from: date | None, date_to: date | None, signed_only: bool,
) -> dict[int, dict[str, dict[str, float]]]:
    """Затраты по финансовым актам, сум: {well_id: {'YYYY-MM': {группа: сумма}}}.

    Акт выписывается на МЕСЯЦ целиком (`documents.well_id` пуст, месяц —
    `period_year`/`period_month`), разбивка по скважинам и видам работ лежит
    в позициях: `document_items.well_number` + `work_group`.

    `signed_only=True` — только подписанные акты, иначе все неудалённые.
    """
    sql = """
        SELECT w.id,
               to_char(make_date(d.period_year, d.period_month, 1), 'YYYY-MM') AS ym,
               di.work_group,
               COALESCE(SUM(di.amount), 0)
        FROM documents d
        JOIN document_types dt ON dt.id = d.doc_type_id
        JOIN document_items di ON di.document_id = d.id
        JOIN wells w ON TRIM(di.well_number) = TRIM(w.number::text)
        WHERE dt.code = 'financial_act'
          AND d.deleted_at IS NULL
          AND d.period_year IS NOT NULL AND d.period_month IS NOT NULL
    """
    params: dict[str, Any] = {}
    if signed_only:
        sql += " AND d.status = 'signed'"
    if date_from:
        sql += " AND (d.period_end IS NULL OR d.period_end >= :d1)"
        params["d1"] = date_from
    if date_to:
        sql += " AND (d.period_start IS NULL OR d.period_start <= :d2)"
        params["d2"] = date_to
    sql += " GROUP BY 1, 2, 3"

    out: dict[int, dict[str, dict[str, float]]] = {}
    for well_id, ym, group, amount in db.execute(text(sql), params).fetchall():
        key = COST_GROUPS.get(group, "other")
        month = out.setdefault(well_id, {}).setdefault(
            ym, {"adaptation": 0.0, "optimization": 0.0, "dosing": 0.0, "other": 0.0, "total": 0.0})
        month[key] += float(amount)
        month["total"] += float(amount)
    return out


def get_extra_production_report(
    db: Session,
    date_from: date | None = None,
    date_to: date | None = None,
    rate_date: date | None = None,
    signed_only: bool = False,
) -> dict[str, Any]:
    """Полный отчёт страницы `/extra-production`.

    Надстройка над `get_daily_production_view` (суточные строки) — добавляет
    деньги в USD и сумах, помесячную разбивку по каждой скважине, метрики и
    сопоставление с затратами по финансовым актам.

    Цена газа и курс берутся НА ВЫБРАННУЮ ДАТУ (`rate_date`), обе величины
    ведутся с историей в `contract_price` (`gas_price_usd`, `usd_rate`).
    """
    base = get_daily_production_view(db, date_from=date_from, date_to=date_to)

    price_at = rate_date or date_to or date.today()
    gas_usd = get_effective_price(db, GAS_PRICE_WORK_TYPE, price_at) or 0.0
    usd_rate = get_effective_price(db, USD_RATE_WORK_TYPE, price_at) or 0.0

    reagent_events = _reagent_events(db, date_from, date_to)
    costs_monthly = _act_costs_monthly(db, date_from, date_to, signed_only)

    grand_extra = base["grand_total_extra"] or 0.0

    for w in base["wells"]:
        days = w["days"]
        extra = w["well_total_extra"] or 0.0

        # ── помесячно ──
        months: dict[str, dict[str, Any]] = {}
        eff_days = ineff_days = 0
        q_fact_vals: list[float] = []
        for d in days:
            ym = d["prod_date"][:7]
            m = months.setdefault(ym, {"month": ym, "days": 0, "extra": 0.0})
            m["days"] += 1
            if d["extra_day"]:
                m["extra"] += d["extra_day"]
            if (d["delta_q"] or 0) > 0:
                eff_days += 1
            else:
                ineff_days += 1
            if d["q_fact"] is not None:
                q_fact_vals.append(d["q_fact"])
        # Затраты по актам могут стоять на месяц, где добычи в таблице нет
        # (акт есть, суток обслуживания нет) — такой месяц всё равно показываем,
        # иначе сумма колонки не сойдётся с итогом по скважине.
        well_costs = costs_monthly.get(w["well_id"], {})
        for ym in well_costs:
            months.setdefault(ym, {"month": ym, "days": 0, "extra": 0.0})

        for ym, m in months.items():
            c = well_costs.get(ym, {})
            m["extra"] = round(m["extra"], 2)
            m["revenue_usd"] = round(m["extra"] * gas_usd, 2)
            m["revenue_uzs"] = round(m["revenue_usd"] * usd_rate, 0)
            m["cost_adaptation"] = round(c.get("adaptation", 0.0), 0)
            m["cost_optimization"] = round(c.get("optimization", 0.0), 0)
            m["cost_dosing"] = round(c.get("dosing", 0.0) + c.get("other", 0.0), 0)
            m["cost_uzs"] = round(c.get("total", 0.0), 0)
            m["profit_uzs"] = round(m["revenue_uzs"] - m["cost_uzs"], 0)
            # Акты выписаны в сумах — переводим в доллары ТЕМ ЖЕ курсом на
            # выбранную дату, которым считалась выручка, иначе в одной строке
            # смешаются два курса и прибыль перестанет сходиться.
            m["cost_usd"] = round(m["cost_uzs"] / usd_rate, 2) if usd_rate else None
            m["profit_usd"] = (round(m["revenue_usd"] - m["cost_usd"], 2)
                               if m["cost_usd"] is not None else None)
        w["months"] = [months[k] for k in sorted(months)]

        # ── сутки: календарные (весь охват) и обслуживания (со статусом) ──
        service_days = len(days)
        if days:
            d1 = date.fromisoformat(days[0]["prod_date"])
            d2 = date.fromisoformat(days[-1]["prod_date"])
            calendar_days = (d2 - d1).days + 1
        else:
            calendar_days = 0

        segments = _work_segments(days)
        inj_stats = _injection_stats(reagent_events.get(w["well_id"], []), segments)
        inj = inj_stats["injections"]
        cost_uzs = sum(c["total"] for c in well_costs.values())
        revenue_usd = extra * gas_usd
        revenue_uzs = revenue_usd * usd_rate

        q_fact_avg = (sum(q_fact_vals) / len(q_fact_vals)) if q_fact_vals else None
        q_base = w["baseline_q_avg"]
        gain_abs = (q_fact_avg - q_base) if (q_fact_avg is not None and q_base) else None
        gain_pct = (gain_abs / q_base * 100.0) if (gain_abs is not None and q_base) else None

        w.update({
            "well_total_extra": round(extra, 2),
            "revenue_usd": round(revenue_usd, 2),
            "revenue_uzs": round(revenue_uzs, 0),
            "cost_uzs": round(cost_uzs, 0),
            "cost_adaptation": round(sum(c["adaptation"] for c in well_costs.values()), 0),
            "cost_optimization": round(sum(c["optimization"] for c in well_costs.values()), 0),
            "cost_dosing": round(sum(c["dosing"] + c["other"] for c in well_costs.values()), 0),
            "profit_uzs": round(revenue_uzs - cost_uzs, 0),
            "cost_usd": round(cost_uzs / usd_rate, 2) if usd_rate else None,
            "profit_usd": round(revenue_usd - cost_uzs / usd_rate, 2) if usd_rate else None,
            "service_days": service_days,
            "calendar_days": calendar_days,
            "injections": inj,
            "sticks": inj_stats["sticks"],
            "avg_interval_h": inj_stats["avg_interval_h"],
            "work_segments": inj_stats["work_segments"],
            "effective_days": eff_days,
            "ineffective_days": ineff_days,
            "q_fact_avg": round(q_fact_avg, 2) if q_fact_avg is not None else None,
            "gain_abs": round(gain_abs, 2) if gain_abs is not None else None,
            "gain_pct": round(gain_pct, 1) if gain_pct is not None else None,
            "share_pct": round(extra / grand_extra * 100.0, 1) if grand_extra else None,
            "metrics": {
                # 1) общее суточное увеличение — на календарные сутки охвата
                "per_calendar_day": round(extra / calendar_days, 2) if calendar_days else None,
                # 2) на один вброс реагента и на одну шашку
                "per_injection": round(extra / inj, 2) if inj else None,
                "per_stick": round(extra / inj_stats["sticks"], 2) if inj_stats["sticks"] else None,
                # 3) за сутки обслуживания (Адаптация + Оптимизация)
                "per_service_day": round(extra / service_days, 2) if service_days else None,
                # 4) относительно затрат: выручка / затраты по финактам
                "roi": round(revenue_uzs / cost_uzs, 2) if cost_uzs else None,
            },
            # сколько скважина приносит ежесуточно
            "daily_usd": round(extra / service_days * gas_usd, 2) if service_days else None,
            "daily_uzs": round(extra / service_days * gas_usd * usd_rate, 0) if service_days else None,
        })

    total_cost = sum(w["cost_uzs"] for w in base["wells"])
    total_revenue_usd = grand_extra * gas_usd
    total_revenue_uzs = total_revenue_usd * usd_rate
    total_service_days = sum(w["service_days"] for w in base["wells"])
    total_injections = sum(w["injections"] for w in base["wells"])
    total_sticks = sum(w["sticks"] for w in base["wells"])

    base.update({
        "price_date": price_at.isoformat(),
        "gas_price_usd": gas_usd,
        "usd_rate": usd_rate,
        "signed_only": signed_only,
        "gas_price_history": get_price_history(db, GAS_PRICE_WORK_TYPE),
        "usd_rate_history": get_price_history(db, USD_RATE_WORK_TYPE),
        "totals": {
            "extra": round(grand_extra, 2),
            "revenue_usd": round(total_revenue_usd, 2),
            "revenue_uzs": round(total_revenue_uzs, 0),
            "cost_uzs": round(total_cost, 0),
            "cost_adaptation": round(sum(w["cost_adaptation"] for w in base["wells"]), 0),
            "cost_optimization": round(sum(w["cost_optimization"] for w in base["wells"]), 0),
            "cost_dosing": round(sum(w["cost_dosing"] for w in base["wells"]), 0),
            "profit_uzs": round(total_revenue_uzs - total_cost, 0),
            "cost_usd": round(total_cost / usd_rate, 2) if usd_rate else None,
            "profit_usd": round(total_revenue_usd - total_cost / usd_rate, 2) if usd_rate else None,
            "roi": round(total_revenue_uzs / total_cost, 2) if total_cost else None,
            "service_days": total_service_days,
            "injections": total_injections,
            "sticks": round(total_sticks, 1),
            "per_service_day": round(grand_extra / total_service_days, 2) if total_service_days else None,
            "per_injection": round(grand_extra / total_injections, 2) if total_injections else None,
            "per_stick": round(grand_extra / total_sticks, 2) if total_sticks else None,
            "wells": len(base["wells"]),
        },
    })
    return base


# ═══════════════════════════════════════════════════════════════════
# Excel-выгрузка
# ═══════════════════════════════════════════════════════════════════

def build_daily_production_xlsx(
    data: dict[str, Any], gas_price_usd: float = 0.0, usd_rate: float = 0.0,
):
    """Собрать .xlsx: лист «По суткам» (плоская таблица, деньги — ЖИВЫЕ формулы
    от цены в B1 и курса в B2: подставил свою цену — пересчиталось всё), лист
    «Итоги по скважинам» (SUMIF + деньги-формулы) + общий эффект снизу.
    Деньги в двух валютах: USD и сум. Возвращает openpyxl.Workbook."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_font = Font(bold=True, size=10, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="0F766E")
    price_fill = PatternFill("solid", fgColor="FEF3C7")
    bold = Font(bold=True)
    num_fmt = "#,##0.00"
    money_fmt = "#,##0"

    wb = openpyxl.Workbook()

    # ── Лист «По суткам» ──
    ws = wb.active
    ws.title = "По суткам"
    ws["A1"] = "Цена газа, USD за 1 тыс.м³:"
    ws["A1"].font = bold
    ws["B1"] = gas_price_usd or 0
    ws["B1"].fill = price_fill
    ws["B1"].font = bold
    ws["B1"].number_format = num_fmt
    ws["A2"] = "Курс USD, сум за 1 доллар:"
    ws["A2"].font = bold
    ws["B2"] = usd_rate or 0
    ws["B2"].fill = price_fill
    ws["B2"].font = bold
    ws["B2"].number_format = money_fmt
    price_cell = "$B$1"
    rate_cell = "$B$2"

    header_row = 4
    headers = [
        "Скважина", "Дата", "Этап",
        "Q баз., тыс.м³/сут", "Q факт, тыс.м³/сут", "ΔQ, тыс.м³/сут",
        "Доп. добыча за сутки, тыс.м³", "Накоп. доп. добыча, тыс.м³",
        "Выручка за сутки, USD", "Накоп. выручка, USD",
        "Выручка за сутки, сум", "Накоп. выручка, сум",
    ]
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=header_row, column=i, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", wrap_text=True)

    row = header_row + 1
    first_data_row = row
    for w in data["wells"]:
        for d in w["days"]:
            ws.cell(row=row, column=1, value=w["well_number"])
            ws.cell(row=row, column=2, value=d["prod_date"])
            ws.cell(row=row, column=3, value=d["stage"])
            ws.cell(row=row, column=4, value=d["q_base"])
            ws.cell(row=row, column=5, value=d["q_fact"])
            ws.cell(row=row, column=6, value=d["delta_q"])
            extra_cell = ws.cell(row=row, column=7, value=d["extra_day"])
            cum_col = get_column_letter(8)
            well_col = get_column_letter(1)
            if row == first_data_row:
                cum_formula = f"=G{row}"
            else:
                cum_formula = (
                    f"=IF({well_col}{row}={well_col}{row-1},"
                    f"{cum_col}{row-1}+G{row},G{row})"
                )
            ws.cell(row=row, column=8, value=cum_formula)
            ws.cell(row=row, column=9, value=f"=IF(G{row}=\"\",\"\",G{row}*{price_cell})")
            ws.cell(row=row, column=10, value=f"=IF(H{row}=\"\",\"\",H{row}*{price_cell})")
            ws.cell(row=row, column=11, value=f"=IF(I{row}=\"\",\"\",I{row}*{rate_cell})")
            ws.cell(row=row, column=12, value=f"=IF(J{row}=\"\",\"\",J{row}*{rate_cell})")
            for col in (4, 5, 6, 7, 8, 9, 10):
                ws.cell(row=row, column=col).number_format = num_fmt
            for col in (11, 12):
                ws.cell(row=row, column=col).number_format = money_fmt
            row += 1
    last_data_row = row - 1
    if last_data_row >= first_data_row:
        ws.cell(row=row, column=1, value="ИТОГО").font = bold
        ws.cell(row=row, column=7, value=f"=SUM(G{first_data_row}:G{last_data_row})").font = bold
        ws.cell(row=row, column=9, value=f"=SUM(I{first_data_row}:I{last_data_row})").font = bold
        ws.cell(row=row, column=11, value=f"=SUM(K{first_data_row}:K{last_data_row})").font = bold
        ws.cell(row=row, column=7).number_format = num_fmt
        ws.cell(row=row, column=9).number_format = num_fmt
        ws.cell(row=row, column=11).number_format = money_fmt
        totals_row = row
    else:
        totals_row = header_row

    ws.freeze_panes = f"A{header_row + 1}"
    if last_data_row >= first_data_row:
        ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(headers))}{last_data_row}"
    for i, width in enumerate([10, 12, 12, 14, 14, 12, 16, 16, 16, 16, 18, 18], 1):
        ws.column_dimensions[get_column_letter(i)].width = width

    # ── Лист «Итоги по скважинам» ──
    ws2 = wb.create_sheet("Итоги по скважинам")
    headers2 = [
        "Скважина", "Baseline", "Q баз., тыс.м³/сут", "Дней всего",
        "Доп. добыча итого, тыс.м³", "Выручка итого, USD", "Выручка итого, сум",
    ]
    for i, h in enumerate(headers2, 1):
        c = ws2.cell(row=1, column=i, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", wrap_text=True)

    r = 2
    for w in data["wells"]:
        ws2.cell(row=r, column=1, value=w["well_number"])
        ws2.cell(row=r, column=2, value=w["baseline_status_label"])
        ws2.cell(row=r, column=3, value=w["baseline_q_avg"]).number_format = num_fmt
        ws2.cell(row=r, column=4, value=w["well_total_days"])
        extra_formula = f"=SUMIF('По суткам'!A:A,A{r},'По суткам'!G:G)"
        ws2.cell(row=r, column=5, value=extra_formula).number_format = num_fmt
        ws2.cell(row=r, column=6, value=f"=E{r}*'По суткам'!{price_cell}").number_format = num_fmt
        ws2.cell(row=r, column=7, value=f"=F{r}*'По суткам'!{rate_cell}").number_format = money_fmt
        r += 1
    wells_last_row = r - 1
    if wells_last_row >= 2:
        ws2.cell(row=r, column=1, value="ОБЩИЙ ЭФФЕКТ").font = bold
        for col, fmt in ((5, num_fmt), (6, num_fmt), (7, money_fmt)):
            letter = get_column_letter(col)
            c = ws2.cell(row=r, column=col, value=f"=SUM({letter}2:{letter}{wells_last_row})")
            c.font = bold
            c.number_format = fmt

    ws2.freeze_panes = "A2"
    for i, width in enumerate([10, 26, 16, 12, 20, 18, 20], 1):
        ws2.column_dimensions[get_column_letter(i)].width = width

    return wb
