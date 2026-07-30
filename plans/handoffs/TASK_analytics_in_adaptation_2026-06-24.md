# ЗАДАНИЕ (новая сессия): аналитические блоки в главе АДАПТАЦИЯ (Шаг 5)

**Цель:** сделать те же три блока доступными в главе **Адаптация (Шаг 5 мастера)**,
как они уже работают в Наблюдении (Шаг 3):
- `pressure_spectrum` (спектр давления),
- `param_correlation` (зависимость параметров),
- усиленный `sensor_customer_comparison` (анализ согласия LoRa/УзКорГаз).

**Контекст:** блоки УЖЕ переиспользуемые — роутятся по `params.chapter`
(`observation`/`adaptation`), а в `.tex` уже есть ветки §4.7 (Адаптация). Модалки и
виджеты **общие** (включены в страницу один раз), `chapter` передаётся в `open*()`.
Поэтому работа в основном **UI-обвязка Шага 5 + пара доработок PDF**, без новых
сервисов/эндпоинтов. Полная карта блоков — `HANDOFF_analytics_blocks_2026-06-24.md`.

⚠️ Перед правкой: прочитать граф (`graphify-out/`), сделать бэкап (git повреждён —
откат через `.restore_points/observation_2026-06-23/`). xelatex только на рабочем хосте.

---

## Шаги

### 1. Кнопки в Шаге 5 (`adaptation_wizard.html`)
Рядом с панелью сохранения блоков адаптации добавить 3 кнопки, открывающие ТЕ ЖЕ
модалки с `chapter: 'adaptation'` и датами из этапа адаптации (`wz5-from`/`wz5-to`):

```html
onclick="openPressureSpectrum({wellId: state.well?.id, wellNumber: state.well?.number, chapter: 'adaptation', dateFrom: (document.getElementById('wz5-from')?.value||'').slice(0,10), dateTo: (document.getElementById('wz5-to')?.value||'').slice(0,10)})"
onclick="openParamCorrelation({...chapter:'adaptation'..., dateFrom: wz5-from, dateTo: wz5-to})"
onclick="openSensorCustomerComparison({...chapter:'adaptation'..., dateFrom: wz5-from, dateTo: wz5-to})"
```
(Образец — кнопки Шага 3 `wz3-spectrum-btn` / `wz3-correlation-btn` / `wz3-compare-lora-btn`,
~стр.6440. Скрипты/модалки уже подключены — НИЧЕГО дублировать не нужно.)

### 2. Kinds панели главы Адаптация (`adaptation_wizard.html`, ~стр.8665)
Добавить новые виды в список `kinds:` панели адаптации:
```js
kinds: ['adaptation_period_analysis','adaptation_comparison','optimal_window',
        'reagent_irv_summary','adaptation_effectiveness','segment_analysis',
        'segment_comparison',
        'sensor_customer_comparison','pressure_spectrum','param_correlation'],
```
Иначе сохранённые блоки не подтянутся в правую панель Шага 5.

### 3. Метки/иконки kind для Шага 5
Если у Шага 5 свой `_kindLabel`/`_kindColor`/`ADAPT_PART_LABELS` — добавить туда
`pressure_spectrum`, `param_correlation`, `sensor_customer_comparison` (как в Шаге 3,
~стр.2990). Проверить `wz5IsAdaptationBlock`/`ADAPT_UNIQUE_KINDS` — включить новые
виды, чтобы фильтрация по главе работала.

### 4. PDF §4.7 — закрыть пробелы (`adaptation_report.tex` + форматтер)
Проверить и доработать ветки §4.7 (`%% for ab in adaptation_blocks`):
- `pressure_spectrum` §4.7 — ветка ЕСТЬ (`ab.kind == 'pressure_spectrum'`, id `ps-{ab.block_id}-chart-ptube/-dp`). Проверить визуально.
- `param_correlation` §4.7 — ветка ЕСТЬ (id `pc-{ab.block_id}-chart`). Проверить.
- **`sensor_customer_comparison` §4.7 — ПРОБЕЛ.** Эта ветка рендерит СТРУКТУРНЫЕ поля
  (`ab.summary`, `ab.table_rows`), НЕ `latex_content`. Поэтому **анализ согласия +
  график отклонения, добавленные за прошлую сессию, в §4.7 НЕ показываются** (они
  попали только в §3.4 через `latex_content`). Нужно в §4.7-ветке scc добавить:
  - lookup графика отклонения `scc-{ab.block_id}-chart-dev` (как в §3.4, стр.~1617);
  - блок «Анализ согласия» из `ab.analysis.{q_working,q_total,dp}` (вердикты + таблица
    bias/MAPE/r/тренд/задержка). `_format_sensor_customer_comparison` уже возвращает
    snapshot.analysis — но в returned dict его, возможно, надо прокинуть как поле
    `analysis` (сейчас оно только в `latex_content`). Проверить return форматтера и
    при необходимости добавить `"analysis": snap.get("analysis")` в возвращаемый dict.

### 5. Проверка загрузки блока по главе (сервис)
`adaptation_report_service.py` уже роутит `kind in (sensor_customer_comparison,
pressure_spectrum, param_correlation)` по `params.chapter=='adaptation'` →
`adaptation_blocks`. Проверить, что блоки с chapter='adaptation' реально попадают в
`adaptation_blocks_fmt` и форматтер вызывается (диспетчеры в обоих циклах: основной
~4142 и stub ~3429).

---

## Критерии готовности (verify)
1. В Шаге 5 видны 3 кнопки; клик открывает модалку с подставленными датами этапа
   адаптации; «Рассчитать» → превью; «Добавить в отчёт» → блок с `params.chapter='adaptation'`.
2. Сохранённый блок появляется в правой панели главы Адаптация (Шаг 5) и в превью.
3. Собрать PDF скв.128 (well_id=17) → раздел §4.7: спектр (2 гистограммы+таблица+описание),
   зависимость (scatter+регрессия), сравнение УзКорГаз (Q+тренды, **отклонение**,
   **анализ согласия**) — набор совпадает с §3.4 (паритет).
4. Проверочный скрипт (как в прошлой сессии): создать блок с chapter='adaptation',
   прогнать `plotly_png_service.render_chart_pngs(payload, chapter='adaptation')` —
   убедиться, что снимаются `ps-{id}-*`, `pc-{id}-chart`, `scc-{id}-chart-dev`.

## Тестовые данные
Скв.128 = well_id=17. Период адаптации в БД ~2026-02-22…27 (взять из well_status/state).
Не забыть: перезапуск uvicorn, hard-refresh; пересчёт блоков для новых полей; чистка
тестовых блоков (588 спектр, 595 зависимость — из главы Наблюдение).

## id графиков (для §4.7 lookup)
| kind | id |
|---|---|
| pressure_spectrum | `ps-{ab.block_id}-chart-ptube`, `ps-{ab.block_id}-chart-dp` |
| param_correlation | `pc-{ab.block_id}-chart` |
| sensor_customer_comparison | `scc-{ab.block_id}-chart-q`, `-chart-dp`, `-chart-dev` |
