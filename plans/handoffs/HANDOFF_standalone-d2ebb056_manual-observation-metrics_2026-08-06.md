# Ручной ввод показателей этапа «Наблюдение» для архивных скважин (B2 без датчиков)

## Session Closed
**Closed at:** 2026-08-06
**Commit:** `d7b2c2a` (ветка `feat/manual-observation-baseline`, в `main` НЕ влита)
**Session status:** Handed off to next session

**Date:** 2026-08-06
**Status:** IN PROGRESS (код реализован и проверен автотестами; живой прогон в UI не сделан)
**Bead(s):** none (beads в проекте не используются, `bd` не установлен)
**Epic:** Отчёт об адаптации / глава «Наблюдение»
**Chain:** `standalone-d2ebb056` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## Related Handoffs

Отдельные работы того же дня, НЕ родители этой цепочки (разные потоки):
- `project_work_termination_control.md` (память) — контроль «продолжить/прекратить» в Оптимизации, реализовано 2026-08-06.
- `project_act_days_counting.md` (память) — правило «дня перехода» в актах, фикс 2026-08-06.
- `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-31.md` — финансовые акты, другой поток.

## Reference Documents

- `CLAUDE.md` — обязательный Router-протокол, инварианты глав, PARITY HTML/PDF.
- `CODEMAP.md` — карта «править вместе / инварианты / не трогать», §0a слои давления.
- `HANDOFF.md` (корень) — канон передачи между чатами; в этой сессии туда добавлен раздел
  «🔴 НЕЗАКРЫТЫЕ ПРОБЛЕМЫ — НАПОМИНАТЬ В НАЧАЛЕ КАЖДОЙ СЕССИИ».
- `docs/tz/TZ_manual_observation_metrics.md` — ТЗ этой фичи (создано в этой сессии, 9 разделов).

## The Goal

Оператор ведёт отчёты по архивным скважинам, где данные манометров LoRa за этап
«Наблюдение» утеряны, но есть сторонние бумажные отчёты. Этап Наблюдения — точка
отсчёта: с ним сравниваются Адаптация и Периоды в блоке «Оценка эффективности» и
в таблицах сравнения. Без него глава не считается вовсе. Цель — дать возможность
внести показатели Наблюдения вручную, чтобы отчёт по архивной скважине собирался
полностью, при этом (а) ручные значения были явно помечены и не выдавались за
измеренные, (б) незаполненные метрики оставались «неизвестно», а не превращались
в нули, (в) данные были изолированы в рамках цикла обслуживания — новый цикл не
влияет на старые отчёты.

## Where We Are

- ТЗ написано и дополнено: `docs/tz/TZ_manual_observation_metrics.md`, разделы 0–9 + §8.1/8.2/8.3,
  §9.1 (объём правок), «Открытые вопросы».
- Миграция `alembic/versions/wsc004_baseline_manual_metrics.py` создана вручную
  (`down_revision = "wsc003"`) и **применена к живой БД**: `customer_baseline` получила
  `purge_count INTEGER NULL` и `is_manual BOOLEAN NOT NULL DEFAULT false`.
- Перед миграцией снят бэкап: `backend/generated/backup/customer_baseline_20260806_123241.json`,
  109 строк. После миграции 109 строк целы, `is_manual = false` у всех.
- `backend/models/customer_baseline.py` — добавлены 2 колонки (`purge_count`, `is_manual`).
- `backend/services/customer_baseline_service.py` — `save_baseline(..., is_manual: bool = False)`,
  запись `purge_count=stats.get("purge_count")`, `is_manual=is_manual`; `_baseline_to_dict`
  отдаёт оба поля наружу.
- `backend/routers/adaptation_report.py` — `BaselineCreateRequest.is_manual: bool = False`
  (дефолт False, старые клиенты не ломаются) + проброс в `save_baseline`.
- `backend/services/adaptation_report_service.py::_stats_from_observation_snapshot` (строка ~1959) —
  `or 0` для `shutdown_min_total` / `purge_count` / `reagent_count` отключается ТОЛЬКО при
  `snap.is_manual`; `working_hours` не выдумывается, если нет ни простоя, ни КИВ.
- `backend/services/adaptation_report_service.py::build_comparison` (~2132) — `delta_purge_count` /
  `delta_reagent_count` переведены с голого вычитания на None-safe `_delta` (иначе `TypeError`).
- `backend/services/adaptation_report_service.py` (~2458) — нарратив о продувках пропускается,
  если дельта `None`.
- `_format_comparison` (~5412) — `delta_*_count_fmt` дают «---» при `None`, «0» при нуле,
  «+N» при изменении (введён локальный `_fmt_count_delta`).
- `_add_formatted_fields` (~5344) — добавлены `purge_count_fmt` / `reagent_count_fmt`.
- `_format_observation_block` (~7803) — `obs_is_manual`, «---» для незаполненных счётчиков и
  простоя, поле `is_manual` в контекст .tex.
- `backend/templates/latex/adaptation_report.tex` — ветка `ob.is_manual` (плашка «Показатели
  введены вручную», RU+EN), альтернативный вводный абзац, переход на `*_fmt`-переменные
  в 3 местах (строки ~1639, ~2980, ~3002).
- `backend/static/js/chapter_render.js` — бейдж «✍️ Показатели введены вручную», источник
  «ручной ввод оператора», альтернативный вводный абзац, `purgeCount` → «—» при `is_manual`.
- `backend/templates/adaptation_wizard.html` — модалка `#wz3-manual-modal` (13 полей),
  плитка «✍️ Ручной ввод B2» в блоке «Инструменты анализа» (4-я плитка),
  `wz3OpenManualBaseline` / `wz3CloseManualBaseline` / `wz3SaveManualBaseline`,
  вынесенный общий `wz3ClearOldB2()`.
- Тест `backend/tests/test_manual_observation_baseline.py` — **7/7 passed** (0.55 s).
- Граф пересобран: `python graphify-out/build_call_graph.py` → 198 файлов, 2247 функций,
  11256 связей, 1871 ключ data-flow, 9083 использования, 43 шаблона, 300 переменных.
- Ничего не закоммичено. Ветка `main`, последний коммит `ceeb775`.
- **НЕ проверено вживую:** клик по плитке, сохранение формы, сборка PDF со скважиной с ручным
  baseline. Дальше экран логина, вводить учётные данные ассистенту нельзя.

## What We Tried (Chronological)

1. **Router-маршрутизация (по протоколу CLAUDE.md).** Выдан блок MODE/LEAD_AGENT_FILE/HANDOFF
   PROMPT: MODE=SPEC, `.claude/agents/Analyst.md`. Пользователь подтвердил («запускай»).
2. **Разведка перед ТЗ (grep/чтение, не память).** Найдено, что таблица `customer_baseline`
   уже содержит ВСЕ запрошенные метрики, кроме количества продувок, а поле `source` уже
   допускает `'observation'`/`'manual'`. Вывод: новая сущность не нужна.
3. **Analyst → ТЗ (первый прогон, 137K токенов агента, 30 tool calls).** Решения 1–6.
   Ключевая находка агента, перепроверенная мной по коду: PDF читает статистику Наблюдения
   не из `customer_baseline`, а из парного блока `observation_analysis`.
4. **Уточнение про циклы (пользователь).** Проверено по коду: `customer_baseline.cycle_id` —
   явная привязка (не по датам), `list_baselines(cycle_id=)` фильтрует, фронт везде шлёт
   `_wzCyc()`. Изоляция уже работает; в ТЗ добавлено требование сохранять с `cycle_id`.
5. **Analyst → аудит точек сравнения (второй прогон, 245K токенов, 41 tool call).**
   Таблица «участок → поля → деградация», минимальный/полный набор, 9 мест, где `None`
   даёт ошибку или фиктивный ноль. Спектр давления исключён по указанию пользователя.
6. **Проверка находок агента своими руками.** Подтверждено чтением кода:
   `_stats_from_observation_snapshot` реально конвертирует снапшот блока;
   `build_comparison` строки 2120–2121 — голое вычитание;
   `adaptation_wizard.html:7659` — кнопка B2 пишет ОБЕ записи (baseline + блок).
7. **Решение по объёму (пользователь): «пока ветка ручного ввода».** Мой уточняющий
   анализ: пункты 4–7 при не-`None` дают тот же результат → безопасны безусловно;
   реально «условными» должны быть только пункты 1–3.
8. **Проверка состояния alembic перед миграцией.** Скрипт-парсер ревизий: 47 ревизий,
   5 голов. `alembic heads` показал больше (включая `b7e1a9f20001`, `c4f5a6b7d8e9`) +
   предупреждение о дубле `so001_segment` (файл-дубль «... 2.py»). В `alembic_version`
   БД: `mrs001`, `so001_segment`, `wsc003`.
9. **Подключение к БД для проверки — 3 неудачные попытки.** `load_dotenv()` без пути падает
   (`AssertionError` в `find_dotenv`); системный python3 без `psycopg2`; DSN
   `postgresql+psycopg://` не принимается psycopg2 напрямую. Решение: использовать
   `backend.db.SessionLocal` под `.venv/bin/python` с `PYTHONPATH=.` — как само приложение.
10. **Миграция применена точечно:** `alembic upgrade wsc004`, НЕ `upgrade heads` — иначе
    потащило бы чужие непримененные ветки (например `b7e1a9f20001`, помеченную в памяти
    как намеренно не применённую).
11. **Регресс, который я сам внёс и поймал до фиксации.** В `_format_comparison` заменил
    `f"{dpurge:+d}" if dpurge else "0"` на безусловный `+d` — при нулевой дельте печаталось бы
    `+0` вместо `0`. Переписал через `_fmt_count_delta` (None → «---», 0 → «0», иначе «+N»).
12. **Проверка на синтетических данных до тестов.** Ручной снапшот (только `q_total_median`)
    → `purge_count=None`, `downtime_hours=None`, `working_hours=None`; сенсорный снапшот →
    `0`, `0.0`, `706.8` ч, дельта продувок `4`. Нарративы не падают, вывод о продувках
    просто не печатается.
13. **UI, попытка 1 — кнопка в динамическом блоке.** Вставил «✍️ Ввести вручную» рядом с
    «Утвердить как baseline B2». Сам же отбраковал: этот блок рендерится только при наличии
    результата анализа (`if (!obs) { box.innerHTML=''; return; }`), а у архивных скважин
    анализа нет — кнопки бы не было именно там, где она нужна.
14. **UI, попытка 2 — кнопка рядом с «Проанализировать».** Перенёс в статическую разметку
    таймлайна. Пользователь прислал скриншот: кнопки не видно.
15. **UI, попытка 3 (текущая) — плитка в «Инструменты анализа».** Выяснено: секция таймлайна
    с «Проанализировать» лежит внутри `#wz3-analysis-section` со `style="display:none"` и
    показывается только в модалке (`wz3OpenAnalysisModal`). Кнопка переделана в 4-ю плитку
    сетки инструментов с `onclick="wz3OpenManualBaseline()"` — рядом с «Анализ периода»,
    «Сравнение участков», «Сегментный анализ».
16. **Защита от двойной привязки.** `renderStep3` вызывается при каждом заходе на шаг, а
    модалка статична → обработчики close/cancel/save вешаются один раз через
    `_mm.dataset.bound`. Иначе повторный заход сохранял бы baseline дважды.

## Key Decisions

- **Переиспользуем `customer_baseline`, новую сущность не заводим.** `save_baseline` /
  `list_baselines` / `compare_to_baselines` / `eff_cols` / `_effSeries` уже generic и уже
  принимают `precomputed_stats` + `cycle_id`. Отвергнуто: отдельная таблица ручных метрик —
  потребовала бы дублировать весь путь сравнения.
- **`source='manual'` НЕ используем**, хотя он и упомянут в комментарии модели. Он нигде не
  читается, а `source == 'observation'` завязан примерно на 6 мест кода. Признак ручного
  ввода — отдельный флаг `is_manual` поверх `source='observation'`.
- **Отдельное поле `working_hours` не заводим** — рабочее/нерабочее время везде выводится
  из `shutdown_min_total`.
- **Подмена B2 — явный выбор оператора, не авто-фолбэк** при отсутствии данных давления.
  Отвергнуто: автоматическая подстановка — оператор не увидел бы, что сравнение идёт с
  ручными числами.
- **Пометка «введено вручную» обязательна и в HTML, и в PDF** (инвариант PARITY). Нельзя
  выдавать ручной ввод за измерение.
- **Незаполненная метрика → `None` → «—»/«---», никогда 0.** Тот же принцип, что false-zeros
  датчиков (CODEMAP §0).
- **ΔP — единственное разрешённое автовычисление**: `max(0, Pустья − Pшлейфа)` на фронте,
  как в `delta_pressure_chart.js` (аксиома «данные как на странице скважины»).
- **Медианный дебит (`q_total_median`) — обязательное поле.** Это якорь `_eff_auto_verdict`:
  без него вердикт = «недостаточно данных» независимо от остальных чисел.
- **Правки None-safety: пункты 1–3 условные (по `is_manual`), 4–7 безусловные.** Решение
  пользователя «пока ветка ручного ввода» + мой анализ, что 4–7 не меняют поведение при
  не-`None` значениях. Полный переход сенсорного пути вынесен в HANDOFF как пункт П1.
- **`alembic upgrade wsc004`, не `heads`.** В репозитории 5+ голов и есть намеренно
  неприменённые ветки; массовый upgrade изменил бы схему сверх задачи.
- **Копирование ручного baseline в новый цикл — не делаем сейчас.** Только явным действием
  оператора в будущем.
- **Реализую сам, без делегирования агентам.** SQLArchitect / UIDesigner / DocumentEngineer в
  этом проекте read-only (Glob/Grep/Read), APIEngineer умеет писать, но без Bash не проверит
  результат. При требовании «не навреди» цена непроверенной правки выше пользы делегирования.

## Evidence & Data

### Состояние БД до и после миграции

| Проверка | До | После |
|---|---|---|
| `alembic_version` | `mrs001`, `so001_segment`, `wsc003` | `mrs001`, `so001_segment`, `wsc004` |
| строк в `customer_baseline` | 109 | 109 |
| `purge_count` | нет колонки | `integer`, nullable |
| `is_manual` | нет колонки | `boolean NOT NULL DEFAULT false` |
| записей с `is_manual = true` | — | 0 |

### Поведение метрик: ручной снапшот vs сенсорный

Снапшот с единственной заполненной метрикой `q_total_median = 12.5`:

| Поле | Ручной (`is_manual: true`) | Сенсорный (флага нет) |
|---|---|---|
| `flow_median` | 12.5 | 12.5 |
| `purge_count` | `None` | `0` |
| `reagent_count` | `None` | `0` |
| `downtime_hours` | `None` | `0.0` |
| `working_hours` | `None` | `706.8` (31 сут × 24 × 95 % КИВ) |
| `delta_purge_count` vs адаптации (4 продувки) | `None` | `4` |
| `purge_count_fmt` | `---` | `4` |
| `downtime_hours_fmt` | `---` | `0` |
| `shutdown_hours_fmt` (форматтер блока) | `---` | `2.0` (при 120 мин) |

### Форматирование дельты счётчиков (`_fmt_count_delta`)

| Вход | Было | Стало |
|---|---|---|
| `None` | `TypeError` либо `"0"` | `"---"` |
| `0` | `"0"` | `"0"` (сохранено намеренно) |
| `+2` | `"+2"` | `"+2"` |

### Тесты

| Набор | Результат |
|---|---|
| `backend/tests/test_manual_observation_baseline.py` (новый) | **7 passed** за 0.55 s |
| Весь `backend/tests` | 253 passed, **12 failed** |

12 падений — в модулях, которых правки не касались:
`test_chapter_pdf_cache.py` (+ файл-дубль «... 2.py») — `chapter_pdf_cache.py` числится
изменённым в git как чужой незакоммиченный WIP; `test_observation_chapter_renderer.py` —
ожидает `\begin{tabular}`, рендерер отдаёт `tabular*`; `test_observation_router.py` — известное
pre-existing падение (упомянуто в HANDOFF от 2026-05-31). Grep подтвердил: ни один тест в
`backend/tests/` не упоминает `purge_count` / `is_manual` / `build_comparison` /
`_stats_from_observation_snapshot` / `_format_observation_block` / `_add_formatted_fields` —
изменённые функции ранее не были покрыты вовсе.

### Alembic: состояние ветвления

| Показатель | Значение |
|---|---|
| файлов в `alembic/versions/` | 50 |
| распознанных ревизий | 47 |
| голов до миграции | 5 (`mrs001`, `pm3_extend_pressure_mask_v3`, `pm_meta001`, `pm_method_v5`, `wsc003`) |
| голов после | 5 (`wsc003` → `wsc004`, новых веток не добавлено) |
| дубли ревизий | `so001_segment` встречается дважды (`so001_add_segment_override.py` и `... 2.py`) — alembic выдаёт `UserWarning` |

### Объём изменений (git diff --stat, включает чужой WIP в тех же файлах)

| Файл | +/− |
|---|---|
| `backend/models/customer_baseline.py` | 14 (все мои) |
| `backend/routers/adaptation_report.py` | 24 |
| `backend/services/adaptation_report_service.py` | 186 |
| `backend/services/customer_baseline_service.py` | 135 |
| `backend/static/js/chapter_render.js` | 28 |
| `backend/templates/adaptation_wizard.html` | 800 |
| `backend/templates/latex/adaptation_report.tex` | 17 |

⚠️ Цифры по `adaptation_wizard.html` и `customer_baseline_service.py` включают
незакоммиченный WIP, существовавший до этой сессии — не приписывать всё этой работе.

### Граф проекта после пересборки

| Показатель | Значение |
|---|---|
| проанализировано файлов | 198 |
| функций в call graph | 2247 |
| связей | 11256 |
| ключей data flow | 1871 (9083 использования) |
| шаблонов / переменных | 43 / 300 |

⚠️ `graphify-out/build_module_graph.py` (модульный граф `graph.json`) **упал**:
`FileNotFoundError: graph.symbol-level.json.bak` — входной файл символьного графа отсутствует.
Обновлены только `call_graph.json`, `data_flow.json`, `template_vars.json`, `graph_hybrid.html`.

### Минимальный и полный набор данных (аудит точек сравнения, §8 ТЗ)

Спектр давления (`pressure_spectrum`) в аудит не входил — по прямому указанию пользователя.

| Участок сравнения (файл) | Какие поля Наблюдения читает | Если поле `None` |
|---|---|---|
| `_effSeries` + графики эффективности (`chapter_render.js` ~6161) | `flow_median/avg`, `dp_median`, `shutdown_min_total`, `utilization_pct` | точка серии не рисуется, безопасно |
| `_buildAdaptationEffectivenessHtml` / `_mmDelta` (~4874–5166) | те же | фраза дельты не печатается, безопасно |
| `comparison_table` (~4456–4530) | `flow_*`, `dp_*`, `p_tube/line`, `downtime`, **`purge_count`** | безопасно; единственное место, где `obs.purge_count` читается напрямую |
| `period_comparison` / PCMP (~5175–5228; `adaptation_wizard.html` ~15173) | `q_median/avg`, `dp`, `p_tube/line` | безопасно, НО читает `purge_venting_count`, а не `purge_count` |
| `_eff_compute_verdict` / `_eff_auto_verdict` (~9086–9270) | **`obs.flow_median`** | без него весь вердикт = «недостаточно данных» |
| `_stats_from_observation_snapshot` (~1959) | весь снапшот блока | без парного блока PDF уходит в живой пересчёт по `pressure_raw` = пусто |
| `build_comparison` (~2100) | `purge_count`, `reagent_count` | было голое вычитание → `TypeError` (исправлено) |

- **Минимум:** `q_total_median` + период. Единственный истинный якорь.
- **Полный набор:** `q_total_avg` / `q_total_median`, `p_wellhead_avg` / `_median`,
  `p_flowline_avg` / `_median`, `dp_avg` / `dp_median` (или авто), `shutdown_min_total`,
  `purge_count`.
- **Недостижимо ручным вводом в принципе:** графики по времени, `segment_comparison`,
  Приложение 1 (хронология) — им нужны сырые ряды.

### Статус 9 точек «None → 0 / TypeError» (§9 ТЗ)

| # | Место | Статус |
|---|---|---|
| 1 | `adaptation_report_service.py:~1989` `sd_min ... or 0` | ✅ условно по `is_manual` |
| 2 | `~1993–2006` расчёт `working_hours` | ✅ условно (None, если нет ни простоя, ни КИВ) |
| 3 | `~2041` `purge_count ... or 0` | ✅ условно по `is_manual` |
| 4 | `~2132` `build_comparison` голое вычитание | ✅ безусловно (`_delta`) |
| 5 | `~2458` `dpurge < 0` в нарративе | ✅ безусловно (`is None → пропуск`) |
| 6 | `~5428` `_format_comparison` `f"{dpurge:+d}"` | ✅ безусловно (`_fmt_count_delta`) |
| 7 | `~10924, ~10934` `or 0` в base-контексте | ⏸ не трогал: активный `adaptation_report.tex` эти ключи не использует (только `.bak`/`.new`) |
| 8 | `adaptation_wizard.html:~15173` `_prMetricsFromObj` | ⏸ открытый вопрос (см. Open Questions) |
| 9 | `customer_baseline_service.py:~1029` `compare_to_baselines` без `purge_count` | ⏸ не сделано |

### Структура снапшота ручного блока `observation_analysis`

Пишется из `wz3SaveManualBaseline`; именно отсюда PDF берёт статистику Наблюдения:

```json
{
  "_v": 2, "kind_detail": "observation_b2", "source": "observation",
  "is_b2": true, "is_manual": true, "baseline_id": 123,
  "date_from": "2025-01-01", "date_to": "2025-01-31", "days": 31,
  "q_total_avg": 13.1, "q_total_median": 12.5,
  "q_working_avg": null, "q_working_median": null,
  "p_wellhead_avg": null, "p_wellhead_median": 21.0,
  "p_flowline_avg": null, "p_flowline_median": 19.0,
  "dp_avg": null, "dp_median": 2.0,
  "shutdown_min_total": null, "shutdown_days_count": null,
  "purge_count": null, "reagent_count": null,
  "chart": null, "events": [], "downtime_periods": []
}
```

- `q_working_*` намеренно `null` — оператор вводит общий дебит; `flow_median` возьмётся
  из `q_total_median` по правилу `q_working_median or q_total_median`.
- `chart: null` — рядов нет, графики не строятся.
- Параллельно создаётся запись `customer_baseline` с теми же числами,
  `source='observation'`, `is_pinned=true`, `is_manual=true`, `cycle_id` текущего цикла.

### Поля формы ручного ввода (`#wz3-manual-modal`)

| id | Поле | Обязательное |
|---|---|---|
| `wz3m-from` / `wz3m-to` | период с / по | да |
| `wz3m-q-avg` / `wz3m-q-med` | дебит средний / медианный | **медианный — да** |
| `wz3m-pt-avg` / `wz3m-pt-med` | P устья среднее / медианное | нет |
| `wz3m-pl-avg` / `wz3m-pl-med` | P шлейфа среднее / медианное | нет |
| `wz3m-dp-avg` / `wz3m-dp-med` | ΔP среднее / медианное | нет (пусто → авто из P) |
| `wz3m-purge` | количество продувок, шт | нет |
| `wz3m-down` | нерабочее время, ч (× 60 → `shutdown_min_total`) | нет |
| `wz3m-name` / `wz3m-notes` | название baseline / источник данных | нет |

Валидация: пустая строка → `null` (не 0); `fromDate > toDate` → отказ; отсутствие
медианного дебита → отказ с пояснением, что без него сравнение не считается.

## Code Analysis

- `_stats_from_observation_snapshot(snap, obs_from, obs_to)` — конвертер снапшота блока
  `observation_analysis` в формат stage-статистики: `p_wellhead_* → p_tube_*`,
  `q_total_*/q_working_* → flow_*`, `shutdown_min_total (мин) → downtime_hours (ч)`.
  Возвращает `None`, если ни одно из `q_total_median` / `q_working_median` /
  `p_wellhead_median` / `dp_median` не заполнено — то есть ручной baseline без дебита
  вообще не даст статистики.
- `flow_median = q_working_median or q_total_median` — при ручном вводе `q_working_*`
  намеренно оставлены `None`, поэтому берётся `q_total_median`.
- `_delta(a, b)` (строка 1945) и `_delta_pct(a, b)` (1952) уже None-safe; `_delta_pct`
  дополнительно защищает от деления на ноль (`obs_val == 0 → None`).
- `_fmt_num(val, decimals, suffix)` (5071) → `"---"` при `None`, `NaN`, `inf`.
- `ensure_cycle_for_baseline(db, bl)` (842, `customer_baseline_service.py`) — побочные
  эффекты: при `bl.cycle_id` проставляет `cyc.baseline_id`; иначе может расширить последний
  цикл или **создать новый** и закрыть предыдущий (`last.date_to = bl.period_from`).
  Поэтому тестовые вызовы `save_baseline` на живой БД делать нельзя.
- `list_baselines(db, well_id, cycle_id)` (622) — при заданном цикле оставляет только
  baseline-ы с этим `cycle_id` плюс тот, что записан в `well_service_cycle.baseline_id`.
  По датам НЕ фильтрует намеренно: циклы независимы и могут перекрываться.
- Гейт видимости кнопок B2: `wz3RenderSaveBaseline()` (7156 до правок) начинается с
  `if (!obs) { box.innerHTML = ''; return; }` — отсюда невозможность класть туда вход
  для архивных скважин.
- `#wz3-analysis-section` имеет `style="display:none"` — весь блок таймлайна с
  «Проанализировать» показывается только внутри модалки `wz3OpenAnalysisModal()`.
- `.tex` в главе Наблюдение использует контекст `ob` (`_format_observation_block`), а в
  сводных таблицах — `observation` / `adaptation` / `comparison` (`_add_formatted_fields` +
  `_format_comparison`). Это два независимых пути, оба потребовали правок.
- `chapter_render.js` подключается как `?v={{ time() }}` — cache-bust для JS есть,
  но сам HTML-шаблон браузер может держать в кэше (нужен hard-refresh).

### Как проверялось (воспроизводимые команды)

```bash
# Python-синтаксис затронутых модулей
.venv/bin/python -m py_compile backend/models/customer_baseline.py \
  backend/services/customer_baseline_service.py backend/routers/adaptation_report.py \
  backend/services/adaptation_report_service.py alembic/versions/wsc004_baseline_manual_metrics.py

# JS-синтаксис (для adaptation_wizard.html — вырезать <script>, заглушить Jinja, затем node --check)
node --check backend/static/js/chapter_render.js

# Jinja-шаблон визарда
PYTHONPATH=. .venv/bin/python -c "from jinja2 import Environment, FileSystemLoader; \
Environment(loader=FileSystemLoader('backend/templates')).get_template('adaptation_wizard.html')"

# LaTeX-шаблоны (свои разделители \BLOCK{}/\VAR{})
PYTHONPATH=. .venv/bin/python -c "from backend.services.daily_report_service import _get_latex_env; \
e=_get_latex_env(); [e.get_template(t) for t in ['adaptation_report.tex','_attached_blocks.tex']]"

# Тесты фичи
PYTHONPATH=. .venv/bin/python -m pytest backend/tests/test_manual_observation_baseline.py -q
```

Проверка `adaptation_wizard.html` через `node --check` требует предобработки: вырезать
содержимое `<script>` без `src`, заменить `{{ ... }}` на `null` и удалить `{% ... %}` —
иначе Jinja-вставки ломают парсер.

## Files Changed

### Source code
- `backend/models/customer_baseline.py` — колонки `purge_count`, `is_manual`.
- `backend/services/customer_baseline_service.py` — параметр `is_manual` в `save_baseline`,
  запись `purge_count`, отдача обоих полей в `_baseline_to_dict`.
- `backend/routers/adaptation_report.py` — `BaselineCreateRequest.is_manual` + проброс.
- `backend/services/adaptation_report_service.py` — None-safety (6 точек) + `is_manual`
  в контексте блока.
- `backend/static/js/chapter_render.js` — бейдж, источник, вводный абзац, «—» для продувок.
- `backend/templates/adaptation_wizard.html` — модалка ручного ввода, плитка-вход,
  3 функции, вынесенный `wz3ClearOldB2()`.
- `backend/templates/latex/adaptation_report.tex` — ветка `ob.is_manual` (RU+EN),
  переход на `*_fmt` в 3 местах.

### Migrations
- `alembic/versions/wsc004_baseline_manual_metrics.py` — новая, применена.

### Tests
- `backend/tests/test_manual_observation_baseline.py` — 7 тестов: 5 на ручной путь,
  1 регресс сенсорного пути, 1 на формат нулевой дельты.

### Docs & handoff
- `docs/tz/TZ_manual_observation_metrics.md` — ТЗ (создано агентом, дополнено §8, §9, §9.1).
- `HANDOFF.md` — раздел «🔴 НЕЗАКРЫТЫЕ ПРОБЛЕМЫ» (пункт П1) + запись о сессии 11.

### Data & backup
- `backend/generated/backup/customer_baseline_20260806_123241.json` — 109 строк до миграции.

### Memory (вне репозитория)
- `memory/project_manual_observation_metrics.md` — факты фичи, статус.
- `memory/project_handoff_open_problems_reminder.md` — правило напоминания каждую сессию.
- `memory/MEMORY.md` — сжат с 20.4 КБ до 17.0 КБ по требованию системы (записи сохранены,
  сокращены только формулировки).

## User Feedback & Preferences (REQUIRED)

- «нужно чтобы эти данные были интегрированы в отчёт чтобы я мог ими оперировать» — фича
  бессмысленна без попадания в сравнение и PDF.
- «Используй граф и хендоф чтобы быстрее понять» — начинать с `graphify-out/` и `HANDOFF.md`.
- «данные должны относиться в рамках жизненного цикла отчётного периода. если я создал новый
  цикл, на старый это не должно влиять» — изоляция по циклам приоритетна.
- «все переиспользуем» — закрыл открытые вопросы ТЗ в пользу существующих сущностей.
- «если данных нет не уходить в ошибку. не считать просто» — прямое требование поведения
  no-data.
- «спектр давления естественно не берём» — исключён из аудита точек сравнения.
- «давай пока ветку ручного ввода. но чтобы не потерять давай добавь в хендоф в список
  проблем для решения» — отложенное не должно теряться.
- «давай при каждом сеансе новом напоминай что нужно сделать пока я не отменю это в хендофе» —
  постоянное правило, записано в память + HANDOFF.
- «внедряй. только не навреди» — приоритет безопасности над скоростью: бэкап, точечная
  миграция, регресс-тесты сенсорного пути.
- «и где же ввести я данные?» (со скриншотом) — кнопка была не на видимом экране; вход
  перенесён в плитки инструментов.
- Из постоянных правил (память): отвечать коротко, проверять код, а не память; сначала
  искать существующее решение; агенты и тесты обязательны; ТЗ = закон.

## Where We're Going

1. **Живой прогон формы** (первое действие): hard-refresh страницы визарда, скв. 131,
   шаг 3 → плитка «✍️ Ручной ввод B2» → заполнить период + медианный дебит → сохранить.
   Ожидаемо: плитка B2 обновилась, в «Прикреплено к разделу Наблюдение» появился блок
   с пометкой о ручном вводе.
2. **Сборка PDF главы «Наблюдение»** по этой скважине — проверить плашку «Показатели введены
   вручную» и «---» вместо нулей в таблице продувок/простоя.
3. **Сборка полного отчёта** с адаптацией — проверить, что «Оценка эффективности» считается
   от ручного `q_total_median` и что дельты по незаполненным метрикам не печатаются.
4. **Решить открытые вопросы ТЗ** (см. ниже) — прежде всего редактирование чисел ручного
   baseline после сохранения.
5. **`purge_count` в таблице сравнения периодов** — `_prMetricsFromObj`
   (`adaptation_wizard.html`, ~15173) читает `purge_venting_count` (детекция по сигналу),
   ручное число туда не попадёт; и `compare_to_baselines` (`customer_baseline_service.py`,
   ~1029) не включает `purge_count` в список метрик.
6. **Коммит** — сейчас в рабочем дереве смешаны эта работа и чужой WIP; коммитить выборочно.
7. **Пункт П1** (полный перевод сенсорного пути на «no-data ≠ 0») — по решению пользователя.

## Risks & Blockers

- **Живая проверка недоступна ассистенту** — страница за авторизацией, вводить учётные
  данные нельзя. Всё, что не покрыто автотестами (клик, форма, сеть, сборка PDF), не
  верифицировано.
- **Рабочее дерево грязное**: чужой незакоммиченный WIP в тех же файлах
  (`adaptation_wizard.html`, `customer_baseline_service.py`, `chapter_pdf_cache.py`).
  Откат моих правок через `git checkout` файла снесёт и чужое.
- **5 alembic-голов + дубль ревизии `so001_segment`** — любой `alembic upgrade heads`
  применит чужие ветки. Работать только с явной ревизией.
- **`build_module_graph.py` неработоспособен** без `graph.symbol-level.json.bak` — модульный
  граф `graph.json` остаётся устаревшим.
- **12 падающих тестов** в проекте — фоновый шум, легко спутать со своей регрессией.
- Ручной baseline не строит графики (рядов по времени нет) — глава по архивной скважине
  будет без рисунков; это ожидаемо, но нужно подтверждение, что PDF собирается без них.

## Open Questions

- Редактировать числа ручного baseline после сохранения или только пересоздавать?
  (сейчас — только пересоздание: `BaselineUpdateRequest` принимает лишь `name`/`notes`/`is_pinned`).
- Нужны ли даты каждой продувки или достаточно количества?
- Нужна ли кнопка «скопировать baseline в новый цикл»?
- Показывать ли ручной `purge_count` в таблице сравнения периодов рядом с
  `purge_venting_count` (детекция по сигналу) — это разные по смыслу метрики.
- Кто и когда сводит alembic-головы.

## Quick Start for Next Session

```bash
# Контекст
# 1) CLAUDE.md → CODEMAP.md → HANDOFF.md (раздел «НЕЗАКРЫТЫЕ ПРОБЛЕМЫ», пункт П1)
# 2) ТЗ фичи:
#    docs/tz/TZ_manual_observation_metrics.md   (§8 набор данных, §9 no-data, §9.1 объём)

# Ключевые файлы
#   backend/services/adaptation_report_service.py   (_stats_from_observation_snapshot ~1959,
#                                                    build_comparison ~2100, _format_observation_block ~7803)
#   backend/templates/adaptation_wizard.html        (плитка «Ручной ввод B2», wz3SaveManualBaseline)
#   backend/static/js/chapter_render.js             (бейдж is_manual)
#   backend/templates/latex/adaptation_report.tex   (ветка ob.is_manual)

# Проверить, что ничего не сломано
PYTHONPATH=. .venv/bin/python -m pytest backend/tests/test_manual_observation_baseline.py -q

# Состояние схемы
PYTHONPATH=. .venv/bin/python -c "from sqlalchemy import text; from backend.db import SessionLocal; db=SessionLocal(); print([r[0] for r in db.execute(text('select version_num from alembic_version order by 1'))])"

# Откат миграции, если понадобится (бэкап: backend/generated/backup/customer_baseline_20260806_123241.json)
.venv/bin/alembic downgrade wsc003

# СЛЕДУЮЩЕЕ ДЕЙСТВИЕ
# Hard-refresh визарда (Ctrl+Shift+R), скв. 131 → шаг 3 → плитка «✍️ Ручной ввод B2»
# → заполнить период и медианный дебит → сохранить → убедиться, что появился блок
#   «B2 · … (вручную)» в разделе «Наблюдение» и плитка B2 обновилась.
```
