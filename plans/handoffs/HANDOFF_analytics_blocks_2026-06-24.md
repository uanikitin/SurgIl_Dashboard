# HANDOFF — Аналитические блоки наблюдения/адаптации (2026-06-24)

Сессия добавила **два новых переиспользуемых блока** (`pressure_spectrum`,
`param_correlation`) и **усилила** блок `sensor_customer_comparison`. Все блоки
подключаются в любую главу через `params.chapter` и соблюдают паритет HTML↔PDF
(графики = скриншоты тех же Plotly через `plotly_png_service`).

База: HEAD `395b416` (рабочее дерево, НЕ закоммичено). Точки восстановления:
`.restore_points/observation_2026-06-23/` (tarball исходников). ⚠️ **git повреждён**
(missing blob для `adaptation_wizard.html`, битый cache-tree) — `git diff/commit/checkout`
не работают; откат — только распаковкой tarball. Починка git — отдельная задача
(см. `MAP_observation_chapter_2026-06-23.md` Шаг 0).

---

## 1. Блок «Спектр распределения давления» — `pressure_spectrum`

**Цель:** стабильность скважины через распределение (гистограмму) устьевого
давления P_уст и перепада ΔP за период. Узкий спектр = стабильно, широкий =
нестабильно. Снимок хранит bins+counts+метрики → можно сравнивать два периода
без пересчёта (этап 2 — не сделан).

**Файлы:**
- `backend/services/pressure_spectrum_service.py` — `build_pressure_spectrum()`.
- `backend/routers/pressure_spectrum.py` — `POST /api/pressure-spectrum/compute` (рег. в `app.py`).
- `chapter_render.js` — `_buildPressureSpectrumHtml` + `_renderPressureSpectrumCharts`, PART_LABELS, диспетчер.
- `adaptation_report_service.py` — `_format_pressure_spectrum` + загрузка/диспетчер.
- `adaptation_report.tex` — ветки §3.4 (Наблюдение) и §4.7 (Адаптация), id `ps-{block_id}-chart-ptube/-chart-dp`.
- `plotly_png_service.py` — `pressure_spectrum` в обоих KINDS.
- `templates/components/_pressure_spectrum_modal.html` + `static/js/pressure_spectrum_widget.js` — UI.
- Кнопка «📈 Спектр давления» в `adaptation_wizard.html` Шаг 3 (автозаполнение дат из `wz3-from/wz3-to`).

**Метод (snapshot `_v: pressure_spectrum_v1`):**
- Сигналы: P_уст (бин 0.2), ΔP=max(0,p_tube−p_line) (бин 0.1). Линейное НЕ строим (ΔP его косвенно учитывает).
- Основная мера ширины — **nIQR = IQR/медиана** (робастно). Также σ, CV, P10–P90, асимметрия, эксцесс.
- Нормальность — по форме (мягко): |skew|<1.0 & |kurt|<3.0 → нормальное; <2.0 & <8.0 → близко к нормальному.
- Стабильность по nIQR (дефолты мягкие, **регулируемые**): P_уст 0.06/0.15, ΔP 0.10/0.25. **Эскалация**: выбросы>порога или CV>порога ухудшают класс (стабильно→умеренно→нестабильно). Дефолты: CV 25%, выбросы 3%.
- `snapshot.criteria` хранит использованные пороги. `signals[k].description` — авто-текст (медиана, диапазон, ширина, выбросы, нормальность).

**UI-регулировки (хранятся в `snapshot.display`, перерисовка без пересчёта):**
- Тип графика: **stairs / bars / lines / stems** (палочки).
- Цвет: по стабильности (зел/оранж/красн) ИЛИ свой цвет (выбор цвета снимает «по стабильности»).
- Тумблер **«Нормальное распределение»** — накладывает гауссиану.
- Адаптивная шкала X: `median ± 4·IQR` зажато в [min,max] +10% (отсекает редкие выбросы из вида).
- Критерии стабильности настраиваются (CV%, выбросы%, nIQR пороги) — применяются при «Рассчитать».
- **«Убрать выбросы»** (галка, по умолчанию ВЫКЛ): исключает точки за 3·IQR из гистограммы и метрик.

**Проверено (скв.128 well_id=17):** P_уст nIQR≈0.04; с удалением выбросов выброс ~40 уходит, класс → «стабильно». Тестовый блок 588 в БД (удалить при чистке).

---

## 2. Блок «Зависимость параметров» — `param_correlation`

**Цель:** scatter двух величин + линия регрессии (МНК) + R². **Важно (методология):**
- ΔP→Q внутри LoRa **запрещено** — Q вычисляется из ΔP (тавтология). Внутри LoRa осмысленна только P_уст↔P_лин.
- Реальная ценность — **кросс-источник LoRa↔УзКорГаз** (Q, P, ΔP) и **валидация модели** (ΔP LoRa → Q УзКорГаз, независимый замер).

**Файлы:** `param_correlation_service.py`, `routers/param_correlation.py`
(`POST /api/param-correlation/compute`, рег. в `app.py`), `chapter_render.js`
(`_buildParamCorrelationHtml`/`_renderParamCorrelationCharts`, id `pc-{id}-chart`),
`adaptation_report_service.py` (`_format_param_correlation`), `adaptation_report.tex`
(§3.4 + §4.7), `plotly_png_service.py`, `_param_correlation_modal.html`,
`param_correlation_widget.js`, кнопка «📉 Зависимость параметров» в Шаг 3.

**Логика (snapshot `_v: param_correlation_v1`):**
- UI = один список **пресетов** (циклических пар нет): q/qw/dp/pu/pl cross (LoRa↔УзКГ), p_pair (P_уст↔P_лин LoRa), dpq_valid (ΔP LoRa→Q УзКГ).
- Разрешение: оба сигнала чистый LoRa-физ (dp/q/p_tube/p_line) → **поминутно**; иначе (УзКорГаз/кросс) → **посуточно** через `customer_daily.time_series` (выравнивание по дате).
- `_is_circular(x,y)` — бэкенд-страховка: расчётная пара → `snapshot.warning` (красный баннер).

**Проверено:** ΔP→Q LoRa R²=0.71 (но это тавтология!); Q LoRa↔УзКГ — посуточно 16 точек; circular dp→q ставит warning. Тестовый блок 595 в БД.

---

## 3. Усиление «Сравнение с УзКорГаз» — `sensor_customer_comparison`

**Что добавлено за сессию:**
1. **Два дебита** (q_total + q_working): кривые `sensor_q_total/customer_q_total`, `delta_q_total`, поля сводки `*_q_total_*`; в HTML/PDF — наложение, колонки, плитки.
2. **ΔP клампится ≥0** (`comparison_service`: `max(0,v)`); шкала ΔP-графиков от 0.
3. **Анализ согласия** (`_agreement_with_verdict` в `comparison_service`, → `snapshot.analysis.{q_working,q_total,dp}`):
   - смещение (bias %/абс), разброс (MAPE, σ), Pearson r (форма),
   - тренды (наклон каждого ряда + совпадение направления; плоский ряд → «не сравнимы»),
   - задержка (кросс-корреляция ±дни), текстовый вердикт.
4. **График отклонения** Δ=LoRa−УзКГ по дням (id `scc-{id}-chart-dev`, цвет по допуску ±15%, зашито).
5. **Линии трендов** на графике дебита (пунктир).
6. Секция «Анализ согласия» (вердикты + таблица) в HTML и PDF (`_format_sensor_customer_comparison.latex_content` + §3.4 ветка `scc-{id}-chart-dev`).

**Проверено (скв.128):** Q рабочий — тренды совпадают, смещение **−37% (LoRa ниже)**, MAPE 41%, r=0.54, **задержка ~3 дн**.

---

## 4. Паритет HTML↔PDF (контекст, ранее в сессии)

Глава «Наблюдение» в PDF использует **Plotly→PNG скриншоты** (`plotly_png_service`,
Playwright, `scale=3`) тех же графиков, что HTML (`chapter_render.js`). Шаблон
`.tex` подставляет `plotly_charts[id]` с matplotlib-фолбэком. За сессию на этот
механизм переведены: `observation_analysis`, `segment_analysis`,
`sensor_customer_comparison`, B2-плитка §3.3 (синтетический блок `prev-b2{id}-obs-*`).
Детали — `MAP_observation_chapter_2026-06-23.md` и `DIFF_observation_html_vs_pdf_2026-06-23.md`.

---

## 5. ВАЖНО при проверке / деплое

- **Перезапуск uvicorn** обязателен — добавлены роутеры (`pressure_spectrum`,
  `param_correlation`) и изменены сервисы (`comparison_service`, форматтеры).
- **Hard-refresh (Cmd+Shift+R)** — модалки вшиты в шаблон страницы, JS кэшируется
  (cache-bust `?v={{ time() }}` есть, но страница могла остаться открытой старой).
- **Пересчёт блоков**: сохранённые snapshot'ы хранят данные «как было». Новые
  поля (criteria/display/analysis/q_total/clamp) появятся только после повторного
  «Рассчитать» в мастере. Старые блоки рендерятся со старыми данными.
- **xelatex** на dev-машине НЕТ — финальную сборку PDF проверять на рабочем хосте.
- Тестовые блоки в БД: **588** (спектр), **595** (зависимость) — удалить при чистке
  (`DELETE FROM customer_report_block WHERE id IN (588,595)`).

---

## 6. НЕ СДЕЛАНО / следующие шаги

1. **Этап 2 — сравнение «до/после»** для `pressure_spectrum` и `param_correlation`:
   наложение двух сохранённых периодов (два спектра / два облака+линии) + diff +
   вердикт «режим изменился». Контракты snapshot уже это поддерживают (bins+метрики /
   точки+регрессия) — пересчёт не нужен.
2. **`sensor_customer_comparison`**: вынести полосу допуска ±15% в настройку UI;
   опц. поправочный коэффициент (scale/offset к LoRa → остаточная точность).
3. **`param_correlation` кросс-источник**: добавить «режим согласия» (линия y=x,
   bias/разброс/допуск) — для LoRa↔УзКГ корреляция/R² слабый инструмент.
4. **Методология агрегации**: для честного LoRa↔УзКГ сравнивать сопоставимые
   величины (q_working↔q_working, та же граница суток) — иначе часть расхождения
   артефакт усреднения (минутный ряд vs суточная сводка).
5. Починить git (Шаг 0), почистить тестовые блоки.

---

## 7. Карта id графиков (для .tex / plotly_png_service)

| Блок | Plotly div id |
|---|---|
| pressure_spectrum | `ps-{block_id}-chart-ptube`, `ps-{block_id}-chart-dp` |
| param_correlation | `pc-{block_id}-chart` |
| sensor_customer_comparison | `scc-{block_id}-chart-q`, `-chart-dp`, **`-chart-dev`** (новый) |
| observation_analysis | `prev-{block_id}-obs-pres/-dp/-q/-util` |
| B2-плитка §3.3 | `prev-b2{baseline_id}-obs-pres/-dp/-q` (синтетический блок в роутере) |
| segment_analysis | `segprev-{block_id}-qchart` |
