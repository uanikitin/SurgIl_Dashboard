# HANDOFF — Аналитика главы «Адаптация»: спектр-сравнение, сопоставление LoRa↔УзКорГаз, оценка эффективности, структура отчёта (2026-06-25)

База: HEAD `395b416` (рабочее дерево, НЕ закоммичено; git «битый» — diff/commit работают
частично, откат — через `.restore_points/`). Точки восстановления этой сессии:
`.restore_points/analytics_adaptation_2026-06-24/`, `.restore_points/spectrum_compare_2026-06-24/`.

Все правки проверены: `.tex` парсится Jinja-движком проекта; JS — `new Function()` в Chromium;
рендер — через Playwright + `chapter_render.js`; живой API — на скв.128 (well_id=17).
**xelatex на dev НЕТ** — финальную сборку PDF проверять на рабочем хосте.

---

## 0. Критическая архитектура (читать первым)

- **Единый рендер главы — `backend/static/js/chapter_render.js` (`window.renderChapter`)**.
  Он рисует и HTML-превью (правая панель + модалки), и PDF (через
  `plotly_png_service` headless-снимки Plotly). PARITY: любой контент дублируется в
  `chapter_render.js` (HTML) И в форматтере/`.tex` (PDF).
- **Модалки-виджеты WYSIWYG:** превью в модалке должно рисоваться через
  `window.renderChapter([block], {containerId})` — иначе оператор не видит то, что
  сохранит. `pressure_spectrum_widget.js` и (с этой сессии) `sensor_customer_comparison.js`
  так и делают. НЕ возвращаться к «своему» рендеру в модалке.
- **Снапшот — источник истины.** Всё, что показывается, должно лежать в
  `data_snapshot` блока (или достраиваться enrich'ем при выдаче). Новые поля
  появляются только после ПЕРЕСЧЁТА блока («Рассчитать» заново) — кроме того, что
  достраивает `enrich_*`.
- **`VALID_BLOCK_KINDS`** (`customer_daily_service.py`) — белый список kind. Если kind
  не в нём → `create_block` падает `Invalid block kind`, блок НЕ сохраняется. (Этот баг
  ловил `pressure_spectrum`/`param_correlation` — исправлено.)
- **Роутерный `_maybe_format_adapt_block`** (`routers/adaptation_report.py:1249`)
  пропускает блок как «готовый» только при наличии ключа `intro_text` ИЛИ `has_data`.
  Форматтер блока ОБЯЗАН вернуть `has_data` — иначе блок переформатируется
  `_format_adaptation_block` (не знает kind) и `latex_content` стирается (графики
  выживают, текст — нет).

---

## 1. Спектр давления — сравнение этапов (этап 2 сделан)

Блок `pressure_spectrum`. Наложение сохранённых спектров на текущий + вердикт.
- **Модалка** `_pressure_spectrum_modal.html` + `pressure_spectrum_widget.js`: секция
  «🔀 Сравнить со спектром» — чек-лист сохранённых спектров скважины
  (`GET /api/customer-daily/blocks?kinds=pressure_spectrum`). Выбор → `snapshot.overlays`
  (копия signals). При сохранении встраивает `overlays` + `comparison`.
- **Рендер** (`chapter_render.js`): свой период = 2 раздельных графика (raw «мин»);
  наложение = отдельные `ps-{id}-chart-ptube-cmp` / `-dp-cmp` (Y нормируется в «% времени»,
  легенда). `window.buildPressureSpectrumComparison(snap, chapter)` — ЕДИНЫЙ источник
  вердикта (сужение = улучшение; расширение НЕ трактуем однозначно, особ. на адаптации —
  реакция на вброс/переходный процесс).
- **PDF**: `_format_pressure_spectrum` рендерит `snap.comparison`; `.tex` §3.4/§4.7 ловят
  `ps-…-cmp` (отдельная figure). `plotly_png_service` снимает …-cmp автоматически (по
  `.js-plotly-plot` id).
- **НЕ сделано:** этап 2 для `param_correlation` (наложение двух облаков+регрессий).

## 2. Сопоставление LoRa ↔ УзКорГаз (sensor_customer_comparison)

Сервис `comparison_service.build_sensor_customer_comparison`. Ключевое за сессию:
- **Модалка теперь WYSIWYG** (рендер через renderChapter), снапшот несёт `analysis`,
  `methodology`, `trend_characters`, `deviation_summary`, `display`, `params.parts`.
- **График отклонения**: Δ% относительно ДАННЫХ LoRa (`delta_q/sensor_q·100`), стиль
  настраивается в модалке (`display.dev_style`: line/area/stem/bar), **зоны допуска с
  настраиваемыми порогами** (`display.dev_tol_green/amber`, дефолт 15/30).
- **Анализ соответствия — ОБЪЕКТИВНЫЙ** (`_trend_character`): несколько устойчивых мер,
  а НЕ одна шумная посуточная доля — (1) общий тренд (знак наклона сглаж. ряда),
  (2) форма с учётом ЗАДЕРЖКИ (макс. кросс-корр. при сдвиге ±L → `shape_corr`+`best_lag`),
  (3) посуточное совпадение (справочно). Класс `match_level` full/partial/none.
  Считается по 3 показателям: `trend_characters` = [Q раб, Q общ, ΔP].
- **Заключение** (`_comparison_conclusion`) учитывает ДВА сравнения: ВЕЛИЧИНА (отклонение %)
  + СООТВЕТСТВИЕ (характер+форма r). Единый источник для build и enrich.
- **`enrich_scc_snapshot(snap)`** — достраивает analysis/trend_characters/methodology/
  deviation_summary + обновляет старый conclusion из `daily_diff` (без БД). Вызывается в
  `customer_daily_service.list_blocks` (HTML) и `_format_sensor_customer_comparison` (PDF).
  → старые блоки показывают весь анализ БЕЗ пересоздания.
- **НЕ сделано:** полоса допуска отдельно по ΔP; поправочный коэффициент scale/offset к LoRa.

## 3. Оценка эффективности (adaptation_effectiveness)

- **Настройки (parts):** `intro`, `summary_table`, `chart_q/chart_dp/chart_downtime`,
  `captions`, `series_b1/series_b2/series_r` (столбцы B1/B2/R на диаграммах + соответств.
  дельты; R★ всегда), `verdict`, `recommendation`.
- **Сводная таблица** (`summary_table`): строки Q раб/ΔP/нераб.время/КИВ (+Score),
  столбцы B1/B2/R/R★ — **фильтруются теми же series-тогглами, что и графики** (снятие B1
  убирает столбец и в таблице, и на диаграмме). HTML: `tCols` в
  `_buildAdaptationEffectivenessHtml`. PDF: формат­тер строит `eff_table_latex` (динам.
  tabularx) + `eff_show_table`.
- **Intro + пояснения к диаграммам** (`intro`/`captions`) — единый текст HTML+PDF.

## 4. Структура главы «Адаптация» (PDF + HTML)

- Шапка §4.7 → `\subsection*{Этап адаптации}` (служебный текст «Блоки сохранены…» и
  «Предупреждения» убраны). **Мета-таблица титула** (Документ/Горизонт/Штуцер + этапы)
  убрана — остался только заголовок документа.
- **Нарратив периода в PDF**: `adapt.narrative` → `period_narrative` (через
  `_narrative_to_latex`) → после таблицы статпоказателей.
- **Цели разделов (intro/purpose)** перед каждым блоком — единый текст в `.tex` И
  `chapter_render.js`: period_analysis, optimal_window (+принцип выбора R★ по Score),
  reagent_irv_summary, segment_analysis, adaptation_comparison, segment_comparison.
  Пояснение перед «Сравнение метрик B1·B2·R·R★».
- **Новые тогглы adaptation_period_analysis** (default-ON, парность HTML↔PDF):
  - `setup_description` — ШУ-50-З5-550 (дозирование ТПАВ), SMOD-03.001U, расчёт дебита
    по коэф. СП «Uz-Kor Gas Chemical».
  - `sensor_table` — Табл. 2.1 «Параметры датчиков» (8 строк, из фото оператора).
  - `flow_methodology` — формулы Гилберта-Пирвердяна + алгоритм + Q_loss (из `well.html`).
  HTML: `_adaptSetupDescriptionHtml/_sensorParamsTableHtml/_flowMethodologyHtml`.
  PDF: флаги `show_setup_description/show_sensor_table/show_flow_methodology` из формат­тера.

---

## 5. Карта затронутых файлов

| Файл | Что |
|---|---|
| `services/comparison_service.py` | `_trend_character` (объективный), `_trend_characters_from_daily`, `_comparison_conclusion`, `_deviation_summary_from_daily(+t1,t2)`, `_dev_tolerances`, `_methodology_text`, `enrich_scc_snapshot` |
| `services/customer_daily_service.py` | `VALID_BLOCK_KINDS` (+pressure_spectrum/param_correlation); `list_blocks` зовёт `enrich_scc_snapshot` |
| `services/adaptation_report_service.py` | `_format_sensor_customer_comparison` (+enrich, methodology, trend table, deviation), `_format_pressure_spectrum`/`_format_param_correlation` (+`has_data`, comparison), `_format_adaptation_block` (effectiveness table+intro+captions; period setup/sensor/methodology flags + `period_narrative`) |
| `services/plotly_png_service.py` | `ADAPTATION_KINDS` (+sensor_customer_comparison) |
| `static/js/chapter_render.js` | scc build/render (модалка-парность, зоны, dev_style, методика, trend-таблица 3 показателя), pressure_spectrum overlay + `buildPressureSpectrumComparison`, effectiveness (таблица+intro+captions+series-фильтр), period (setup/sensor/methodology + цели разделов), PART_LABELS |
| `static/js/sensor_customer_comparison.js` | WYSIWYG-модалка (renderChapter), dev_style/пороги, parts, полный snapshot |
| `static/js/pressure_spectrum_widget.js` | чек-лист overlay, comparison при сохранении |
| `templates/components/_sensor_customer_modal.html` | контейнер `sc-preview` + select стиля + пороги + чекбоксы |
| `templates/components/_pressure_spectrum_modal.html` | секция сравнения спектров |
| `templates/latex/adaptation_report.tex` | §4.7 → «Этап адаптации», нарратив периода, цели разделов, setup/sensor/methodology, scc dev-зоны, ps-cmp, effectiveness-таблица; убраны мета-таблица + warnings |
| `templates/adaptation_wizard.html` | ADAPT_PART_LABELS (все новые тогглы), kinds панели Шага 5, кнопки аналитики |

## 6. Перед проверкой / деплоем

- **uvicorn** — Python подхватывается `--reload`. **Hard-refresh** для статики (JS/HTML).
- **Пересчёт блоков** для НОВЫХ полей (display/comparison/trend и т.п.). scc-блоки
  доп. достраиваются enrich'ем — анализ виден и для старых.
- **xelatex** — финальный PDF на рабочем хосте.
- Открытый вопрос: `flow_methodology` сейчас default-ON (снимается галочкой). Если нужен
  default-OFF (opt-in) — поправить дефолт в `_wz5PartsOf`/`_getPartsForBlock` (default-off
  set) + раздельные гейты.

---

## 7. Сессия 2026-06-27 — переделка диаграмм «Оценки эффективности» + правки PDF

Продолжение работы над блоком `adaptation_effectiveness` и визуалом главы. Скв.128 (well_id=17),
период адаптации 2026-02-17 → 2026-02-27. **xelatex ЕСТЬ на dev** (TinyTeX:
`~/Library/TinyTeX/bin/universal-darwin/xelatex`) — PDF собирается локально через
`POST /api/adaptation-report/preview-pdf` (нужны obs_from/obs_to + adapt_from/adapt_to +
`only_chapter:"adaptation"`). PNG превью: `render_chart_pngs({'blocks':[blk]}, out, chapter=...)`.

### 7.1. Диаграммы эффективности — ИТОГОВЫЙ дизайн (lollipop с якорем B2)
Несколько итераций забракованы владельцем (вертик./гориз. бары, зелёная «зона улучшения»,
2 линии баз, consecutive-дельты — «непонятно, примитивно, путает»). Привлечён **UIDesigner-агент**
→ финальный дизайн в `_renderEffectivenessChart` (bar-ветка, теперь self-contained `return`):
- **Lollipop с якорем B2**: строки сверху вниз R★/R/B2/B1; одна якорная вертикаль на значении
  B2 (наблюдение); СТЕРЖЕНЬ от B2 до значения = дельта визуально; точка на конце.
- **Цвет = направление**: R/R★ синий/зелёный если лучше базы (по `betterUp`: Q↑/ΔP↑/простои↓),
  иначе красный `#c62828`; B1 серый, B2 тёмно-серый. Дельта — ЧИСТЫЙ текст «+11.3 (+133%)».
- Скрытие периодов работает (`rows` фильтруются по `idx`/series_b1/b2/r). Держит разброс 102 vs 0.1.
- **КЛЮЧЕВАЯ МОДЕЛЬ:** R и R★ = РЕЗУЛЬТАТЫ; B2 (наблюдение) и B1 (заказчик) = БАЗЫ. Разницы — R/R★
  к базам, НЕ «к соседнему столбцу».
- Настройки в снапшоте `display`: `eff_chart_style` (bar/lollipop/dot/diff), `eff_orientation`,
  `eff_color_scheme` (5 палитр), `eff_diff_base/target`. Селекторы в плитке `wz5RenderEffectivenessTile`.

### 7.2. Отдельная плитка эффективности + выводы
- **`wz5RenderEffectivenessTile`** (adaptation_wizard.html, Шаг 5, под предпросмотром): своя жёлтая
  карточка — селекторы Тип/Ориентация/Цвета + чекбоксы показателей/периодов + живое превью +
  кнопка прикрепления. Убрана из общего предпросмотра + старая кнопка `wz5-attach-eff`.
- **Заключение → СТРУКТУРИРОВАННЫЕ абзацы** (`effectiveness_verdict_parts` = [{lead,body}], parity
  JS `vparts` + Python + .tex `\BLOCK{ for vp in ... }`): «Фактический результат» (всего газа за
  период = `ad.flow_cumulative`, рост среднесуточного R−B2, доп. добыча) / «Переходные режимы»
  (R занижен) / «Оптимальное окно» (R★ = окно НАИЛУЧШЕЙ ФАКТИЧЕСКОЙ работы в ходе адаптации —
  НЕ «оптимистический сценарий»/прогноз!).
- **Анти-слияние 3 графиков:** per-metric карточка-акцент в `_buildAdaptationEffectivenessHtml`
  (Q=индиго⛽, ΔP=бирюза📉, простои=роза⏱) + plot_bgcolor-tint по suffix.

### 7.3. Кнопка «Удалить все блоки»
`adaptation_wizard.html` — кнопка `wz5-delete-all-btn` в шапке панели Шага 5 + обработчик в
`wz5LoadAttachedBlocks` (видна при наличии блоков, confirm с количеством, удаляет ТОЛЬКО
показанные блоки главы «Адаптация» — изоляция глав). Только удаление по одному в API
(`DELETE /api/customer-daily/blocks/{id}`) — bulk делается циклом на фронте.

### 7.4. Пакет визуальных правок PDF
- **`plotly_png_service.py` relayout** — новые классы: `-pie` → 520×520 (донат квадрат, крупнее),
  `scc-*-chart-dev` → 860×580 (отклонение уже+выше). В `_attached_blocks.tex`: pie
  `width=0.58\textwidth`, dev `width=0.62\textwidth`.
- **Таблица cmp_rich** (`_attached_blocks.tex` §3): колонка R★ жёлтая `>{\columncolor[HTML]{fef9e7}}r`.
- **Интро ПЕРЕД спектром** (.tex pressure_spectrum) — цель раздела (стабильность), научный стиль.
- **Легенда «Точки переломов»** (.tex cp_bullets + HTML changepoints): расшифровка «только в Q
  общем/рабочем».
- **Сегменты — новый тоггл `detailed`**: разделил «Описание (кратко)» (`descriptions`) и
  «Развёрнутый анализ (подробно)» (`detailed`) — дублировались. Добавлен в
  `constants/segment_parts.py` `SEGMENT_ANALYSIS_RENDER_PARTS` + PART_LABELS (customer_daily.html +
  chapter_render.js) + .tex отдельный гейт. Default ON. ⚠️ HTML рендерит одну секцию — тоггл
  влияет в основном на PDF (parity-зазор, можно доработать).
- **★ в LaTeX**: `_tex_escape` (daily_report_service.py) — `★ → $\star$` (рендерится «R⋆»,
  раньше «R□»). Глифа нет в основном шрифте.

### 7.5. Открытые / следующее
- Граф устарел (8 .py) — обновить `/graphify` перед опорой на него.
- Parity-зазор сегментного `detailed` в HTML (см. 7.4).
- Применить lollipop-логику/стиль выводов к остальным главам; собрать ПОЛНЫЙ отчёт со всеми главами.
- Доводка цвета шапки секций таблицы точь-в-точь как HTML (если попросят).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
