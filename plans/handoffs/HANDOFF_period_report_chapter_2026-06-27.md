# HANDOFF: глава «Отчёт за период» (chapter='period') — состояние на 2026-06-27

Дата: 2026-06-27. Тест-скважина: **well_id=17 (скв.128)**.
Исходное ТЗ: `plans/handoffs/TASK_period_report_chapter_2026-06-25.md`.
Аналитика-контекст: `HANDOFF_scc_spectrum_effectiveness_2026-06-25.md`.

> **xelatex на dev НЕТ.** Проверка PDF: `render_chart_pngs(payload, chapter='period')` +
> Jinja-render `.tex` (template.render) + парсинг. Финальный PDF собирает владелец на рабочем хосте.
> **Параллельная сессия активно правит файлы** (видны конкурентные изменения — особенно
> `adaptation_report.tex`, `adaptation_report_service.py`, `chapter_render.js::adaptation_effectiveness`).
> Перед правкой — перечитывай файл (line-числа плывут).

---

## 1. Что СДЕЛАНО и работает

### ФАЗА 1 (MVP, зеркало адаптации) — прошита через стек, проверена
- `services/customer_daily_service.py` — `VALID_BLOCK_KINDS += period_full_analysis, period_comparison`.
- `services/plotly_png_service.py` — `PERIOD_KINDS` (зеркало `ADAPTATION_KINDS`).
- `services/adaptation_report_service.py`:
  - `collect_report_data` — `_need_period`; сбор `period_blocks` (params.chapter='period') в обоих
    путях (main + fast_block_only); фильтр по `period_report_id`; форматирование через
    `_format_period_block_with_meta` (см. §4).
  - `_format_period_block` — диспетчер: `period_full_analysis`→как `adaptation_period_analysis`
    (kind сохраняется), `period_comparison`→`_format_period_comparison`, общие kinds→свои форматтеры.
- `routers/adaptation_report.py` — `_SECTION_KEYS += 'period'`; plotly `_kinds += PERIOD_KINDS`;
  `_maybe_format_period_block`; контекст `period_blocks`.
- `static/js/chapter_render.js` — ветка `period_full_analysis` → переиспользует
  `_buildAdaptationPeriodAnalysisHtml`; PART_LABELS-алиас; `_renderAdaptationCharts` (префикс
  `adapt-{id}-`); диспетчеры HTML+charts.
- **`.tex`:** тело §4.7 вынесено в общий partial **`templates/latex/_attached_blocks.tex`**
  (ЕДИНЫЙ ИСТОЧНИК, parity), подключается `\BLOCK{ include }` для adaptation И period.
  Проверено: вывод adaptation БАЙТ-в-байт идентичен до/после рефактора.

### Номер раздела — настраивается
- `period_section_no` в `CustomDatesRequest` → контекст → `.tex` (`_psec = period_section_no or '3'`
  управляет заголовком/подразделами/рис.). UI: поле «№ раздела» (`#pr-section-no`) в Шаге 8,
  уходит в `_getPeriodDates`.

### Управление блоками (карточки + drag-drop) — Шаг 8
- `_prLoadAttachedBlocks` — богатые карточки (зеркало `wz5LoadAttachedBlocks`): parts-тогглы
  (`PERIOD_PART_LABELS`/`_prRenderPartsToggles`/`_prTogglePart`), удаление, просмотр
  (`wz5OpenBlockView`), drag-drop (`BlockReorder.init`).
- Кнопка **«🗑 Удалить все блоки»** (`#pr-delete-all-btn` → `_prDeleteAllBlocks`) — удаляет
  ТОЛЬКО блоки текущего отчёта.

### ИЗОЛЯЦИЯ ОТЧЁТОВ (через params.period_report_id, БЕЗ миграции БД)
- Все period-блоки при создании пишут `params.period_report_id = _prCurrentReport.id`:
  `_prSaveAnalysis`, `_prSaveCmp`, segment-виджет (`getPeriodReportId`), 3 аналитич. виджета
  (`opts.period_report_id`→params), аналитич. кнопки (`window._prAnalyticsArgs()`).
- Фильтр строгий: `prIsCurrentReportBlock` = `prIsPeriodBlock` + `prBelongsToReport`
  (period_report_id === текущий). Левый список И панель (`block_filter`).
- **PDF:** `period_report_id` в `CustomDatesRequest` → `collect_report_data` фильтрует period-блоки.
- **МНОГОПЕРИОДНЫЙ PDF (параллельная сессия):** `_finalize_pdf_response` строит `periods_list`
  (группировка `period_blocks_fmt` по `period_report_id`, каждый отчёт = подраздел), `is_full_report`,
  `sec`; `.tex` период-секция итерирует `periods_list`. Обёртка
  `_format_period_block_with_meta` пробрасывает `period_report_id`/`block_id` на верхний уровень
  блока (нужно для группировки). Мои блоки совместимы.
- **БАГ ИСПРАВЛЕН (2026-06-27):** `_prOpenReport`/`_prCloseEditor` не перезагружали блоки →
  новый отчёт показывал старые карточки. Добавлен `_prLoadAttachedBlocks()` + сброс конструктора
  сравнения в конце открытия/закрытия.

### Блок «Оценка эффективности (сравнение периодов)» = `period_comparison`
- Плитка **«⚖️ Оценка эффективности»** (Шаг 8) → конструктор `pr-sec-compare-metrics`:
  чек-лист источников → «Построить» (preview через `renderChapter`) → «Сохранить как блок».
- **Источники = ГОТОВЫЕ данные из базы** (`_prBuildCmpSources`), НЕ пересчёт текущего:
  - этапы скважины из СОХРАНЁННОГО блока адаптации (`adaptation_period_analysis`,
    `data_snapshot.{observation, adaptation, optimal, b1}`) — реальные этапы со своими датами;
  - другие сохранённые отчёты-периоды (`/api/period-report/{well}/list` → `/{id}` → snapshot.adaptation);
  - **«Адаптация» как источник = СОХРАНЁННЫЙ этап** (НЕ `r.adaptation`, иначе дублировал бы текущий).
  - Текущий период = `_prLastResult.adaptation` (свежий расчёт), подпись = имя отчёта + даты снизу.
- Рендер (PARITY): `_buildPeriodComparisonHtml` + `_renderPeriodComparisonCharts` —
  **стиль как `adaptation_effectiveness`** (жёлтая карточка `#fef9c3`/`#facc15`, per-метрика
  `_metCard`, подписи, блок «📝 Заключение»). **Столбчатые диаграммы** (vbar): Q/ΔP/простой,
  диви `prcmp-{id}-q/-dp/-down`. Таблица: имена+даты (`\shortstack` в PDF), Δ/% по столбцам.
  Форматтер `_format_period_comparison` (`cmp_rows`, `cmp_targets[label,sublabel]`, `text_lines`).
  Ветка `period_comparison` в `_attached_blocks.tex` (таблица + 3 figure + список).
- PART_LABELS: `summary_table` / `overlay_charts` / `description` (parts-ключ графиков остался
  `overlay_charts`, хотя это уже столбики).

---

## 2. ПАУЗА: анализ продувок + КИВ (решения приняты, НЕ реализовано)

**Контекст (диагностика на скв.128, июнь 2026-05-31→06-29):**
- Простой 4.07ч = **стравливание 3.12ч + набор давления 0.78ч** + прочий 0.17ч.
- 5 продувок (все маркерные). Набор давления ≈ **9 мин/продувку** — мало.
- **КИВ/простой считаются ПРАВИЛЬНО:** `collect_stage_stats` (adaptation_report_service.py:633)
  берёт `summary["downtime_total_hours"]` (venting+buildup+idle), НЕ legacy `downtime_hours`.
- **Корень «мало»:** `buildup_end` = маркер оператора 'stop' (4–15 мин), когда P восстановилось
  частично (напр. P 17→7→13 при рабочем ~17). Реальное восстановление дольше, но в buildup не входит.
  Так одинаково и на главной (тот же `compute_full_flow`/`PurgeDetector`).

**Решения владельца:**
1. **«Исправить алгоритм везде»** — расширить детекцию набора давления до реального восстановления P
   в ОБЩЕМ `PurgeDetector` (затронет главную + анализ дебита + period). РИСК: golden flow-regression.
2. **«Таблица продувок»** в блоке периода.

**Где править / переиспользовать (всё уже есть):**
- `services/flow_rate/purge_detector.py`:
  - `_detect_from_markers` (стр.207), полный цикл: `buildup_end = stop_time` (стр.~280) ← ТУТ.
    Расширить до МАКСИМУМА (marker_stop, curve_recovery). Recovery: `_estimate_buildup_end`
    (стр.602) восстанавливает к `recovery_threshold(0.8)×p_before` — но p_before берётся неудачно
    (10 точек до buildup_start = середина стравливания). Лучше считать к `recovery_threshold ×
    cycle.p_start` (рабочее давление до продувки). Кап `max_buildup_hours`.
  - `PurgeCycle.to_dict()` (стр.91): venting/buildup_duration_min, p_start/bottom/end, source, excluded.
    «Полная/неполная» = есть ли обе фазы (venting+buildup) / маркеры start+press+stop.
  - `recalculate_purge_loss_with_cycles` (стр.679): purge_flag=1 на весь цикл → расширение buildup
    автоматически увеличит downtime.
- `summary` из `build_summary` (summary.py:14) уже отдаёт: `purge_venting_count/hours`,
  `purge_buildup_hours`, `purge_marker_count`, `purge_algorithm_count`, `purge_loss_total`,
  `purge_loss_daily_avg`. `purge_cycles` — list[PurgeCycle].
- Источник данных для таблицы в периоде: `compute_full_flow(well, from, to)` (full_pipeline.py:38)
  уже вызывается в `collect_stage_stats` (стр.607). Нужно положить `purge_cycles`+purge-метрики
  в снапшот period_full_analysis и отрисовать (HTML chapter_render.js + .tex, parity).
- **После правки:** прогнать flow-regression golden (CODEMAP §2: `test_flow_regression`), сверить
  изменение КИВ на 5 скважинах, предупредить владельца (главная страница тоже изменится).

**Точка возобновления:** инспекция минутных данных вокруг продувки #1 (06-20 15:00–18:40), чтобы
задать критерий конца восстановления (до рабочего P / до dp>порог). Команда прервана владельцем.

---

## 3. Инварианты (НЕ нарушать)
- **PARITY HTML↔PDF** — `chapter_render.js` = источник; контент дублируется в форматтере/`.tex`.
  Графики PDF = те же Plotly-диви, снимаются `plotly_png_service` (id совпадают с ключами `.tex`).
- `has_data` в возврате форматтера (иначе `_maybe_format_*` сотрёт).
- Изоляция глав: общие kinds — только при `params.chapter='period'`.
- Изоляция отчётов: `params.period_report_id`. Legacy-блоки БЕЗ него не видны — пересоздать/удалить.
- Снапшот = источник истины.

## 4. Карта файлов
| Файл | Роль |
|---|---|
| `services/customer_daily_service.py` | VALID_BLOCK_KINDS |
| `services/plotly_png_service.py` | PERIOD_KINDS |
| `services/adaptation_report_service.py` | collect_report_data(+period,+period_report_id), `_format_period_block`, `_format_period_comparison`, `_format_period_block_with_meta`, collect_stage_stats(downtime/КИВ) |
| `routers/adaptation_report.py` | _SECTION_KEYS, period_section_no, period_report_id, periods_list, resolved_period_ids, is_full_report, sec |
| `templates/latex/adaptation_report.tex` | период-секция (periods_list, многопериод) |
| `templates/latex/_attached_blocks.tex` | общий partial: period_full_analysis + period_comparison ветки |
| `static/js/chapter_render.js` | period_full_analysis + period_comparison билдеры/charts/PART_LABELS |
| `templates/adaptation_wizard.html` | Шаг 8: карточки, конструктор сравнения, изоляция, № раздела, удалить-все |
| `static/js/observation_segment_widget.js`, `param_correlation_widget.js`, `sensor_customer_comparison.js`, `pressure_spectrum_widget.js` | inject period_report_id |
| `services/flow_rate/purge_detector.py`, `summary.py`, `downtime.py`, `full_pipeline.py` | продувки/простой/КИВ (ПАУЗА §2) |

## 5. Verify-критерии
1. Новый отчёт → пусто; старые блоки других отчётов не видны; назад в прежний → блоки на месте. ✅
2. Блоки-карточки: parts-тогглы, удаление, drag-drop, «удалить все» (только текущий отчёт). ✅
3. `period_comparison`: источники из базы (этапы адаптации + др. периоды), без дублей; стиль как
   adaptation_effectiveness; столбики Q/ΔP/простой; таблица имена+даты+Δ/%. ✅ (рендер проверен)
4. PDF: `render_chart_pngs(chapter='period')` → `adapt-{id}-*`, `prcmp-{id}-q/-dp/-down`; `.tex`
   parse; набор HTML==PDF. ✅
5. (ПАУЗА) Продувки: расширенный buildup → реальный простой; таблица продувок; полные/неполные.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
