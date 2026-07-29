# КАРТА + ПЛАН: раздел «Наблюдение» Отчёта Адаптация (2026-06-23)

**Режим:** AUDIT/SPEC (фиксация структуры, план — без правок кода).
**Точка восстановления:** `.restore_points/observation_2026-06-23/` (см. `RESTORE.md`).
**Снимок графа:** commit `eb103fc2` (устарел); карта ниже сверена по живому коду.

---

## 1. СТРУКТУРА (зафиксировано)

### 1.1 Где живёт
- UI: `backend/templates/adaptation_wizard.html`, Step 3 «Наблюдение» (строки ~4427–5119).
- JS: `observation_ui.js` (конструктор блоков), `observation_segment_widget.js`
  (сегменты), `chapter_render.js` (эталон рендера, `window.renderChapter`),
  `sensor_customer_comparison.js`, `chapter_preview.js`.
- Контракт данных: `RFC_observation_snapshot.md` — snapshot из 6 слоёв
  (`raw / metrics / quality / comparisons / diagnostics / flags`).
- Хранилище: таблица `customer_report_block` (JSONB `data_snapshot` + `params`),
  фильтр `params.source='observation'` или `params.chapter='observation'`.
- Видимость частей: `backend/constants/observation_parts.py` (parts default-on),
  зеркало в `observation_ui.js`.

### 1.2 Kind'ы блоков
| kind | смысл | API расчёта | сервис |
|---|---|---|---|
| `observation_baseline` | базовые метрики (B-точка) | `POST /api/observation/preview/baseline` | `observation_baseline_service.py` |
| `observation_period` | период vs baseline + vs заказчик (deltas, MAPE, diagnostics) | `POST /api/observation/preview/period` | `observation_period_service.py` |
| `observation_segment` | changepoints, сегменты, кластеры простоев | `POST /api/observation/preview/segment` | `observation_segment_service.py` |
| `observation_analysis` (legacy wz3obs_v1) | старый анализ периода (4 графика) | — | — |
| `segment_analysis` / `segment_comparison` | сегменты/сравнение из wizard'а | **`POST /api/customer-daily/...`** | customer_daily |
| `sensor_customer_comparison` | LoRa vs УзКорГаз | — | — |

Валидация/санитизация snapshot — `observation_snapshot_service.py`
(`load_and_validate_snapshot` → `SanitizedSnapshotResult`, вычисляет `block_status`).
Источник данных всех preview — `observation_data_service.load_observation_data()`
→ `flow_rate.compute_full_flow()` → `pressure_raw` (+ `well_daily` для overlay заказчика).

### 1.3 Роутер `backend/routers/observation.py` (подключён `app.py:162`)
9 эндпоинтов: `preview/{baseline,period,segment}`, `chapter-preview`,
CRUD `blocks` (GET list, GET one, POST, PUT, DELETE).
- POST автоматически проставляет `source='observation'`, `chapter='observation'`.
- PUT — whitelist (`parts`, `prefix_note`, `suffix_note`); остальное защищено.
- Read = строго из snapshot, без live-пересчёта.

### 1.4 Три пути рендера (КЛЮЧЕВОЕ)
```
A. HTML live-превью (wizard Step 3, прикреплённые блоки)
   chapter_render.js → window.renderChapter() → Plotly на клиенте
   _buildBlockHtml() + _renderObservationBlockCharts()  (строки ~1100–1927)

B. HTML server-превью  (/api/observation/chapter-preview)
   observation_chapter_renderer.py → render_observation_chapter()
   KIND_RENDERERS: render_baseline / render_period / render_segment /
   render_analysis / render_segment_analysis / render_segment_comparison
   PNG для PDF-ветки: observation_chart_renderer.py, segment_chart_renderer.py

C. PDF отчёта  (сборка)
   adaptation_report_service.py: цикл `for b in blocks` (~3689) раскладывает по
   observation_blocks / adaptation_blocks → форматтеры:
     _format_observation_block / _format_segment_analysis_for_observation /
     _format_segment_comparison_for_observation / _format_sensor_customer_comparison
   → шаблон adaptation_report.tex §3.4 (~1456) вставляет ob.latex_content
   → XeLaTeX → PDF
```

### 1.5 Сценарий выполнения (happy path)
1. Оператор в Step 3 задаёт период → `POST /preview/*` → live-расчёт snapshot.
2. Смотрит превью (путь A, Plotly) → жмёт «Сохранить» → `POST /blocks`
   (snapshot сохраняется as-is, без пересчёта).
3. Сборка отчёта (Step 7 / PDF) → путь C формирует LaTeX → XeLaTeX → PDF.

---

## 2. СЛАБЫЕ МЕСТА (сверено по коду)

| # | критич. | проблема | факт в коде |
|---|---|---|---|
| 1 | 🔴 | **RFC-блоки выпадают из PDF.** `observation_baseline/period/segment` не имеют ветки в цикле сборки PDF и отсутствуют в `.tex` → молча не попадают в отчёт. В PDF доходят только legacy (`observation_analysis`, `segment_analysis`, `segment_comparison`, `sensor_customer_comparison`). | `adaptation_report_service.py:3689…3862` (нет elif для RFC-kind); grep по `.tex` — 0 совпадений |
| 2 | 🔴 | **Мёртвый LaTeX-путь.** `_build_observation_chapter_latex()` → `render_observation_chapter_latex` считается, кладётся в context `observation_chapter_latex`, но шаблон его НЕ использует. Весь LaTeX-выход 102KB-рендерера выброшен. | service:6263/6439; tex:2758 «рендерится через observation_blocks в §3.4» |
| 3 | 🟠 | **Три источника истины** (A/B/C) вместо одного — нарушение PARITY-инварианта CLAUDE.md. Любая правка контента требует синхрона трёх мест → дрейф. | §1.4 |
| 4 | 🟠 | **Раздвоённый API.** Сегментный анализ сохраняется через `/api/customer-daily/...` (kind `segment_analysis`), остальное — через `/api/observation/...`. Два неймспейса в одной главе. | `observation_segment_widget.js` vs `observation_ui.js` |
| 5 | 🟡 | **Документация врёт.** `_TODELETE_observation_stack.md` объявляет весь стек под удаление, но он подключён и активно правится. | `app.py:162` + git status |
| 6 | 🟡 | **`segment_comparison` в PDF без графика** (overlay рисуется только в HTML) — разрыв паритета. | `_format_segment_comparison_for_observation` (0 PNG) |
| 0 | 🔴 | **Git-репозиторий повреждён** — отсутствует blob для `adaptation_wizard.html`, битый cache-tree. `git diff/checkout` не работают. Файлы на диске целы. | `git fsck`: missing blob 672fae72…, missing tree 98f5142… |

---

## 3. ПЛАН УСТРАНЕНИЯ (предлагаемый; запускать по согласованию, через Router)

> Принцип: один источник истины для контента, паритет HTML↔PDF, малые шаги
> с компиляцией PDF после каждого. Перед каждым шагом — бэкап .tex.

### Шаг 0 — починить git (вне основной задачи, по согласованию) — AUDIT→RecoveryEngineer
- Цель: вернуть рабочий `git diff/commit/checkout`, чтобы дальше точкой
  восстановления был git, а не tarball.
- Действие (после явного согласия): `git add backend/templates/adaptation_wizard.html`
  (создаст недостающий blob из рабочего файла), затем `git read-tree --reset HEAD`
  / пересборка index; проверить `git fsck` и `git status`.
- verify: `git diff HEAD` отрабатывает без `fatal: unable to read`.

### Шаг 1 — решить целевую архитектуру (SPEC, Analyst) — БЛОКИРУЮЩИЙ
Выбрать ОДИН источник истины. Два варианта:
- **(1A) Канон через `observation_chapter_renderer.py`**: подключить его LaTeX-выход
  (`observation_chapter_latex`) в `.tex` вместо/рядом с §3.4, перевести HTML-превью
  (путь A) на те же данные. Плюс: RFC-блоки сразу в PDF. Минус: надо выверить
  параллельность с chapter_render.js.
- **(1B) Канон через `chapter_render.js` + Plotly→PNG**: PDF берёт те же Plotly-графики,
  растеризованные `plotly_png_service.py` (как уже сделано для главы Адаптация).
  Плюс: пиксельный паритет графиков. Минус: больше работы по таблицам/тексту.
- verify: зафиксированное решение в этом файле + согласие владельца.

### Шаг 2 — RFC-блоки в PDF (IMPLEMENT, APIEngineer + DocumentEngineer)
Главный баг #1+#2. В зависимости от Шага 1:
- добавить ветки для `observation_baseline/period/segment` в цикл сборки PDF
  ИЛИ подключить `observation_chapter_latex` в шаблон;
- удалить мёртвый путь (одно из двух должно остаться, не оба).
- verify: собрать PDF скв.128 с сохранёнными RFC-блоками → блоки видны в PDF,
  сверить порисуночно/потаблично с HTML-превью (PARITY).

### Шаг 3 — унифицировать API сегментов (IMPLEMENT, APIEngineer) — опц.
Свести сегментный анализ главы Наблюдение к `/api/observation/*` (или явно
задокументировать, почему через customer-daily). Снять баг #4.
- verify: создание/чтение сегмент-блока идёт одним неймспейсом; e2e в wizard.

### Шаг 4 — `segment_comparison` график в PDF (IMPLEMENT, DocumentEngineer) — опц.
Добавить overlay-PNG в `_format_segment_comparison_for_observation`. Снять баг #6.
- verify: PDF содержит тот же overlay, что HTML.

### Шаг 5 — почистить документацию (AUDIT)
Обновить/удалить `_TODELETE_observation_stack.md` (баг #5), отметить, что стек живой.
- verify: нет противоречий между записками и кодом.

---

## 4. ОТКРЫТЫЕ ВОПРОСЫ К ВЛАДЕЛЬЦУ
1. Что именно ты видишь как «недоработку» — это симптом #1 (блок есть в HTML,
   нет в PDF) или другое? Уточни конкретный сценарий.
2. Целевая архитектура Шага 1: 1A (канон LaTeX-рендерер) или 1B (канон Plotly→PNG)?
3. Чинить git (Шаг 0) сейчас или отложить?

---

## 5. ПАРИТЕТ ГРАФИКОВ: Адаптация vs Наблюдение (сверено по коду 2026-06-23)

### 5.1 Как Адаптация добилась паритета (эталон)
PDF берёт ТЕ ЖЕ Plotly-графики, что HTML, через headless-снимок — не рисует заново.

Поток (роутер `adaptation_report.py:1042-1056`):
1. `plotly_png_service.render_chart_pngs(payload, dir, chapter="adaptation")`
   (`plotly_png_service.py:102`) — Playwright (Chromium) грузит ту же
   `chapter_render.js` + `window.renderChapter(blocks)`, что и фронт.
2. Снимает скриншот КАЖДОГО `.js-plotly-plot` по его `id` → `chart_<id>.png`,
   автокроп (`_autocrop`). `device_scale_factor=2` → **растровый PNG ×2, НЕ вектор**
   (kaleido/SVG не используется).
3. Возвращает `{chart_id: png_path}` → `data["plotly_charts"]` → контекст шаблона
   (`adaptation_report.py:1249`).

Подстановка в `.tex` (паттерн «Plotly или matplotlib-фолбэк», `adaptation_report.tex:1776-1816`):
```latex
\BLOCK{ set k_pres = 'adapt-' ~ ab.block_id ~ '-pres' }   % id = Plotly-див из chapter_render.js
\BLOCK{ if plotly_charts.get(k_pres) }
   \includegraphics{\VAR{plotly_charts[k_pres]}}            % ← скриншот Plotly (паритет)
\BLOCK{ elif ab.chart_pressures }
   \includegraphics{\VAR{ab.chart_pressures}}              % ← matplotlib-фолбэк
\BLOCK{ endif }
```
Покрыто: `adapt-{id}-pres/-dp/-flow`, сегмент `segprev-{id}-qchart`,
реагенты `-eff/-pie/-score` (строки 1781-2232).

### 5.2 Как сейчас в Наблюдении (расхождение)
Графики рисуются ЗАНОВО в matplotlib:
- `observation_chart_renderer.py` + `segment_chart_renderer.py` → `fig.savefig(...png)`;
- пути → `ob.chart_pressures/chart_dp/chart_flow` либо `ob.latex_content`;
- шаблон §3.4 (`adaptation_report.tex:1554-1582`) вставляет ТОЛЬКО эти matplotlib-PNG.
- **Ни одного `plotly_charts.get(...)`** в секции Наблюдения нет.

Два барьера:
1. `render_chart_pngs` по умолчанию рендерит только `ADAPTATION_KINDS`
   (`plotly_png_service.py:39-45`) — observation-видов там нет.
2. Вызов в роутере жёстко `chapter=(only_chapter or "adaptation")` — при полной
   сборке = "adaptation", и блоки с `params.chapter='observation'` отфильтровываются
   (фильтр в `_HTML_TMPL`: `kind∈KINDS && (!CH || !ch || ch===CH)`).

Сравнение:
| | Адаптация | Наблюдение |
|---|---|---|
| Источник PDF-графика | тот же Plotly → screenshot | отдельный matplotlib |
| Паритет с HTML | да | **нет** |
| Формат | PNG ×2 (растр) | PNG matplotlib (dpi=150) |

### 5.3 ТЗ: привести Наблюдение к Plotly→PNG паритету (IMPLEMENT)
Лид: APIEngineer (роутер/сервис) + DocumentEngineer (.tex). Малые шаги, после
каждого — компиляция PDF скв.128 и порисуночная сверка с HTML.

**Шаг A. Расширить охват kinds в headless-рендере.**
- В `plotly_png_service.py` добавить `OBSERVATION_KINDS = [observation_baseline,
  observation_period, observation_segment, observation_analysis, segment_analysis,
  segment_comparison, sensor_customer_comparison]` (segment_* уже могут быть в
  adaptation-наборе — дедуп по block_id через разные id графиков).
- verify: CLI `python -m backend.services.plotly_png_service --well 17 --out /tmp/o
  --chapter observation` возвращает непустой `{chart_id: png}` для observation-блоков.

**Шаг B. Вызвать рендер для главы Наблюдение при сборке.**
- В `adaptation_report.py:1047` обеспечить, чтобы при ПОЛНОЙ сборке снимались и
  observation, и adaptation. Варианты: (1) вызвать `render_chart_pngs` с
  `kinds=ADAPTATION_KINDS+OBSERVATION_KINDS, chapter=None` (фильтр по главе
  отключается, блоки различаются по block_id) — проще; (2) два вызова с разными
  chapter и слить словари. При `only_chapter` — снимать только нужную главу.
- verify: в `data["plotly_charts"]` присутствуют ключи observation-блоков.

**Шаг C. Добавить lookup в `.tex` §3.4 (паттерн как в Адаптации).**
- Для каждого observation-блока в §3.4 перед matplotlib-вставкой добавить
  `\BLOCK{ if plotly_charts.get(k) } ... \BLOCK{ elif ob.chart_* } ... \endif`.
- Ключи `k` ДОЛЖНЫ точно совпадать с id Plotly-дивов из `chapter_render.js`:
  - observation_analysis: `prev-{bid}-obs-pres / -obs-dp / -obs-q / -obs-util`
  - observation_baseline: `prev-{bid}-obs-metrics`
  - observation_period:   `prev-{bid}-obs-ts`, `prev-{bid}-obs-cmp`
  - observation_segment:  `prev-{bid}-obs-seg`
  - segment_analysis (chapter=observation): сверить — вероятно `segprev-{bid}-qchart`
- ⚠️ ПЕРЕД правкой подтвердить точные id чтением `chapter_render.js`
  (`_buildBlockHtml`/`_renderObservationBlockCharts`, строки ~1100-1927) — id
  выше из разведки, не из прямого чтения id-строк.
- matplotlib остаётся ФОЛБЭКОМ (не удалять).
- verify: PDF скв.128 — графики Наблюдения визуально = HTML (Plotly), не matplotlib.

**Шаг D (следствие). RFC-блоки в PDF.**
- Если выбран этот путь — он одновременно требует, чтобы RFC-kinds
  (`observation_baseline/period/segment`) загружались в `observation_blocks`
  (сейчас в цикле `adaptation_report_service.py:3689…` для них нет ветки — баг #1).
  Добавить ветку + соответствующий вывод метрик/таблиц в §3.4.
- verify: сохранённый `observation_period`-блок виден в PDF с таблицей и Plotly-графиком.

**Не входит в ТЗ:** переписывание matplotlib-рендереров (остаются фолбэком),
правки HTML-пути A (chapter_render.js — он и так эталон).
