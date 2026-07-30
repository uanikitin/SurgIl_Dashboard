# HANDOFF — Анализ стабильности скважины в период проведения работ (2026-06-26)

> Самодостаточное задание для НОВОЙ сессии. Можно вставлять как первый промпт.
> Соблюдай обязательный workflow проекта (CLAUDE.md): сперва Router →
> `MODE / LEAD_AGENT_FILE / HANDOFF PROMPT`, потом ждать запуска.

## Цель

Создать **новый анализ: «Стабильность работы скважины в период проведения наших
работ»** (ТПАВ / ГРП / смена штуцера / чистка и т.п.). Нужно оценить, как изменилась
стабильность/режим скважины **до / во время / после** работ, и дать «Балл эффективности
работ» + интерпретацию. Это отдельный анализ, переиспользующий механику двух
существующих «роз», НЕ ломая их.

## Обязательно прочитать ПЕРВЫМ

1. **`STABILITY_ANALYSIS_LOGIC.md`** (корень репозитория) — полный разбор логики обоих
   анализов и **§4 «Как переформатировать под анализ ваших работ»** (схема before/during/after,
   готовые «кирпичи», точки расширения, подводные камни). Это главный вход.
2. `backend/services/stability_rose_service.py` — роза нестабильности (7 осей, I, L*,
   режим эффективности ПАВ `_treatment_effectiveness`).
3. `backend/services/customer_rose_service.py` — роза критериев (6 метрик,
   `compute_raw_metrics`, перцентиль `_percentile_rank`, скользящие окна).
4. `backend/services/customer_daily_service.py::load_for_well` — источник данных `well_daily`.

## Что переиспользовать (НЕ писать заново)

- `customer_rose_service.compute_raw_metrics(df)` — 6 метрик на любой диапазон.
- `customer_rose_service._iter_history_windows` + `_percentile_rank` — сравнение «период ↔ фон».
- `stability_rose_service._compute_factors(df, w_trend, w_downtime)` — 7 осей + L* на любом df.
- `stability_rose_service._treatment_effectiveness` — ИРВ-Score реакции на вброс ПАВ
  (прямой прототип «оценки работ»).
- Выбор/фильтр штуцера: `_select_current_choke`, `_filter_by_choke` (есть в обоих сервисах).

## Предлагаемая архитектура (на согласование в SPEC)

1. Новый сервис `backend/services/works_stability_service.py`:
   `compute_works_analysis(db, well_number, work_from, work_to, *, baseline_days, mode, work_type)`.
   - Три окна: `before = [work_from − baseline_days; work_from)`, `during = [work_from; work_to]`,
     `after = (work_to; work_to + baseline_days]`.
   - На каждом окне — `compute_raw_metrics` (+ при необходимости `_compute_factors`).
   - Δ-метрики (after−before, during−before): спад дебита, прирост Q, простои, продувки, ΔP.
   - Перцентильный ранг during/after против истории ДО работ.
   - Итог: «Балл эффективности работ» (взвешенная сумма нормированных Δ) + вердикт + интерпретация.
   - Профиль весов под `work_type` (ТПАВ / ГРП / штуцер / чистка).
2. Новый `kind='works_analysis'`, `params.chapter='<своя глава>'` (НЕ 'customer' — изоляция!).
3. Рендер: ветка в `backend/static/js/chapter_render.js` (HTML — SOURCE OF TRUTH) +
   зеркало в `backend/services/adaptation_report_service.py` (`_format_*`) +
   `backend/templates/latex/adaptation_report.tex` (PDF). **PARITY обязателен.**
4. API: `POST /api/customer-daily/works-analysis/preview` (по образцу `/stability-rose/preview`).

## КРИТИЧЕСКИЕ ИНВАРИАНТЫ (уроки прошлой сессии — НЕ наступить повторно)

1. **PARITY HTML↔PDF.** Источник истины — `chapter_render.js::renderChapter`. Любой контент
   (абзац/таблица/рисунок) обязан появиться И в HTML, И в PDF. Сверять сборкой.
2. **Изоляция блоков по главам.** Блок общего `kind` распределяется по `params.chapter`.
   НЕ использовать catch-all `else` (именно так `segment_analysis` с `chapter='period'`
   протекал в §2 Заказчика — фикс: `elif chapter in (None,'','customer')`). На странице —
   фильтровать загруженные блоки по chapter (см. `refreshAttachedBlocks` в `customer_daily.html`).
3. **Снимок графиков (PDF) фильтруется по главе.** `plotly_png_service` снимает Plotly
   только для блоков, чей `params.chapter == переданная глава`. Для §2 `only_chapter='customer_data'`,
   а блоки помечены `chapter='customer'` → рассинхрон; нормализация уже есть в
   `adaptation_report.py` (`_chart_chapter = 'customer' if only_chapter=='customer_data'`).
   Для НОВОЙ главы заложить такую же нормализацию, иначе графики не попадут в PDF.
4. **Описания заморожены в снимке (БД).** Тексты `descriptions` берутся из `data_snapshot`,
   а не из живого кода. Правка словаря в сервисе НЕ меняет старые блоки — нужна миграция
   снимков в БД (как делали для `stability_rose`).
5. **Осторожные формулировки.** Причинность (вода/обводнение/эффект ТПАВ) — ТОЛЬКО
   предположительно («может указывать», «возможно»), т.к. изменения Q/ΔP вызываются и
   другими факторами. Никаких категоричных выводов.
6. **Порядок блоков = sort_order** (как в HTML preview `renderChapterPreview`), а не по типу.
   В PDF уже единый цикл `customer_chapter.ordered` — для новой главы держать тот же принцип.

## Верификация (определение «работает»)

- Собрать PDF: `POST /api/adaptation-report/preview-pdf` (сервер на :8000) и сверить с HTML
  главой по той же скважине — поабзацно/потаблично/порисуночно.
- Проверить на скважине с реальными работами (например, скв.128 = well_id 17 — есть вбросы ПАВ).
- Метрики `before/during/after` должны быть воспроизводимы и устойчивы к малым окнам
  (флаг достоверности при `< 7..8 точек`, не «жёсткий» вывод).

## Рекомендуемый старт

`MODE: SPEC` — сперва ТЗ: точные метрики, окна, формула «Балла работ», профили весов под
типы работ, контракт снимка `works_analysis`, места рендера (HTML+PDF). Код — после согласования.
LEAD кандидаты: Analyst (логика/ТЗ) → затем SignalProcessingEngineer/APIEngineer (реализация).
