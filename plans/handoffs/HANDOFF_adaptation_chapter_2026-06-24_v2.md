# HANDOFF — Глава «Адаптация»: чистка качества графиков/таблиц/пояснений (2026-06-24, v2)

Продолжение `HANDOFF_adaptation_chapter_2026-06-24.md`. Скв. проверки: **№128 = well_id 17**.
Период: наблюдение 2026-02-02…17, адаптация 2026-02-17…27.

## ГЛАВНЫЕ ПРАВИЛА (не нарушать)
1. **Deliverable = редактируемый `.tex` + PDF** из LaTeX-генератора (НЕ HTML→PDF).
2. **Парность HTML↔PDF.** Источник истины — `backend/static/js/chapter_render.js::renderChapter`.
   Графики PDF = PNG тех же Plotly (`plotly_png_service.render_chart_pngs`, headless снимает
   каждый `.js-plotly-plot` по id). Меняешь график/таблицу/текст — правь И HTML, И `.tex`.
3. **Это правки ПАРАМЕТРОВ в существующем коде.** Не переписывать, не «исследовать» подолгу.
   Ширина таблицы — один параметр (`tabular*{\textwidth}{@{\extracolsep{\fill}}…}` /
   `tabularx{\textwidth}`). Ширина рисунка — `\includegraphics[width=…]`. Контейнер графика
   в HTML задаёт аспект PNG (узкий контейнер → размытый апскейл в PDF).
4. Снапшот блока иммутабелен. Реальные данные блока появляются только при ПЕРЕСОЗДАНИИ в мастере.
5. Сервер: `uvicorn backend.app:app --reload --reload-dir backend --reload-exclude '*.tex'
   --reload-exclude '*.html'`. `.tex`/`.js` читаются свежими на каждый запрос (reload не нужен).
   ВАЖНО: после правок `.py` — ДОЖДАТЬСЯ перезапуска (race: первый запрос может попасть в старый
   воркер). При сомнении — `pkill -f "uvicorn backend.app"` и поднять заново.
6. Сборка превью главы:
   ```
   curl -s -o /tmp/w.pdf -w "%{http_code}" -X POST http://127.0.0.1:8000/api/adaptation-report/preview-pdf \
     -H 'Content-Type: application/json' \
     -d '{"well_id":17,"obs_from":"2026-02-02T00:00:00","obs_to":"2026-02-17T00:00:00","adapt_from":"2026-02-17T00:00:00","adapt_to":"2026-02-27T00:00:00","only_chapter":"adaptation","optimal_mode":"auto","optimal_window_days":3}'
   ```
   Проверка: HTTP 200; `pdftotext -layout … | grep -c "�"` ⇒ 0 (нет .notdef-квадратов);
   Read PDF постранично и сверить с HTML.

## СДЕЛАНО в этой сессии (всё проверено на скв.128, PDF 200, 0 missing-glyph)

### Задача 9 (реагенты в .tex) — ✅
- Описание метода ИРВ перед таблицей Score; таблица периодичности (mean/median/min/max/σ/CV +
  режим) + полный список интервалов; ступенчатая диаграмма интервалов (PNG `irv-{id}-intervals`).
- Python-расчёт периодичности в `adaptation_report_service.py::_format_adaptation_block`
  (ветка `reagent_irv_summary`, поле `ab.periodicity`).

### Задача 10 (блок `adaptation_effectiveness` = «Оценка эффективности») — ✅
Блок НЕ рендерился в PDF — **две причины (обе исправлены):**
1. `adaptation_effectiveness` отсутствовал в ДВУХ фильтрах kind'ов в
   `adaptation_report_service.py` (~стр. 3401 и ~3845) → блок отбрасывался до форматтера. Добавлен.
2. Роутерный `_maybe_format_adapt_block` (`routers/adaptation_report.py` ~1245) считает блок
   «уже отформатированным» по наличию `intro_text`/`has_data`. Ветка форматтера их не ставила →
   блок ПЕРЕформатировался без `data_snapshot` → пусто. Добавлен `has_data` в ветку.
- Новый форматтер ветки `adaptation_effectiveness` — зеркало JS `_buildAdaptationEffectivenessHtml`
  (пороги `EFF_DQ_GOOD=3`/`EFF_DQ_MIN=1` — МОДУЛЬНЫЕ константы стр.6077-78, НЕ переобъявлять
  локально, иначе ломается period-блок: `EFF_DQ_GOOD` станет local во всей функции).
- Поля: `eff_lines_b2`, `eff_lines_b1`, `effectiveness_verdict`, `effectiveness_recommendations`,
  `has_effectiveness`, `has_data`.
- Убраны дубль-«Выводы (оценка эффективности)» из period-блока `.tex` (парность: HTML их не
  показывает).

### Косметика/качество (последний раунд) — ✅
- **3 графика «Оценка эффективности»**: каждый на отдельной строке, на всю ширину, с заголовком
  (1. Дебит Q / 2. Перепад ΔP / 3. Нерабочее время). HTML-контейнеры сделаны landscape (stacked,
  не grid 3 колонки) → PNG широкие. `.tex` ветка `adaptation_effectiveness` + JS
  `_buildAdaptationEffectivenessHtml` + `_renderEffectivenessChart` (шрифты 13, `width:0.55`,
  `bargap:0.4`, `tickangle:0`).
- **Score-график (Эффективность вбросов)**: контейнер `irv-{id}-score` сделан full-width
  (был в 2-кол. grid → узкий PNG → размытый апскейл). Легенда опущена (`y −0.32`), не наезжает.
- **Диаграмма интервалов**: добавлена ЛЕГЕНДА реагентов (точки разбиты на per-reagent traces).
- **Score-методика**: блок «Как считается Score» (7 метрик+веса, формула, пороги 70/45) в `.tex`
  (tcolorbox под таблицей реагентов) + HTML. Источник: `reagent_effectiveness_service.py` (док-блок
  ~стр.542, `_SCORE_WEIGHTS` ~стр.609).
- **Статус ✓** в таблице ИРВ: легенда «✓ — ИРВ валиден (вошёл в Score), иначе причина исключения».
  PDF+HTML. (`✓` в PDF = `\textcolor{green!55!black}{$\checkmark$}`, пакет `amssymb` подключён.)
- **Сопоставление LoRa/УзКорГаз** (sensor_customer_comparison) в главе адаптации: добавлены 2
  графика (`scc-{id}-chart-q`, `scc-{id}-chart-dp`) + таблица full-width (была без `extracolsep`).
- **Все таблицы — full-width**: `.tex` уже tabularx{\textwidth}; в
  `observation_chapter_renderer.py` 8 Python-таблиц → `tabular*{\textwidth}{@{\extracolsep{\fill}}…}`.
- Убраны emoji-квадраты в PDF: `⭐`, `🎯`, `⏱` (нет глифа в шрифте); `R★`-литерал → `R$^\star$`.

## ОСТАЛОСЬ / ОТКРЫТО

### T6 — Порядок разделов при перестановке плиток (НУЖЕН РЕПРО)
- Рендер УЖЕ сортирует по `sort_order` (`customer_daily_service.get_blocks_for_report`:
  `ORDER BY sort_order, created_at`); `.tex` §4.7 рендерит `%% for ab in adaptation_blocks` в этом
  порядке. Drag-reorder в `adaptation_wizard.html` (~стр.10682) подключён к
  `PATCH /api/customer-daily/blocks/reorder` (`reorder_blocks` присваивает 0,1,2…).
- У скв.128 `sort_order` рваные: блок 579 (adaptation sensor)=18, остальные адаптационные=905–909
  → 579 «прилипает» вверх. **Гипотеза:** reorder из мастера шлёт НЕ все id главы (подмножество),
  либо коллизия sort_order между главами (у разных глав одинаковые 0,1,2…).
- **ЧТО НУЖНО от пользователя:** какой блок куда должен встать (конкретно). Тогда чинить точечно —
  скорее всего: reorder должен переназначать sort_order по ВСЕМ блокам скважины в едином диапазоне,
  либо нормализовать sort_order при сборке главы.

### По желанию (НЕ начато)
- E из v1: лёгкая сегментация общего тренда в period-блоке (2–3 участка) — метод согласовать.

## КЛЮЧЕВЫЕ ФАЙЛЫ
- `backend/templates/latex/adaptation_report.tex` — шаблон PDF (Jinja: `\BLOCK{}` стейтменты,
  `\VAR{}` переменные, `%%` line-statement, `%#` line-comment).
  ⚠️ **ГОТЧА:** `%#`-комментарий МЕЖДУ `\kmTile`/инлайн-элементами оставляет ПУСТУЮ строку (`\par`)
  из-за `trim_blocks` Jinja → ломает раскладку (плитки уходят на разные строки). Между плитками —
  только обычный `%` или ничего.
- `backend/static/js/chapter_render.js` — единый рендер HTML (`renderChapter`) + Plotly-конфиги
  (`_buildReagentIrvSummaryHtml`, `_renderReagentIrvCharts`, `_buildAdaptationEffectivenessHtml`,
  `_renderEffectivenessChart`).
- `backend/services/adaptation_report_service.py` — `_format_adaptation_block` (ветки kind),
  фильтры kind'ов (~3401, ~3845), модульные `EFF_DQ_*` (~6077).
- `backend/routers/adaptation_report.py` — preview-pdf, `_maybe_format_adapt_block` (~1245),
  `render_chart_pngs(..., scale=3)` (~1073).
- `backend/services/plotly_png_service.py` — `ADAPTATION_KINDS` (вкл. adaptation_effectiveness),
  headless-снимок PNG.
- `backend/services/observation_chapter_renderer.py` — Python latex для observation/segment_*.

## РИСКИ
- git репозиторий ПОВРЕЖДЁН (см. v1) — НЕ делать checkout/reset/stash.
- Бэкапы `.tex`: `adaptation_report.tex.bak_task9_*`, `.bak_charts_*`; renderer:
  `observation_chapter_renderer.py.bak_tables_*`.
- Дубли `.tex`: `adaptation_report.tex.new`, `.bak_2026-06-21` — удалить после стабилизации.
