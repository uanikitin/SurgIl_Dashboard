# ТЗ + HANDOFF: глава «Отчёт за период» (chapter='period') — новая сессия

Дата: 2026-06-25. База: HEAD `395b4162` (рабочее дерево, НЕ закоммичено; git «битый»,
откат — `.restore_points/`). xelatex на dev НЕТ — финальный PDF проверять на рабочем хосте.

> **ПЕРЕД КОДОМ:** сверься с графом `graphify-out/` (`GRAPH_REPORT.md`, `graph.json`).
> Релевантные сообщества графа (хабы навигации в `GRAPH_REPORT.md`):
> `[[_COMMUNITY_Adaptation Report Service]]`, `[[_COMMUNITY_Adaptation Report Router]]`,
> `[[_COMMUNITY_Comparison Service]]`, `[[_COMMUNITY_Observation Chapter Renderer]]`.
> Граф мог устареть на 1 .py-файл — при сомнении `graphify update .`.
> Контекст по уже сделанной аналитике: `HANDOFF_scc_spectrum_effectiveness_2026-06-25.md`.

---

## 1. Цель

Самостоятельный **РАЗДЕЛ отчёта «Отчёт за период»** (нумерация раздела, напр. «3»),
привязанный к **скважине + произвольному периоду**, работающий по той же блочной
механике, что глава «Адаптация», но:
- период выбирается свободно (не привязан к этапам наблюдение/адаптация);
- набор инструментов — **полный, как в Адаптации** (анализ периода, сегменты, спектр,
  корреляция, LoRa↔УзКорГаз, ИРВ/эффективность); конкретные блоки сравнения владелец
  уточнит ПОСЛЕ первых тестов;
- отчёты **сохраняются, загружаются и дорабатываются** (несколько именованных отчётов
  на скважину, привязка well_id+период);
- блоки собираются в произвольном порядке, превью справа **HTML + PDF** (паритет).

**Принцип реализации:** зеркало `chapter='adaptation'` → `chapter='period'`, раздел
самостоятельный и **report-scoped** (привязан к конкретному сохранённому отчёту, а не
к скважине целиком — в этом главное отличие от адаптации).

---

## 2. Текущее состояние (что есть / что сломано)

### Уже реализовано (~40% UI-каркаса)
- **Вкладка «Периоды» (Шаг 8)** в `backend/templates/adaptation_wizard.html`:
  - панель `window._periodChapterPanel = initChapterPanel({chapter_id:'period', kinds:['period_full_analysis','period_comparison','segment_analysis','segment_comparison'], preview_endpoint:'/api/customer-daily/blocks', pdf_endpoint:'/api/adaptation-report/preview-pdf', pdf_only_chapter:'period'})` — ~стр.11963;
  - `_prCurrentReport`, `_prLoadAttachedBlocks` (~11994), `_prSaveAnalysis` (~13247),
    `_prLoadReports`/`_prLoadReport`/delete (~13300–13500), `_prSegmentWidget`;
  - блок `period_full_analysis` сохраняется И в `PeriodReport.blocks_snapshot` (PUT
    `/api/period-report/{id}`), И в `customer_report_block(chapter='period')` (POST
    `/api/customer-daily/blocks`) — ~стр.13247–13294.
- **Модель** `backend/models/period_report.py` → `PeriodReport(well_id, title,
  period_start, period_end, blocks_snapshot JSONB, status)`.
- **Роутер** `backend/routers/period_report.py` (`/api/period-report`) — CRUD.
- **Расчёт** `backend/services/customer_baseline_service.py`: `compute_period_analysis`
  (стр.209), `compute_period_stats` (стр.129).
- **Референс** `backend/services/monthly_report_service.py`: `compute_general_analysis`/
  `compute_irv_summary`/`compute_comparison`/`compute_segments` (стр.247–354) — пример
  расчёта блоков за период.

### Сломано / отсутствует (глава `period` НЕ прошита через стек)
| Слой | Файл / якорь | Проблема |
|---|---|---|
| Валидация kind | `customer_daily_service.py:142` `VALID_BLOCK_KINDS` | НЕТ `period_full_analysis`/`period_comparison` → POST блока падает `Invalid block kind` (тот же класс бага, что был у `pressure_spectrum`) |
| HTML-рендер | `static/js/chapter_render.js` (`renderChapter`, диспетчер по kind ~стр.3790+; PART_LABELS ~стр.18+) | НЕТ ветки `period_full_analysis` → панель пустая |
| Сбор данных PDF | `adaptation_report_service.py:3132` `collect_report_data`, `fast_chapter_only` (стр.3157, флаги `_need_*` ~3274) | НЕТ ветки `period`; собирает только observation/adaptation/customer_data/well_info |
| Форматтер блока | `adaptation_report_service.py:6550` `_format_adaptation_block` | НЕТ kind `period_full_analysis` |
| Роутер PDF | `routers/adaptation_report.py` preview-pdf; `_maybe_format_adapt_block` (стр.1249) | `pdf_only_chapter='period'` ничего не даёт; пропуск-признак блока — ключ `intro_text`/`has_data` |
| `.tex` | `templates/latex/adaptation_report.tex:2038` `if adaptation_blocks` / `2044 for ab in adaptation_blocks` | НЕТ секции «Отчёт за период» |
| Скриншоты Plotly | `services/plotly_png_service.py:39` `ADAPTATION_KINDS`, `:54` `OBSERVATION_KINDS` | НЕТ `PERIOD_KINDS`; для главы фильтрует блоки по KINDS (если kind не в списке — график не снимается) |
| Аналитич. блоки | их KINDS-списки + kinds панели | `period` не добавлен → spectrum/correlation/scc/segment/effectiveness в периоде не работают |
| Хранилище | `PeriodReport.blocks_snapshot` ⟷ `customer_report_block(chapter='period')` | Два параллельных механизма; для МНОЖЕСТВА отчётов на скважину нужен report-scoping |

---

## 3. Архитектурное решение

### Хранилище (главное)
Адаптация = ОДНА глава на скважину. Периоду нужно МНОГО именованных отчётов на
скважину (reload+edit). Значит блоки должны быть привязаны к КОНКРЕТНОМУ отчёту.
**Решение (Фаза 2):** `customer_report_block` += `period_report_id` (nullable FK на
`period_report.id`); период-блоки несут его; панель/превью/PDF фильтруют по
`period_report_id`. `PeriodReport` = метаданные (well_id+период+название+статус+порядок).
НЕ дублировать блоки в JSONB. (В Фазе 1 допустимо одно рабочее множество на скважину
через chapter='period' — для быстрого теста конвейера.)

### Реестр инвариантов (НЕ нарушать — из CLAUDE.md)
- **Единый рендер** `chapter_render.js` (`window.renderChapter`) рисует и HTML, и PDF
  (через Plotly→PNG `plotly_png_service`). Любой контент дублируется в HTML-рендере И
  в форматтере/`.tex` (PARITY HTML↔PDF).
- **`has_data` обязателен** в возврате форматтера блока — иначе `_maybe_format_adapt_block`
  (router:1249) переформатирует и сотрёт `latex_content`.
- **`VALID_BLOCK_KINDS`** — без записи kind блок не сохранится.
- **Изоляция глав:** общие kinds (segment/spectrum/…) показывать в period ТОЛЬКО при
  `params.chapter='period'` (как сделано для adaptation: `ADAPT_SHARED_KINDS` +
  предикат `wz5IsAdaptationBlock`).
- **Снапшот — источник истины**; новые поля появляются после пересчёта; scc — ещё и
  через `enrich_scc_snapshot` при выдаче.

---

## 4. План реализации (2 фазы)

### ФАЗА 1 — MVP (зеркало адаптации, быстрый тест HTML+PDF)
1. **kind:** `VALID_BLOCK_KINDS` += `period_full_analysis`, `period_comparison`
   (`customer_daily_service.py:142`).
2. **HTML:** в `chapter_render.js` добавить ветку `period_full_analysis` —
   ПЕРЕИСПОЛЬЗОВАТЬ `_buildAdaptationPeriodAnalysisHtml` (снапшот тот же:
   {adaptation/observation/optimal/comparison/irv/b1}); диспетчер по kind (~3790) +
   `_render*Charts` (~4896); PART_LABELS для `period_full_analysis`/`period_comparison`.
3. **PDF-сбор:** в `collect_report_data` (3132) добавить `_need_period` и сбор
   `period_blocks` по `params.chapter=='period'` (зеркало `adaptation_blocks`, циклы
   ~3867/4197); форматтер — kind `period_full_analysis` (зеркало
   `adaptation_period_analysis` в `_format_adaptation_block`); вернуть `period_blocks_fmt`
   в контекст.
4. **PDF-роутер:** ветка `fast_chapter_only='period'` / `pdf_only_chapter='period'` в
   `routers/adaptation_report.py`; `_maybe_format_period_block` (зеркало
   `_maybe_format_adapt_block`).
5. **`.tex`:** секция «\subsection*{Отчёт за период}» (зеркало §4.7 цикла
   `for ab in adaptation_blocks`, стр.2044) под `period_blocks`.
6. **Plotly:** `PERIOD_KINDS` в `plotly_png_service.py` (зеркало `ADAPTATION_KINDS`).
7. **Кнопки Шага 8:** открыть модалки аналитики с `chapter:'period'` + даты
   `period_start/period_end` (зеркало кнопок Шага 5, см.
   `HANDOFF_scc_spectrum_effectiveness`). Добавить `period` в KINDS аналитич. блоков и
   в `kinds`/SHARED панели «Периоды».
8. **Verify:** создать блок за период → панель показывает (HTML) → PDF собирается
   (`pdf_only_chapter='period'`) → набор HTML == PDF. Прогон `render_chart_pngs(payload,
   chapter='period')` + парсинг `.tex`. Тест на скв.128 (well_id=17).

### ФАЗА 2 — именованные отчёты (reload+edit; после первых тестов)
9. Миграция: `customer_report_block` += `period_report_id INTEGER NULL REFERENCES
   period_report(id)` (manual alembic, без autogenerate!). Индекс по (well_id,
   period_report_id).
10. Модалки/кнопки в периоде передают `period_report_id` текущего отчёта; панель/превью/
    PDF фильтруют по нему. `PeriodReport` — метаданные + порядок; убрать дублирование в
    `blocks_snapshot` (или хранить как immutable-копию при status='final').
11. UI «Периоды»: список сохранённых отчётов (well+период+название), загрузка → её блоки
    в панель; «доработать» → редактирование; «финализировать» → status='final'.
12. Блоки сравнения за период — по уточнению владельца (другой набор, чем в адаптации).

---

## 5. Карта файлов (что трогать)

| Файл | Роль в задаче |
|---|---|
| `services/customer_daily_service.py` | `VALID_BLOCK_KINDS`; `list_blocks` (фильтр по chapter/period_report_id; enrich) |
| `services/adaptation_report_service.py` | `collect_report_data` (+period), `_format_adaptation_block` (+period kind / зеркало), `period_blocks_fmt` |
| `routers/adaptation_report.py` | preview-pdf (+period), `_maybe_format_*` |
| `services/plotly_png_service.py` | `PERIOD_KINDS` |
| `static/js/chapter_render.js` | ветка `period_full_analysis`/`period_comparison`, PART_LABELS, диспетчеры |
| `templates/latex/adaptation_report.tex` | секция «Отчёт за период» (зеркало §4.7) |
| `templates/adaptation_wizard.html` | Шаг 8: кнопки аналитики (chapter='period'), kinds панели, period_report_id |
| `models/period_report.py` + `routers/period_report.py` | метаданные отчётов (Фаза 2) |
| `services/customer_baseline_service.py` / `monthly_report_service.py` | расчёт блоков периода (референс) |
| alembic | миграция `period_report_id` (Фаза 2, manual) |

---

## 6. Решения владельца (зафиксировано)
- Блоки: **полный набор как в Адаптации**; блоки сравнения — уточнит после первых тестов.
- Отличие: **самостоятельный РАЗДЕЛ** (нумерация, напр. «3»), может быть отдельным отчётом.
- Хранение: **привязка well_id + период**, отчёты загружаются и дорабатываются (несколько
  на скважину).

## 7. Verify-критерии
1. В Шаге 8 за выбранный период создаётся блок `period_full_analysis` (и аналитические
   блоки с chapter='period'); сохраняется без `Invalid block kind`.
2. Правая панель (HTML) показывает блоки; порядок drag-drop работает.
3. PDF (`pdf_only_chapter='period'`) собирает раздел «Отчёт за период»; набор рисунков/
   таблиц/абзацев == HTML (паритет).
4. (Фаза 2) Несколько именованных отчётов на скважину сохраняются, загружаются,
   дорабатываются.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
