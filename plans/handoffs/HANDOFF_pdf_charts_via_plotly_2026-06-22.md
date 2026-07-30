# ⭐ ФИНАЛЬНОЕ РЕШЕНИЕ (2026-06-22, утверждено пользователем)

Deliverable = **.tex + PDF** (инженер потом сам правит .tex в TeXStudio и
перекомпилирует — это вне нашей зоны). Значит вариант «печать из HTML» (A)
НЕ подходит — нужен полноценный редактируемый LaTeX-исходник.

**Выбран путь: достроить LaTeX-генератор до ПОЛНОТЫ.** Один источник данных —
снапшот блока. LaTeX-форматтер обязан читать снапшот ЦЕЛИКОМ (те же поля, что
читает `chapter_render.js` для HTML) и выдавать .tex, по СОДЕРЖАНИЮ равный HTML.

ВАЖНО — данные уже полные в снапшоте (проверено на reagent_irv_summary, well 17):
`scores` (2 реагента × 11 полей), `irv_results` (16 вбросов), `best_reagent`,
`injections_total`, `merged_injections`. HTML читает всё это; LaTeX-форматтер
сейчас берёт ~4 поля. Задача — заставить LaTeX читать ВСЁ (НЕ добавить данные,
а перестать терять при чтении).

Объём работ = «ЧЕК-ЛИСТ ПАРНОСТИ» ниже (это и есть acceptance).
Плюс: графики — скриншоты Plotly (движок `plotly_png_service.py` готов).
Плюс: ОБЯЗАТЕЛЬНО добавить тест парности `tools/parity_check.py`
(сравнивает таблицы/колонки/строки/плитки/абзацы HTML vs PDF, печатает diff) —
прогон на well 17 должен показать 0 расхождений.

Контроль: Cowork-сессия сверяет собранный PDF с HTML по чек-листу.

---

# HANDOFF: графики PDF из Plotly (PDF = HTML по графикам)

Дата: 2026-06-22. Автор: Cowork-сессия. Исполнитель: Claude Code (CC).
Контроль результата: Cowork (сверка собранного PDF с HTML).

## ЦЕЛЬ
Графики в PDF (LaTeX) должны быть ТЕМИ ЖЕ, что в HTML-главе Адаптация —
идентичными по построению. Документ остаётся **LaTeX (редактируемый вручную)**;
графики — это PNG-скриншоты тех же Plotly-графиков, что рисует HTML.

Решение пользователя по объёму: **ВСЕ графики через Plotly** (не matplotlib).

Требования пользователя (жёсткие):
- PNG генерируются ЗАНОВО при каждой сборке, во временную папку, и НЕ хранятся
  (пользователь пересобирает документ сотни раз — дублей быть не должно).
- Никаких сырых dict/JSON в отчёте.
- Соблюсти инвариант изоляции глав: глава Адаптация рендерит только свои блоки.

## ЧТО УЖЕ СДЕЛАНО (НЕ переделывать)
1. Движок `backend/services/plotly_png_service.py` — ГОТОВ и протестирован.
   - `render_chart_pngs(blocks_payload: dict, out_dir, chapter="adaptation",
      kinds=None, scale=2, timeout_ms=20000) -> {chart_id: png_path}`.
   - CLI: `python -m backend.services.plotly_png_service --well 17 --out DIR
      --chapter adaptation --base-url http://127.0.0.1:8000` → печатает JSON.
   - Внутри: копирует локальный Plotly + chapter_render.js в out_dir, вшивает
     блоки, зовёт `window.renderChapter(...)`, headless Chromium (Playwright),
     снимает каждый `.js-plotly-plot` по id, autocrop белых полей.
   - Plotly закэширован локально: `backend/static/vendor/plotly-2.32.0.min.js`.
   - Проверено на скв.17: вернул 7 PNG (см. карту id ниже), включая реагентные.
2. Раздел «Выводы / оценка эффективности» (отдельная задача) уже в
   `adaptation_report_service.py` + `adaptation_report.tex`, скомпилирован.

## КАРТА id графиков → что это (из renderChapter)
- `adapt-{block_id}-pres`   — Давления (P устье/P линия)         [Рис HTML 4.1]
- `adapt-{block_id}-dp`     — Перепад ΔP                          [Рис HTML 4.2]
- `adapt-{block_id}-flow`   — Дебит Q                             [Рис HTML 4.3]
- `irv-{block_id}-pie`      — Реагенты: круговая ИРВ   ← В PDF СЕЙЧАС НЕТ
- `irv-{block_id}-score`    — Реагенты: Score по вбросам ← В PDF СЕЙЧАС НЕТ
- `segprev-{block_id}-qchart` — Сегментный анализ Q (переломы/тренды)
  где block_id — id строки customer_report_block (есть в data как `block_id`).

## ШАГИ ВНЕДРЕНИЯ (лёгкая схема — один маппинг, без правки форматтеров)

### Шаг 1. Сформировать маппинг при сборке
Файл `backend/routers/adaptation_report.py`, функция `_build_pdf_response`
(≈ строки 975–1055). Временная папка уже есть: `chapter2_dir`
(`tempfile.TemporaryDirectory(prefix="adapt_ch2_")`, чистится в finally).

После успешного `collect_report_data(...)` (есть `data`), ДО вызова
`_finalize_pdf_response(...)`, добавить (с фолбэком, чтобы сборка не падала):

```python
if with_charts:
    try:
        from backend.services import plotly_png_service as _pps
        # блоки берём из БД тем же путём, что и API /blocks (без self-HTTP):
        from backend.routers.customer_daily import _list_blocks_payload  # см. шаг 1a
        payload = _list_blocks_payload(db, well_id)          # {"blocks":[...]}
        mapping = _pps.render_chart_pngs(
            payload, str(chapter2_dir),
            chapter=(only_chapter or "adaptation"),
        )
        data["plotly_charts"] = mapping        # {chart_id: abs_png_path}
    except Exception:
        log.exception("plotly charts render failed; matplotlib fallback")
        data["plotly_charts"] = {}
```

### Шаг 1a. Получить payload блоков БЕЗ self-HTTP
В `customer_daily.py` рядом с `api_list_blocks` (стр. 565) вынести/переиспользовать
функцию, отдающую тот же словарь, что и эндпоинт `/api/customer-daily/blocks`
(массив блоков с полями id, kind, params, data_snapshot, in_report, ...),
включая `enrich_block_descriptions`. Назвать `_list_blocks_payload(db, well_id)
-> {"blocks": [...]}`. Если проще — оставить fetch по HTTP localhost, НО self-HTTP
из sync-обработчика рискован; предпочесть прямой вызов сервиса.
Формат payload: `render_chart_pngs` принимает `{"blocks":[...]}` ИЛИ `{"items":[...]}`.

### Шаг 2. Пробросить маппинг в контекст шаблона
В `_finalize_pdf_response` (стр. ≈1054+) найти, где собирается `ctx`/контекст для
`template.render(...)`, и добавить:

```python
ctx["plotly_charts"] = data.get("plotly_charts") or {}
```

(если контекст — это сам `data` или dict из него, убедиться, что ключ доходит до
шаблона; имя переменной в шаблоне — `plotly_charts`).

### Шаг 3. LaTeX: брать графики из plotly_charts по block_id
Файл `backend/templates/latex/adaptation_report.tex`.

Для удобства добавить в преамбулу макрос с фолбэком:
```latex
% #1 = ключ plotly_charts, #2 = опции includegraphics
\newcommand{\plotchart}[2]{\includegraphics[#2]{#1}}
```

В цикле блоков адаптации (`%% for ab in adaptation_blocks`, kind ==
'adaptation_period_analysis') графики P/ΔP/Q заменить на:
```latex
\BLOCK{ set k_pres = 'adapt-' ~ ab.block_id ~ '-pres' }
\BLOCK{ if plotly_charts.get(k_pres) }
\begin{figure}[H]\centering
\includegraphics[width=\textwidth]{\VAR{ plotly_charts[k_pres] }}
\caption*{...4.x.1 Динамика устьевого и линейного давления...}
\end{figure}
\BLOCK{ else }  <старый matplotlib includegraphics>  \BLOCK{ endif }
```
Аналогично `-dp`, `-flow`, и сегмент `segprev-{block_id}-qchart`.

Блок реагентов (kind == 'reagent_irv_summary', разд. 4.7.3) — ДОБАВИТЬ два
рисунка (сейчас их нет):
```latex
\BLOCK{ set k_pie = 'irv-' ~ ab.block_id ~ '-pie' }
\BLOCK{ if plotly_charts.get(k_pie) }
\begin{figure}[H]\centering\includegraphics[width=0.6\textwidth]{\VAR{ plotly_charts[k_pie] }}
\caption*{Рис. ... Круговая диаграмма ИРВ по реагентам.}\end{figure}\BLOCK{ endif }
\BLOCK{ set k_sc = 'irv-' ~ ab.block_id ~ '-score' }
\BLOCK{ if plotly_charts.get(k_sc) }
\begin{figure}[H]\centering\includegraphics[width=\textwidth]{\VAR{ plotly_charts[k_sc] }}
\caption*{Рис. ... Score эффективности по вбросам.}\end{figure}\BLOCK{ endif }
```

ВАЖНО по дублям/уровню главы:
- Убрать дублирующий сегментный график (сейчас он печатается дважды: 4.1.4 и
  4.7.5.1) — оставить один.
- Графики уровня главы 4.1–4.2 (matplotlib `pressure_chart_path`/`dp_`/`flow_`/
  `combined_`) — в HTML их нет. По решению «все через Plotly» эти отдельные
  matplotlib-графики УБРАТЬ из LaTeX (или заменить на те же Plotly из блока).
  Согласовать визуально на сверке.

### Шаг 4. Пути к PNG для xelatex
PNG лежат в `chapter2_dir` (абсолютный путь). `render_chart_pngs` возвращает
абсолютные пути — `\includegraphics{<абсолютный путь>}` работает. Если xelatex
ругается на пробелы/спецсимволы в пути temp — использовать `\graphicspath{{<dir>/}}`
и подставлять только имя файла, либо обернуть путь в `\detokenize`.

## ЭДЖ-КЕЙСЫ
- Блок `adaptation_comparison` (4.7.4 «Сравнение участков») НЕ имеет Plotly-id в
  renderChapter (в HTML этого графика нет, он только matplotlib в PDF). Решение:
  оставить его matplotlib как есть (фолбэк), либо согласовать удаление. НЕ ломать.
- `optimal_window` (4.7.2) — без графика, только таблица; не трогать.
- segment_analysis: id вида `segprev-{block_id}-qchart`. Блоков segment_analysis
  может быть несколько; фильтр по `params.chapter == 'adaptation'` уже в движке.
- Если `plotly_charts` пуст (движок упал) — везде срабатывает фолбэк на старые
  графики, PDF собирается как раньше. Это обязательное поведение.

## ПРОИЗВОДИТЕЛЬНОСТЬ
Пользователь пересобирает сотни раз. Запуск Chromium ~1.5–3 с на сборку.
Допустимо. Возможная оптимизация (по желанию, НЕ обязательно): держать браузер
«тёплым» / переиспользовать; или рендерить charts только при финальной сборке,
а в быстром превью — пропускать. Сейчас приоритет — корректность.

## ПРОВЕРКА (обязательно перед сдачей)
1. `python -m py_compile` изменённых .py.
2. Поднять сервер (uvicorn backend.app:app, порт 8000) — уже идёт с --reload.
3. Собрать главу Адаптация для скв.17 (валидна):
   ```
   curl -s -o /tmp/w17.pdf -X POST http://127.0.0.1:8000/api/adaptation-report/preview-pdf \
     -H 'Content-Type: application/json' \
     -d '{"well_id":17,"obs_from":"2026-02-02T15:42:00","obs_to":"2026-02-18T05:20:19",
          "adapt_from":"2026-02-18T05:20:19","adapt_to":"2026-02-25T17:03:08",
          "only_chapter":"adaptation","optimal_mode":"auto","optimal_window_days":3}'
   ```
   Ждать HTTP 200 и валидный PDF (`file /tmp/w17.pdf`).
4. Сверить с HTML-главой (эталон — то, что показывает приложение):
   набор рисунков в PDF должен совпасть со списком id из движка:
   pres, dp, flow, irv-pie, irv-score, segprev-qchart. Реагентные pie/Score
   ДОЛЖНЫ появиться. Сегментный — один раз. Сырых dict — нет.
5. Никаких ошибок изоляции глав: компилируется только глава Адаптация.

## КОНТРОЛЬ COWORK
После сборки прислать получившийся PDF в Cowork-сессию — там сверю порисуночно
с HTML (`chapter_adaptation-*.html`) и отмечу расхождения. НЕ закрывать задачу,
пока списки рисунков HTML и PDF не совпадут.

## ССЫЛКИ НА КОД
- Движок: `backend/services/plotly_png_service.py` (готов).
- Локальный Plotly: `backend/static/vendor/plotly-2.32.0.min.js`.
- Рендер HTML (источник истины): `backend/static/js/chapter_render.js`
  → `window.renderChapter(blocks, cfg)` (стр. 3414).
- Как фронт берёт блоки и зовёт renderChapter: `chapter_preview.js` (стр. ~146–175).
- Сборка PDF: `_build_pdf_response` / `_finalize_pdf_response` в
  `backend/routers/adaptation_report.py` (≈975–1240).
- Список adaptation_blocks (поле block_id): `adaptation_report_service.py`
  (≈3325–3490 и 3678+).
- Текущие matplotlib-графики: `adaptation_report_service.py` стр. 763–888,
  1385–1553 (_render_stage_*).
- Шаблон: `backend/templates/latex/adaptation_report.tex`
  (цикл блоков `adaptation_blocks`, разделы 4.7.x; сегмент ≈1990–2030).

## ═══ ЧЕК-ЛИСТ ПАРНОСТИ HTML↔PDF (acceptance criteria) ═══
Эталон — HTML (renderChapter), скв.128 / well_id 17. PDF обязан повторять блоки 1:1.
Источник расхождений: LaTeX повторно реализует блоки иначе, чем chapter_render.js.
Любой блок в PDF = тот же контент, что в HTML (плитки, нарративы, таблицы, графики).

### Блок РЕАГЕНТЫ (kind=reagent_irv_summary) — 4.7.3
1. ТРИ плитки как в HTML (сейчас в PDF урезаны/переименованы — исправить):
   - ЛУЧШИЙ РЕАГЕНТ: Super Foam · Score 70 · Уровень «Хорошая» · Q/шт мед. 6.30 · Эффект 0.3 ч
   - ВСЕГО ВБРОСОВ: Событий 17 · После группировки 16 · Типов реагентов 2 · Темп 1.70 вбр./сут
   - РАСХОД: Σ qty 19.0 · Штуцер 10.0 мм
2. Блок «Описание словами» (в PDF ОТСУТСТВУЕТ — ДОБАВИТЬ, 7 пунктов):
   - За период (10 сут.) сделано 17 вбросов (после группировки близких — 16).
   - Применялось 2 типа реагента.
   - Чаще всего применялся Super Foam — 15 ИРВ (94%).
   - На втором месте — комбинированный (1 ИРВ, 6%).
   - Суммарный расход: 19.0 (в т.ч. Super Foam — 17.0).
   - Темп: 1.70 вбр./сут (≈ 11.9 вбр./нед).
   - По эффективности (Score) лидирует Super Foam (70 из 100), уровень «Хорошая».
3. Таблица «Эффективность реагентов»: 11 колонок как HTML (Реагент, Вбросов, Валидных,
   Σ qty, Q/шт мед., ΔP прирост, Длит. эффекта, Score, Уровень, Деградация, Флаги),
   НЕ 4 колонки.
4. ДЕТАЛЬНАЯ таблица ИРВ по вбросам (11 кол × 16 строк: Дата вброса, Реагент, qty,
   Длит. ИРВ ч, Q/шт, ΔP gain, Эффект ч, КИВ %, Σ Q, Score, Статус) — в PDF ДОБАВИТЬ.

### Блок СЕГМЕНТЫ
5. УБРАТЬ короткий нарратив на 2 сегмента (Changepoints «17.02–23.02 / 24.02–27.02»,
   «выделено 2 сегмента»). Оставить ТОЛЬКО полное «Описание сегментов» на 11, как в HTML.
6. Тип режима — РУССКИЙ (Начальный/Снижение/Резкое снижение/Рост/Стабильный),
   не initial/decline/sharp_decline/rise/stable.
7. Один сегментный график (убрать дубль Рис. 4.1.4; оставить блочный).
8. Таблица сегментов: колонки как в HTML (без пустого «Q раб», если его нет в HTML);
   наклон/тренд — одинаковая точность.

### Блок СОБЫТИЯ
9. НЕ обрезать длинные описания «Прочее» (в PDF обрезается «…Лин.=15.5 ат»).
10. Убрать пустую сводную Табл. 4.2 (Продувки/Вбросы) — её нет в HTML.

### Блок СРАВНЕНИЕ B2→R
11. Таблица 8 строк как HTML: Q мед., Q ср., ΔP, P труб., P лин., КИВ, Продувок,
    Вбросов (с Δ и Δ%). Не только плитки.

### Обёртка главы (PDF-only, УБРАТЬ)
12. Разделы 4.1 Период / 4.2 Рабочие параметры / 4.3 События и реагенты /
    4.4 Анализ этапа — не из блоков, часто пустые (период 01.01.2025–31.12.2025).
    PDF должен рендерить ТОЛЬКО блоки (как HTML). Убрать обёртку 4.1–4.4 и её графики 4.1.x.

### ВЫВОДЫ / ОЦЕНКА ЭФФЕКТИВНОСТИ
13. Сейчас только в LaTeX (PDF) — НАРУШЕНИЕ парности. Перенести в БЛОК
    (snapshot + chapter_render.js), чтобы появлялось и в HTML, и в PDF.

### КОРЕНЬ ПРОБЛЕМЫ (для CC — понять, иначе будем чинить вечно)
HTML строит chapter_render.js, PDF — отдельный LaTeX-рендер. Пока контент блоков
дублируется в LaTeX вручную — он всегда будет отставать. Варианты:
  (A) Печатать блоки из renderChapter (HTML→PDF или скриншот целого блока) — 100%
      парность, но блок не редактируется как LaTeX-текст.
  (B) Жёстко зеркалить renderChapter в LaTeX + этот чек-лист как тест парности.
Решение по (A)/(B) — за пользователем. Пока действует выбор: графики — скриншоты
Plotly, остальное — добиваем по чек-листу.

### ACCEPTANCE
Собрать HTML и PDF скв.17, сверить ПОСТРОЧНО: плитки, «Описание словами»,
таблица реагентов (11 кол), детальная ИРВ (16 строк), сегменты (рус. типы, 11),
события (без обрезки), B2→R (8 строк), без обёртки 4.1–4.4, Выводы в обоих.

---

## ⚠️ ИЗВЕСТНЫЕ ЛОВУШКИ (добавлено 2026-07-25)

### Ловушка 1: `in_report` флаг — 0 графиков при рендере

**Симптом:** xelatex падает с `Image inclusion failed. Could not find file: chart_adapt-*.png`.
При этом .tex генерируется корректно, но PNG файлов нет в temp-папке.

**Причина:** `renderChapter()` в `chapter_render.js` (строка ~7762) фильтрует блоки:
```javascript
var inReport = (allBlocks || []).filter(function (b) { return b.in_report; });
```
Если блок не имеет `in_report: true`, он отфильтровывается → «Глава пуста» → 0 графиков.

**Решение:** В `plotly_png_service.py` ОБЯЗАТЕЛЬНО установить флаг перед вызовом renderChapter:
```javascript
blocks.forEach(function(b){ b.in_report=true; });
```

**Файл:** `backend/services/plotly_png_service.py`, оба JS-шаблона (`_HTML_TMPL` и `_PDF_HTML_TMPL`).

**Диагностика:** Если `__nblocks=0` в debug-выводе — это оно.

### Ловушка 2: фильтр по `params.chapter`

**Симптом:** Графики генерируются для одних блоков, но не для других (например, работает
для `observation_*`, но не для `adaptation_period_analysis`).

**Причина:** Ранее в JS-шаблоне был фильтр:
```javascript
var ch=(b.params&&b.params.chapter)||null;
return CH ? (ch===CH) : true;
```
Блоки `adaptation_period_analysis` НЕ имеют `params.chapter`, поэтому отфильтровываются.

**Решение:** Фильтровать ТОЛЬКО по `kinds`, как делает HTML-версия:
```javascript
blocks=blocks.filter(function(b){ return KINDS.indexOf(b.kind)!==-1; });
```

### Ловушка 3: сервер не перезапущен

**Симптом:** Фикс применён в коде, но ошибка повторяется.

**Причина:** uvicorn с `--reload` иногда не подхватывает изменения в импортированных модулях.

**Решение:** Полный перезапуск: `pkill -f uvicorn && uvicorn backend.app:app --reload`

### Быстрая проверка рендера (без сервера)

```python
from backend.services.plotly_png_service import render_chart_pngs, ADAPTATION_KINDS
from backend.db import SessionLocal
from sqlalchemy import text

db = SessionLocal()
r = db.execute(text("SELECT id, kind, data_snapshot FROM customer_report_block WHERE well_id=17 AND kind='adaptation_period_analysis' LIMIT 1")).fetchone()
db.close()

payload = {'blocks': [{'id': str(r[0]), 'kind': r[1], 'params': {}, 'data_snapshot': r[2]}]}
result = render_chart_pngs(payload, '/tmp/test_charts', kinds=ADAPTATION_KINDS)
print(f"Сгенерировано {len(result)} графиков")
# Должно быть 4: pres, dp, flow, downtime
```
