# Wizard Step 1 — Карта, техданные, порядок шагов (исправления)

**Date:** 2026-07-03
**Status:** COMPLETED
**Bead(s):** none
**Epic:** wizard-navigation-redesign
**Chain:** `standalone-7a8fcb63` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## Related Handoffs

- `HANDOFF_wizard_navigation_2026-07-03.md` — начальная реорганизация навигации (из этой же сессии, но создан до исправлений)
- `HANDOFF_standalone-de8b5890_step7-redesign_2026-07-02.md` — редизайн Шага 7 «Сборка отчёта»

## Reference Documents

- `CLAUDE.md` — project conventions, Router workflow
- `CODEMAP.md` — карта зависимостей и инвариантов

---

## The Goal

Улучшить **Шаг 1 «Скважина»** wizard'а адаптационного отчёта:
1. **Реорганизовать навигацию**: основные шаги (1-6) отдельно от вспомогательных (кросс-валидация, сводное сравнение, стабильность)
2. **Добавить карту** с координатами скважины (OpenStreetMap embed)
3. **Добавить технические данные**: конструкция скважины, интервалы перфорации, установленное оборудование
4. **Исправить HTTP 500** из-за NaN/Infinity значений в базе данных

---

## Where We Are

- ✅ **CSS стили** для разделителя и вспомогательных шагов добавлены
- ✅ **state.steps** расширен полями `group: 'main'|'aux'` и `displayOrder: 1-6`
- ✅ **renderStepper()** переписан: основные шаги с номерами displayOrder → разделитель «Дополнительно» → вспомогательные с точками
- ✅ **renderTiles()** переписан: только main-шаги, сортировка по displayOrder
- ✅ **goToStep()** отслеживает `lastMainStep` для корректной навигации назад из aux-шагов
- ✅ **Карта** добавлена в renderStep1() — iframe OpenStreetMap с маркером, если lat/lon заполнены
- ✅ **lat/lon** добавлены в well-данные: `adaptation_report.py:get_stage_data()`, `adaptation_report_service.py:collect_report_data()`
- ✅ **API endpoint** `/api/wells/{well_id}/technical-data` создан и работает
- ✅ **_safe_float()** helper функция обрабатывает NaN/Infinity → None
- ✅ **Технические данные** отображаются в Step 1: конструкция, перфорация, оборудование
- ✅ **Кэширование** техданных в state.steps[1].data.techData предотвращает повторные запросы

### Новый порядок шагов

| displayOrder | step_id | Название | Группа |
|--------------|---------|----------|--------|
| 1 | 1 | Скважина | main |
| 2 | 2 | Заказчик (B1) | main |
| 3 | 3 | Наблюдение (B2) | main |
| 4 | 5 | Адаптация | main |
| 5 | 8 | Периоды | main |
| 6 | 7 | Сборка отчёта | main |
| — | 4 | Кросс-валидация | aux |
| — | 6 | Сводное сравнение | aux |
| — | 9 | Стабильность работ | aux |

---

## What We Tried (Chronological)

### 1. Начальная реорганизация навигации
**Гипотеза:** добавить `group`/`displayOrder` в state.steps для разделения основных и вспомогательных шагов.
**Результат:** ✅ Успешно — stepper показывает основные шаги с номерами, разделитель, вспомогательные с точками.

### 2. HTTP 500 на technical-data endpoint
**Симптом:** при выборе скважины данные не загружались, в консоли HTTP 500.
**Диагноз (шаг 1):** SQL запрос использовал `e.equipment_model`, но в таблице `equipment` поле называется `name`.
**Исправление:** изменили `e.equipment_model` → `e.name` в SQL.
**Результат:** ✅ Частично решено, но ошибка продолжалась.

### 3. HTTP 500 — NaN в JSON
**Симптом:** "ValueError: Out of range float values are not JSON compliant"
**Диагноз (шаг 2):** в таблице `well_construction` некоторые поля содержат `nan` (например `adapter_depth_m: nan`).
**Решение:** создали `_safe_float(val)`:
```python
def _safe_float(val):
    import math
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (ValueError, TypeError):
        return None
```
**Применение:** обернули все числовые поля в construction и perforation.
**Результат:** ✅ Успешно — данные загружаются корректно.

### 4. Карта не отображалась
**Симптом:** "данные загружаются но отсутствует карта"
**Диагноз:** well-данные не содержали lat/lon координат.
**Решение:** добавили lat/lon в два места:
- `backend/routers/adaptation_report.py:get_stage_data()` → `data["well"]["lat"]`, `data["well"]["lon"]`
- `backend/services/adaptation_report_service.py:collect_report_data()` → well context
**Результат:** ✅ Карта отображается для скважин с координатами.

### 5. Порядок шагов не менялся
**Симптом:** "порядок разделов нарушен" — шаги отображались в старом порядке.
**Диагноз:** `renderTiles()` использовал хардкодированный массив `titles`, не учитывая displayOrder.
**Решение:** переписали renderTiles():
```javascript
const mainSteps = Object.entries(state.steps)
  .filter(([_, s]) => s.group === 'main')
  .sort((a, b) => a[1].displayOrder - b[1].displayOrder);
```
**Результат:** ✅ Тайлы отображают 6 основных шагов в правильном порядке.

---

## Key Decisions

1. **displayOrder vs step_id:** числовые id шагов (1-9) сохранены для обратной совместимости с WZ7_BLOCK_CATALOG.source. Новый порядок отображения через displayOrder.

2. **Точка вместо номера для aux-шагов:** вспомогательные шаги показывают `•` вместо числа — визуально отделяет их от основного workflow.

3. **OpenStreetMap embed:** выбран вместо Google Maps — не требует API ключа, работает без регистрации.

4. **Кэширование техданных:** данные сохраняются в `state.steps[1].data.techData` — повторный вход в Step 1 не вызывает новый fetch.

5. **_safe_float() в API:** NaN/Inf конвертируются в None на backend, а не на frontend — единая точка обработки, клиентский код не усложняется.

---

## Evidence & Data

### API Response Structure (`/api/wells/{well_id}/technical-data`)

```json
{
  "construction": {
    "prod_casing_diam_mm": 168.0,
    "prod_casing_depth_m": 2500.0,
    "current_bottomhole_m": 2480.0,
    "horizon": "J-VII",
    "tubing_diam_mm": 73.0,
    "tubing_shoe_depth_m": 2450.0,
    "packer_depth_m": 2400.0,
    "adapter_depth_m": null,
    "pattern_stuck_depth_m": null,
    "choke_diam_mm": 10.0,
    "data_as_of": "2026-01-15"
  },
  "perforation": [
    {"interval_index": 1, "top_depth_m": 2410.0, "bottom_depth_m": 2420.0}
  ],
  "equipment": [
    {"type": "ПГА", "name": "ПГА-100", "installed_at": "2026-01-10", "document_id": 123}
  ]
}
```

### SQL Queries in technical-data endpoint

| Query | Table | Purpose |
|-------|-------|---------|
| Construction | `well_construction` | Последняя запись по data_as_of DESC |
| Perforation | `well_perforation_interval` | Все интервалы для construction_id |
| Equipment | `equipment_installation` JOIN `equipment` | Установленное оборудование (removed_at IS NULL) |

### CSS Classes Added

| Class | Purpose |
|-------|---------|
| `.wz-step-divider` | Разделитель «Дополнительно» между main и aux |
| `.wz-step-aux` | Стиль для вспомогательных шагов (opacity: 0.9) |
| `.wz-step-aux .num` | Точка вместо номера, серый цвет |

### Files Changed Summary

| File | Lines Changed | Purpose |
|------|---------------|---------|
| `backend/api/wells.py` | +108 | `_safe_float()` + `get_well_technical_data()` endpoint |
| `backend/templates/adaptation_wizard.html` | +200 | CSS, state.steps, renderStepper, renderTiles, map, techdata |
| `backend/routers/adaptation_report.py` | +2 | lat/lon в well data |
| `backend/services/adaptation_report_service.py` | +2 | lat/lon в well context |

---

## Code Analysis

### state.steps structure (adaptation_wizard.html)

```javascript
const state = {
  well: null,
  currentStep: 1,
  lastMainStep: 1,  // для возврата из aux-шагов
  steps: {
    1: { title: 'Скважина', sub: '...',
         include: true, status: 'todo', data: {},
         group: 'main', displayOrder: 1 },
    // ... остальные шаги
    4: { title: 'Кросс-валидация', sub: '...',
         include: false, status: 'todo', data: {},
         group: 'aux' },  // нет displayOrder
  },
};
```

### renderStepper() logic

1. Фильтрует `group === 'main'`, сортирует по displayOrder
2. Рендерит основные шаги с номерами (displayOrder, не step_id)
3. Вставляет `<div class="wz-step-divider">Дополнительно</div>`
4. Фильтрует `group === 'aux'`, рендерит с точками

### goToStep() tracking

```javascript
function goToStep(n) {
  if (state.steps[n]?.group === 'main') {
    state.lastMainStep = n;
  }
  state.currentStep = n;
  // ...
}
```

### navButtons() logic (не изменялся, но важен для понимания)

Для aux-шагов «Назад» возвращает на `lastMainStep` вместо предыдущего step_id.

---

## Files Changed

### Source code
- `backend/api/wells.py` — добавлен `_safe_float()` helper и endpoint `GET /api/wells/{well_id}/technical-data`
- `backend/routers/adaptation_report.py` — добавлены `lat`, `lon` в well data для stage-data endpoint
- `backend/services/adaptation_report_service.py` — добавлены `lat`, `lon` в well context для collect_report_data

### Templates
- `backend/templates/adaptation_wizard.html`:
  - CSS: `.wz-step-divider`, `.wz-step-aux`
  - state.steps: `group`, `displayOrder`, `lastMainStep`
  - renderStepper(): разделение main/aux
  - renderTiles(): только main, сортировка по displayOrder
  - renderStep1(): секция карты (OpenStreetMap iframe), секция техданных с async загрузкой
  - goToStep(): tracking lastMainStep

---

## User Feedback & Preferences

1. **"ошибка"** — пользователь лаконично сообщает об ошибках, ожидает быстрой диагностики
2. **"не загружаются данные по скважине"** — требует конкретики, какой функционал не работает
3. **"данные загружаются но отсутствует карта в разделе скважина порядок разделов нарушен"** — сообщает о нескольких проблемах одним сообщением
4. **"/handoff"** — пользователь знает workflow с handoff'ами, вызывает явно

---

## Where We're Going

1. **Тестирование** — проверить карту для скважин без координат (должно скрываться gracefully)
2. **Техданные в PDF** — если нужно, добавить construction/perforation в LaTeX-шаблон раздела 1
3. **Навигация aux→main** — возможно улучшить UX возврата из вспомогательных шагов
4. **Commit** — закоммитить изменения после подтверждения

---

## Risks & Blockers

1. **Скважины без lat/lon** — карта просто не отображается (ОК)
2. **Скважины без well_construction** — техданные показывают "не заполнены" (ОК)
3. **Большие таблицы перфорации** — если много интервалов, UI может стать громоздким

---

## Open Questions

1. **Нужно ли включать техданные в PDF?** — сейчас только отображаются в wizard, но не попадают в LaTeX
2. **Порядок aux-шагов** — сейчас 4-6-9 (по id), может нужен свой displayOrder?

---

## Quick Start for Next Session

```bash
# Verify current state
curl http://localhost:8000/api/wells/128/technical-data | jq

# Key files to read first
backend/api/wells.py                     # _safe_float, get_well_technical_data
backend/templates/adaptation_wizard.html # renderStepper, renderTiles, renderStep1
backend/routers/adaptation_report.py     # lat/lon in stage-data

# Test in browser
# 1. Open /adaptation-report
# 2. Select a well with coordinates
# 3. Verify: map shows, technical data loads, stepper shows 6+3 steps

# Next action
# Commit the changes if everything works
```
