# HANDOFF: Отчёт за период — вердикт эффективности + таблица сравнения + Приложение 1 (2026-07-18)

> Продолжение работы над главой «Отчёт за период». Спека задачи А —
> `HANDOFF_eff_verdict_borderline_2026-07-17.md`. Правило данных сегментов —
> `HANDOFF_segment_widget_data_rule_2026-07-14.md` (досчёты запрещены).
> Сессия: задачи А1/А2/А3(частично)/Б/В/Г ГОТОВЫ и проверены. Осталось: А3-БД, Д.

## ЖЕЛЕЗНЫЕ ИНВАРИАНТЫ (соблюдены, не нарушать)
- НИКАКИХ ДОСЧЁТОВ в рендере. Анализ считает 1 раз → снапшот → рендер подставляет.
- PARITY: контент — синхронно в HTML (`chapter_render.js`) и PDF
  (`_attached_blocks.tex` + форматтер `adaptation_report_service.py`). Тексты вердиктов —
  в ДВУХ зеркалах (JS+PY).
- ТОЛЬКО период (`params.chapter=='period'` / `is_period`). Главу «Адаптация» НЕ трогать.
  ⚠️ Признак периода — `is_period` (params.chapter), НЕ `kind`: `_format_period_block`
  зовёт форматтер с `kind='adaptation_period_analysis'`, period-вид восстанавливается
  только в `base['kind']`.
- Snapshot-frozen: новые поля снапшота (`choke_mm`, `events_all`) видны только после
  ПЕРЕАНАЛИЗА периода. Старые блоки → graceful fallback на прежнее поведение.

## СДЕЛАНО

### А1/А2 — вердикт `borderline` + настраиваемые пороги (ГОТОВО, verified)
Новый 5-й вердикт `borderline` («Работы эффективны в оптимальном режиме»), только период.
Правило на ДВЕ дельты (см. `_eff_auto_verdict` / `_effAutoVerdict`):
```
dq_opt = optimal.flow_median − observation.flow_median  (потенциал)
dq_R   = adaptation.flow_median − observation.flow_median (факт периода)
1. нет dq_R                                        → nodata
2. спад ≥ eff_decline_pct                          → reduced
3. dq_opt ≥ thr И thr−tol ≤ dq_R < thr             → borderline
4. dq_R ≥ thr                                      → effective
5. dq_R ≤ −eff_dq_min                              → reduced
6. иначе                                           → insufficient
```
Решение пользователя: effective/reduced по **dq_R** (факт), borderline добавляет dq_opt.
Адаптация (`is_period=False`) — старое правило по dq_opt, не изменено.

Новые пороги (params, дефолты): `eff_border_tol`=0.5, `eff_choke_max`=10 мм.
Абзац о штуцере добавляется к borderline при `choke_mm < eff_choke_max И dq_R > 0`.
`choke_mm` эмитится в источнике (`collect_report_data`, рядом с `choke_label`) —
диаметр на КОНЕЦ периода (штуцер может меняться внутри периода).

Файлы: `adaptation_report_service.py` (EFF_EXPERT_VERDICTS, `_eff_auto_verdict`,
`_eff_fill_text`/`_eff_g`/`_eff_date`, EFF_BORDER_TOL/EFF_CHOKE_MAX);
`chapter_render.js` (зеркала); `_attached_blocks.tex` (`effectiveness_expert_extra`);
`adaptation_wizard.html` (поля `pr-eff-border-tol`/`pr-eff-choke-max` + опция dropdown).

### А3 (частично) — правка текста + свой текст «вместо/дополнительно» (ГОТОВО, verified)
Единый источник вычисления вердикта: `_eff_compute_verdict` (PY) ↔ `_effComputeVerdict`
(JS, экспорт `window.effComputeVerdict`) — используется HTML-рендером, PDF и кнопкой
«Подставить текущий текст» в редакторе (без дублирования логики).
Режимы (`params.eff_custom_mode`): `off` | `replace` (свой заголовок+текст вместо
штатного) | `append` (свой абзац после штатного). Поля `eff_custom_title`/`eff_custom_text`.
UI: dropdown `pr-eff-custom-mode` + поля + кнопка `pr-eff-custom-fill` в редакторе периода.
Порядок в заключении: штатный текст → штуцер → свой абзац (append) → внешние факторы.
`.tex`: `effectiveness_expert_custom`.

### Б — выбор колонок таблицы сравнения (cmp_rich) (ГОТОВО, verified)
7 галочек, только период (реестр `CMP_COL_PARTS` / `PERIOD_PART_LABELS` — отдельный
массив через concat, НЕ ссылка на массив Адаптации, иначе протечёт):
`cmp_b1`(УзКорГаз) `cmp_b2`(Набл.) `cmp_r`(Адапт.) `cmp_rstar`(Оптим.) +
`cmp_d_r_b2` `cmp_d_r_b1` `cmp_d_rs_b2`. Дельта скрывается, если выключена её база.
`.tex`: динамические `cmp_colspec`/`cmp_headers`/`cmp_ncols`; ветка Адаптации (8 колонок)
не изменена. Краевой случай «все дельты выкл» (нет X-колонки) — 1-я колонка становится X.

**ПОБОЧНО пофикшен баг паритета:** галочка «Таблица сравнения» (`comparison_table`) в PDF
раньше игнорировалась (`has_cmp_rich=True` всегда). Починено ТОЛЬКО для периода
(`if is_period`), Адаптация — прежнее поведение (всегда показывать).

### В — абсолютная дельта рядом с % в «Фактическом результате» (ГОТОВО, verified)
`_mm_delta` (PY) / `_mmDelta` (JS): было `среднее 22.95→33.80 (+47.2%)`,
стало `среднее 22.95→33.80 (+10.84 тыс.м³/сут, +47.2%)`. Все базы + prevPeriods.
При нулевой базе % опускается. PARITY посимвольно (556 симв.).
⚠️ `fmtSgn` в билдере эффективности (chapter_render.js:~4362) использует `v >= 0` —
совпадает с PY `_sgn`; НЕ путать с другим `fmtSgn` (`n > 0`) в соседнем билдере.

### Г — Приложение 1: переименование + ВСЕ события (ГОТОВО, verified)
1. Переименование во всех 3 местах: «Приложение 1. Хронология событий» →
   «Приложение 1. Суточные сводки выполненных работ на скважине» (+ ссылка в тексте
   «…приведены в Приложении 1», + вводный абзац). tex + HTML.
2. ВСЕ события в таблице (включая фазы продувки start/press/stop):
   - **Источник:** новое поле снапшота `events_all` (`collect_report_data`) — отдельный
     SQL-запрос БЕЗ свёртки фаз (тот же фильтр окна, что `events_for_chart`).
   - `events_for_chart` / `event_markers` НЕ тронуты (продувка=1 маркер по 'start',
     иначе тройные маркеры на графике + утроенный `purge_count`).
   - Форматтер/HTML: таблица берёт `events_all` (fallback на `events_for_chart` для
     старых снапшотов). Плитки-счётчики остаются на `events_for_chart` (по циклам).
   - Фаза продувки → описание: `PURGE_PHASE_RU` (start=Начало продувки, press=Набор
     давления, stop=Пуск скважины в линию) — подписи как в well_events_chart.js.
   - Убран тихий лимит `events_raw[:50]` для периода (парность с HTML «все события»).
   Проверено: скв.21 Март 57→59 событий (2 фазы продувки без 'start', раньше терялись).

## VERIFY-РЕЦЕПТЫ (использованы, работают)
- **PDF реальным путём:** монкипатч `daily_report_service._compile_latex` (захват
  latex_source + raise Stop) → `AR._build_pdf_response(db, well_id=21, obs_from/to,
  adapt_from/to, only_chapter='period', period_report_id=44, with_charts=False)` →
  грепнуть .tex. ⚠️ `_build_pdf_response` КОММИТИТ внутри — НЕ полагаться на rollback;
  бэкап params/snapshot на диск ПЕРЕД правкой, restore + сверка ПОСЛЕ.
  Готовый read-only скрипт (без UPDATE): scratchpad `pdf_readonly.py`.
- **PARITY JS↔PY:** вырезать функции/шаблоны ИЗ ФАЙЛОВ (не копии) через balanced-braces,
  прогнать JS (node vm) и PY на одном входе, сравнить строки. HTML целиком —
  `renderChapter` в node с DOM-заглушкой.
- **Синтаксис:** `py_compile` + `node --check` (+ inline-JS визарда: вырезать `<script>`,
  заменить `{%%%}`→'' и `{{}}`→null) + jinja-parse (кастомные разделители `\BLOCK{`/`\VAR{`/`%#`)
  + `xelatex`.
- Скрипты в scratchpad: `pdf_readonly.py`, `apx_new.py` (эмуляция переанализа +
  бэкап/restore блока 960), `text_js.js`/`cv_js.js`/`html_cmp.js` (parity).

## БД — состояние чистое
Блоки 963 (скв.21 Март) и 960 во время тестов задевались, ВОССТАНОВЛЕНЫ из бэкапа
и сверены побайтно. Опасный скрипт `pdf_real.py` (расчёт на rollback) удалён.
Данные отчётов 44/45/46 не трогались. well_id=21 → number=98.

## ОСТАЛОСЬ
### А3-БД — шаблоны формулировок в БД (НЕ начато)
Пользователь выбрал хранение в БД (переживает смену браузера). Отложено на «вторым шагом».
- Таблица `report_verdict_template`: id, key(уник), title, text, scope('period'),
  is_builtin(bool), created_at, updated_at. **Миграция ТОЛЬКО вручную** (`alembic
  revision -m` + SQL руками; `--autogenerate` ЗАПРЕЩЁН — сносит таблицы). Бэкап БД.
- CRUD-API (список/создать/изменить/удалить) + dropdown сохранённых шаблонов в редакторе
  периода + кнопка «Сохранить как шаблон». Правка текста уже работает через `params`.

### Д — ширина таблиц + переносы слов (НЕ начато)
Проверить, что ВСЕ таблицы отчёта растянуты на ширину страницы (реагентная Табл.3.2.1 и
др.) и слова не рвутся. Найдено: 8 pre-existing `Overfull \hbox` (1.5–7 pt ≈ 0.5–2.5 мм)
НЕ в таблице сравнения (строка ~282 tex = другая таблица), поровну во всех вариантах
колонок → не от правок задачи Б.

## ПРОВЕРКА ПОЛЬЗОВАТЕЛЕМ
Сервер перезапущен: `.venv/bin/uvicorn backend.app:app --reload` на 127.0.0.1:8000.
Перезагрузить страницу (cache-bust `?v={{ time() }}` уже есть).
- `borderline` вживую на скв.21: «Порог значительного эффекта»=6 (dq_R там 6.0/24.3/22.1).
- Абзац штуцера: «Порог штуцера»=14 (штуцер 12 мм) + ПЕРЕАНАЛИЗ (choke_mm только в новых).
- Полная таблица Приложения 1 с фазами продувки — тоже после ПЕРЕАНАЛИЗА (events_all).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
