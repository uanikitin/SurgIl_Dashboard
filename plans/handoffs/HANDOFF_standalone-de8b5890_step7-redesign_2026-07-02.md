# Редизайн Шага 7 «Сборка отчёта» — 4 главных блока вместо 37 чекбоксов

**Date:** 2026-07-02
**Status:** COMPLETED
**Bead(s):** none
**Epic:** Adaptation Report Wizard
**Chain:** `standalone-de8b5890` seq `1`
**Parent:** none — first in chain
**Prior chain:** none — first in chain

---

## Reference Documents

- `CLAUDE.md` — project conventions, mandatory workflow
- `plans/handoffs/HANDOFF_adaptation_chapter_2026-06-24_v2.md` — предыдущая работа по главе Адаптация

## The Goal

Упростить Шаг 7 «Сборка отчёта» мастера Adaptation Report: вместо 37 атомарных чекбоксов (WZ7_BLOCK_CATALOG) показать 4 главных карточки-главы:
1. **Заказчик** — блоки source=2
2. **Наблюдение** — блоки source=3
3. **Адаптация** — блоки source=5,6
4. **Периоды** — контейнер с вложенным списком периодов (Январь 2026, Февраль 2026, ...)

Каждая глава включается/выключается одним кликом. Кнопка «Детали» раскрывает атомарные чекбоксы для тонкой настройки.

## Where We Are

- **Коммит:** `5354c90 feat(wizard): редизайн Шага 7 «Сборка отчёта» + fix onWellSelected`
- **Файл изменён:** `backend/templates/adaptation_wizard.html` (+386/-163 строк)
- **Новые CSS-классы:** `.wz7-main-chapters`, `.wz7-chapter-card`, `.wz7-card-main`, `.wz7-card-toggle`, `.wz7-card-details`, `.wz7-period-item`
- **CSS добавлен:** строки 802–909 (после существующих стилей wz7)
- **Новый конфиг WZ7_CHAPTERS:** 3 главы с id, icon, title, sources, color
- **Функция renderStep7():** полностью переписана (строки 11208–11344)
- **Хелперы:** `_wz7RenderBlockList`, `_wz7ToggleChapter`, `_wz7ToggleDetails`, `_wz7ToggleSystem`, `_wz7UpdateCardCounts`, `wz7LoadPeriodsSimple`
- **Баг-фикс:** `onWellSelected()` вынесен в отдельную функцию с try/catch и экспортом в `window.onWellSelected`
- **UI рендерится:** 4 карточки (3 главы + Периоды) + системные блоки внизу
- **Playwright тест:** UI работает при программном вызове `window.onWellSelected('17')`

## What We Tried (Chronological)

1. **Первая попытка CSS + renderStep7()** — добавил стили и новую функцию → UI не отображался из-за `state.well = null`
2. **Диагностика через Playwright** — `page.select_option('#wz-well-select')` не тригерил change event → обнаружил что state.well не инициализируется
3. **Попытка dispatchEvent** — `page.evaluate("document.querySelector('#wz-well-select').dispatchEvent(new Event('change'))")` — тоже не работало, state всё ещё null
4. **Анализ API** — endpoint `/api/adaptation-report/stage-data?well_id=17` работает (200, JSON с данными скважины) → проблема в JS-обработчике
5. **Фикс onWellSelected** — вынес логику из анонимной функции в именованную `onWellSelected(wellId)` с:
   - try/catch для обработки ошибок
   - экспорт в `window.onWellSelected` для программного вызова
   - очистка state при пустом wellId
6. **Финальная верификация** — `page.evaluate("window.onWellSelected('17')")` → state.well заполнен, UI рендерится с 4 карточками

## Key Decisions

- **4 карточки вместо одного списка** — визуально понятнее, какие главы включены
- **Периоды как отдельная карточка** — они загружаются отдельно (wz7LoadPeriodsSimple), логика другая
- **Системные блоки внизу** — source=0, скрыты по умолчанию, редко нужны
- **Цветовое кодирование** — customer=#fef3c7 (жёлтый), observation=#dbeafe (синий), adaptation=#dcfce7 (зелёный)
- **onWellSelected на window** — для тестирования через Playwright и программного вызова

## Evidence & Data

### Коммит

| Hash | Message |
|------|---------|
| `5354c90` | feat(wizard): редизайн Шага 7 «Сборка отчёта» + fix onWellSelected |

### Статистика изменений

```
backend/templates/adaptation_wizard.html | 549 ++++++++++++++++++++++---------
1 file changed, 386 insertions(+), 163 deletions(-)
```

### Новые CSS-классы (строки 802-909)

| Класс | Назначение |
|-------|------------|
| `.wz7-main-chapters` | flex-контейнер для 4 карточек |
| `.wz7-chapter-card` | карточка главы с border и переходами |
| `.wz7-chapter-card.active` | зелёная рамка #10b981 + тень |
| `.wz7-card-main` | основная часть с чекбоксом, иконкой, названием |
| `.wz7-card-toggle` | кнопка «Детали» |
| `.wz7-card-details` | скрытый блок с атомарными чекбоксами |
| `.wz7-period-item` | элемент списка периодов |

### Конфиг WZ7_CHAPTERS

```javascript
const WZ7_CHAPTERS = [
  { id: 'customer',    icon: '📋', title: 'Заказчик',    sources: [2], color: '#fef3c7' },
  { id: 'observation', icon: '👁',  title: 'Наблюдение', sources: [3], color: '#dbeafe' },
  { id: 'adaptation',  icon: '⚙️', title: 'Адаптация',   sources: [5, 6], color: '#dcfce7' },
];
```

### API endpoint проверен

```
GET /api/adaptation-report/stage-data?well_id=17
Status: 200
Response: {"ok":true,"warnings":[...],"well":{...},...}
```

## Code Analysis

- **renderStep7()** — полностью переписана, рендерит 4 карточки + системный блок
- **WZ7_BLOCK_CATALOG** — оставлен без изменений, используется для атомарных чекбоксов внутри «Детали»
- **onWellSelected(wellId)** — новая функция (строки 12020-12057):
  - Очищает state при пустом wellId
  - Сбрасывает все шаги
  - Загружает метаданные и baseline
  - Рендерит overview/tiles/stepper
  - Экспортирована как `window.onWellSelected`

## Files Changed

### Source code
- `backend/templates/adaptation_wizard.html` — редизайн Шага 7 (CSS + renderStep7) + фикс onWellSelected

## User Feedback & Preferences

- Пользователь явно попросил «да исправь баг с state.well» — приоритет фиксов над новой функциональностью
- Пользователь попросил «закоммить изменения» — предпочитает промежуточные коммиты
- Workflow: сначала реализация, потом тест, потом коммит, потом handoff

## Where We're Going

1. Проверить UI в браузере (не headless) — убедиться что 4 карточки работают как ожидается
2. Добавить сохранение состояния чекбоксов в localStorage (как другие шаги)
3. Интегрировать с PDF-сборкой — передавать выбранные главы в preview-pdf endpoint
4. Добавить индикаторы «сколько блоков выбрано» для каждой главы

## Risks & Blockers

- Git репозиторий повреждён (упоминается в HANDOFF_v2) — не делать checkout/reset/stash
- XeLaTeX только на рабочем хосте — PDF-тестирование ограничено

## Open Questions

- Как именно передавать выбранные главы в preview-pdf? Текущий endpoint принимает `only_chapter`, возможно нужен массив
- Нужно ли сохранять состояние Шага 7 между сессиями?

## Quick Start for Next Session

```bash
# Reference docs
cat CLAUDE.md
cat plans/handoffs/HANDOFF_adaptation_chapter_2026-06-24_v2.md

# Key files to read first
backend/templates/adaptation_wizard.html  # строки 802-909 (CSS), 11200-11512 (renderStep7)

# Verify current state
curl -s "http://127.0.0.1:8000/api/adaptation-report/stage-data?well_id=17" | jq .ok
# Должно быть: true

# UI-тест в браузере
open http://127.0.0.1:8000/adaptation-report
# Выбрать скв. 128, перейти на Шаг 7, проверить 4 карточки

# Next action
# Проверить интерактивность карточек: клик на заголовок включает/выключает,
# кнопка «Детали» раскрывает атомарные чекбоксы
```
