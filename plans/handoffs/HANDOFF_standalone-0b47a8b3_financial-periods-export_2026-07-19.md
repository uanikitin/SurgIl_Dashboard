# Экспорт периодов скважин и обновления терминологии

**Date:** 2026-07-19
**Status:** COMPLETED
**Bead(s):** none
**Epic:** Financial Acts & Reporting
**Chain:** `standalone-0b47a8b3` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## Reference Documents

- `CLAUDE.md` — project conventions, router system, agents

---

## The Goal

Добавить функционал экспорта периодов скважин (Наблюдение/Адаптация/Оптимизация) в Excel с расчётом стоимости в UZS и USD на страницу Финансовых актов. Также унифицировать терминологию «наши данные» → «данные датчиков LoRa» и добавить настройки блоков сегментного анализа (краткий/полный).

---

## Where We Are

- **Export endpoint добавлен:** `GET /documents/financial-acts/export-periods` — генерирует Excel с 3 листами
- **UI button добавлена:** зелёная кнопка «📊 Выгрузить периоды» в шапке financial_acts.html
- **Pricing logic реализована:**
  - Адаптация: фиксированная сумма 185,000,000 UZS
  - Оптимизация: 45,200,000 / 30 за день
  - Foam dosing: 468,630 UZS за вброс
  - Inhibitor dosing (Super Foam): 507,375 UZS за вброс
  - USD rate: 12,900
- **Adaptation period rule:** шашки в период адаптации НЕ возмещаются (cost = 0, пометка «Адаптация (не возм.)»)
- **Reagent classification:** из таблицы reagent_catalog.act_group (foam/inhibitor)
- **Month grouping исправлен:** показывает ВСЕ скважины активные в месяце (пересечение периодов), не только начавшие
- **Sorting:** сначала Наблюдение, потом Адаптация, потом Оптимизация
- **Terminology updated:** «наши данные» → «данные датчиков LoRa» в adaptation_wizard.html и well.html
- **Segment settings добавлены:** checkboxes «📋 Краткий анализ» и «📊 Полный анализ (график + таблица)» в Step 3 wizard
- **Server running:** localhost:8000, все изменения протестированы

---

## What We Tried (Chronological)

1. **Database exploration (well 43):**
   - Hypothesis: найти исторические данные для скважины 43
   - Tables checked: wells, events, well_status, pressure_raw, equipment_installation
   - Result: events from 2025-10-02, pressure from 2025-10-24, well 43 equipment installed 2025-10-29
   - Errors fixed: table names (well→wells, event→events), column names (event_date→event_time, ts→measured_at)

2. **Initial Excel export by period START date:**
   - Hypothesis: группировать скважины по месяцу начала периода
   - Result: показало только 1 скважину в июне — неверно
   - User corrected: нужны ВСЕ скважины АКТИВНЫЕ в месяце

3. **Fixed month overlap calculation:**
   - Changed logic: `p_start <= month_end AND p_end >= month_start` (period overlaps month)
   - Added effective_start/effective_end calculation for days_in_month
   - Result: корректное отображение всех активных скважин

4. **Currency and pricing:**
   - Initial: рубли
   - User corrected: сум (UZS) + колонка USD
   - Added USD_RATE = 12,900
   - Adaptation: fixed sum, Optimization: per day rate

5. **Reagent cost exclusion during adaptation:**
   - Identified business rule from financial_act.py
   - Added adaptation_periods dict, is_in_adaptation() check
   - Reagent cost = 0 during adaptation, note «Адаптация (не возм.)»

6. **Timezone error:**
   - Error: `TypeError: can't subtract offset-naive and offset-aware datetimes`
   - Fix: `datetime.now(timezone.utc)` instead of `datetime.now()`

7. **NoneType sorting error:**
   - Error: `TypeError: '<' not supported between instances of 'NoneType' and 'str'`
   - Fix: filter out None values before sorting

8. **Terminology update:**
   - Changed in adaptation_wizard.html: Step 3 title, loading messages
   - Changed in well.html: tooltip

9. **Segment analysis settings:**
   - Added checkboxes similar to "Периоды" settings panel
   - IDs: obs-seg-include-brief, obs-seg-include-full

---

## Key Decisions

1. **Three Excel sheets:** Периоды по месяцам, Шашки по месяцам (summary), Шашки по скважинам (detailed)
2. **Pricing from contract_price table:** with fallback defaults if not found
3. **Reagent classification from reagent_catalog.act_group:** foam = foam_dosing price, inhibitor = inhibitor_dosing price
4. **Adaptation rule:** reagent costs not reimbursed (cost=0), marked in Excel
5. **Status ordering:** Наблюдение(1) → Адаптация(2) → Оптимизация(3) within each month
6. **Terminology:** «наши данные» → «данные датчиков LoRa» — унификация терминов

---

## Evidence & Data

### Pricing Constants

| Work Type | Price (UZS) | Notes |
|-----------|-------------|-------|
| adaptation | 185,000,000 | Fixed per period |
| optimization | 45,200,000 | Per month (÷30 = daily) |
| foam_dosing | 468,630 | Per operation |
| inhibitor_dosing | 507,375 | Per operation (Super Foam) |
| USD_RATE | 12,900 | UZS per USD |

### Excel Output Structure

**Sheet 1: Периоды по месяцам**
- Месяц, Скважина, Период, Начало периода, Конец периода, Дней в месяце, Стоимость (сум), Стоимость ($)

**Sheet 2: Шашки по месяцам**
- Месяц, Реагент, Количество, Вбросов, Группа, Цена за вброс, Стоимость (сум), Стоимость ($)

**Sheet 3: Шашки по скважинам**
- Месяц, Скважина, Реагент, Количество, Вбросов, Группа, Стоимость (сум), Стоимость ($), Примечание

### Database Tables Used

| Table | Columns Used |
|-------|--------------|
| well_status | well_id, status, dt_start, dt_end |
| wells | id, name |
| events | event_time, well, event_type, reagent, qty |
| contract_price | work_type, price_per_unit |
| reagent_catalog | name, act_group |

### First Data Dates (from database exploration)

| Source | First Date |
|--------|-----------|
| events table | 2025-10-02 |
| pressure_raw | 2025-10-24 |
| Well 43 equipment | 2025-10-29 |

---

## Code Analysis

### Export endpoint (financial_acts.py:454-676)

```python
@router.get("/documents/financial-acts/export-periods")
def export_periods(request: Request, db: Session = Depends(get_db)):
    # Key logic:
    # 1. Load prices from contract_price table
    # 2. Load adaptation periods for reagent exclusion
    # 3. Calculate month ranges from min/max dates
    # 4. For each month, find overlapping periods
    # 5. Calculate costs: adaptation=fixed, optimization=daily
    # 6. Reagents: check if in adaptation period → cost=0
    # 7. Generate 3-sheet Excel with pandas
```

### Month overlap detection

```python
# Period overlaps month if:
if p_start <= month_end and p_end >= month_start:
    effective_start = max(p_start, month_start)
    effective_end = min(p_end, month_end)
    days_in_month = (effective_end - effective_start).days + 1
```

### Adaptation period check

```python
adaptation_periods = {}  # {well: [(start, end), ...]}
def is_in_adaptation(well, event_time):
    for start, end in adaptation_periods.get(well, []):
        if start <= event_time <= end:
            return True
    return False
```

---

## Files Changed

### Source code

- `backend/routers/financial_acts.py` — added export_periods endpoint (lines 452-676):
  - USD_RATE constant
  - Price loading from contract_price
  - Adaptation period detection
  - Month overlap calculation
  - Three-sheet Excel generation with pandas

### Templates

- `backend/templates/documents/financial_acts.html` — added export button in header:
  ```html
  <a href="/documents/financial-acts/export-periods" style="...">📊 Выгрузить периоды</a>
  ```

- `backend/templates/adaptation_wizard.html` — terminology + segment settings:
  - Line 1374: Step 3 sub: «данные датчиков LoRa до работ»
  - Line 4780: Step title: «данные датчиков LoRa»
  - Lines 5230-5242: Segment analysis checkboxes added:
    ```html
    <input type="checkbox" id="obs-seg-include-brief" checked> 📋 Краткий анализ
    <input type="checkbox" id="obs-seg-include-full" checked> 📊 Полный анализ (график + таблица)
    ```

- `backend/templates/well.html` — tooltip terminology update (data source reference)

---

## User Feedback & Preferences (REQUIRED — never omit)

1. **Currency correction:** «не ркб а сум» — use UZS, not RUB
2. **USD column required:** «сделать колонку с долларом»
3. **Pricing logic specified:**
   - «Адаптация фиксированная сумма»
   - «Оптимизация за сутки»
4. **Reagent classification:** «Шашки стоимость всех шашек как работы по дозирование пенных реагентов Суперфом как дозирование ингибирующих реагентов»
5. **Adaptation rule:** «в период адаптации стоимость шашек не возвращается Этот кейс прописан в Финансовые акты»
6. **Month grouping correction:** «нужно все скважины даже если период не завершён» — user caught error where only 1 well shown in June
7. **Sorting requirement:** «отфильтруй по статусу сначала все скважины Наблюдение потом Адаптация потом Оптимизация в каждом периоде»
8. **Terminology change:** «Заменить везде не наши данные а данные датчики LoRa»
9. **Segment settings request:** «настройку блоков краткий анализ сегментов Полный анализ можно включать отключать» — UI similar to «Периоды»

---

## Where We're Going

1. **Testing:** verify export works correctly with real production data
2. **Segment settings integration:** wire checkboxes to actual block rendering (currently UI only)
3. **Period report integration:** may need similar export for period reports
4. **Commit changes:** 29 files modified, need staging and commit

---

## Risks & Blockers

- **Large uncommitted diff:** 4328 lines added, 609 removed across 29 files — risk of merge conflicts
- **Segment checkboxes UI only:** actual rendering integration pending

---

## Open Questions

1. Should segment analysis settings also apply to PDF export?
2. Need to verify reagent classification covers all reagents in database

---

## Quick Start for Next Session

```bash
# Reference docs
cat CLAUDE.md

# Key files to read first
backend/routers/financial_acts.py          # Export endpoint (lines 452-676)
backend/templates/documents/financial_acts.html  # Export button
backend/templates/adaptation_wizard.html   # Terminology + segment settings

# Verify current state
curl -s http://localhost:8000/documents/financial-acts | grep "Выгрузить периоды"

# Test export
# Open http://localhost:8000/documents/financial-acts → click "📊 Выгрузить периоды"

# Next action
git add -p && git commit -m "feat(financial): export periods to Excel with UZS/USD pricing"
```
