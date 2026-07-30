# HANDOFF: Таблица точек перелома в segment_analysis

**Дата:** 2026-07-23
**Статус:** ✅ Завершено

## Проблема

1. Таблица "Точки перелома" с колонками ΔQ и ΔΔP отсутствовала в блоках `segment_analysis` (глава Адаптация и Периоды)
2. Таблица не была визуально замкнута (проблема CSS)
3. Значения ΔΔP показывали "—" для всех строк

## Расследование

### Архитектура рендеринга блоков

В `chapter_render.js` существуют разные рендереры для разных типов блоков:

| Тип блока | Рендерер | Таблица переломов |
|-----------|----------|-------------------|
| `observation_segment` | `_buildObservationSegmentHtml` | ✅ Есть (snap.changepoints) |
| `segment_analysis` | `_buildSegmentBlockHtml` | ❌ НЕТ (до исправления) |
| `adaptation_period_analysis` | `_buildAdaptationPeriodAnalysisHtml` | ❌ Другой тип блока |
| `period_full_analysis` | = adaptation_period_analysis | ❌ Другой тип блока |

### Форматы данных

**`observation_segment` → changepoints:**
```javascript
{
  idx: int,           // индекс точки перелома в данных
  date: "YYYY-MM-DD", // дата
  magnitude_pct: float, // изменение Q в %
  confidence: float   // уверенность
}
```

**`segment_analysis` → cp_marks:**
```javascript
{
  idx: int,           // индекс точки перелома
  date: "YYYY-MM-DD", // дата в ISO формате
  tag: string,        // короткий тег причины
  source: string      // "confirmed" | "only_total" | "only_working"
}
```

### Связь с segments_extended

Значения `change_pct` (ΔQ) и `change_dp_pct` (ΔΔP) находятся в `segments_extended`,
а не в `cp_marks`/`changepoints`. Для получения этих значений нужно связать:

```javascript
const segByIdx = {};
segs.forEach(s => { if (s.start_idx != null) segByIdx[s.start_idx] = s; });
// ...
const seg = segByIdx[cp.idx]; // сегмент, начинающийся в точке перелома
const dpPct = seg.change_dp_pct;  // изменение ΔP относительно предыдущего сегмента
```

## Решение

### 1. Добавлен тоггл `changepoints` в segment_analysis

```javascript
// backend/static/js/chapter_render.js, строка 371
segment_analysis: [
  ...
  ['cp_descriptions',       '🔻 События переломов'],
  ['changepoints',          '🔻 Таблица точек перелома (ΔQ, ΔΔP)'],  // ДОБАВЛЕНО
  ['descriptions',          '📝 Описание сегментов (кратко)'],
  ...
]
```

### 2. Добавлен рендеринг таблицы в _buildSegmentBlockHtml

```javascript
// backend/static/js/chapter_render.js, строки 1371-1423
// ─── 5. Таблица точек перелома (changepoints) ─────────────────
if (on('changepoints') && cpMarks.length) {
  const SRC = { confirmed: 'подтв. обоими', only_total: 'только Q общ', only_working: 'только Q раб' };
  const segByIdx = {};
  segs.forEach(s => { if (s.start_idx != null) segByIdx[s.start_idx] = s; });
  const hideSourceCol = srcSet.size <= 1;

  const rowsHtml = cpMarks.map((cp, i) => {
    const seg = segByIdx[cp.idx] || {};
    const m = seg.change_pct;      // ΔQ из сегмента
    const dpPct = seg.change_dp_pct; // ΔΔP из сегмента
    // ... рендер строки с типом перелома
  }).join('');

  html += `<h3>🔻 Таблица точек перелома (${cpMarks.length})</h3>
    <table class="cd-table" style="font-size:0.78rem; width:100%;">
      <thead><tr>
        <th>Дата / время</th><th>CP</th><th>Тип</th><th>ΔQ</th><th>ΔΔP</th>
        ${srcHdr}
      </tr></thead>
      <tbody>${rowsHtml}</tbody>
    </table>`;
}
```

### 3. Исправлен CSS таблицы

Использован класс `cd-table` вместо inline-стилей для корректного отображения бордеров:
```javascript
<table class="cd-table" style="font-size:0.78rem; width:100%;">
```

### 4. Маппинг `change_q_pct` → `change_pct` (ΔQ)

Модуль `_segment_trends_extended` использует поле `change_q_pct`, но snapshot ожидает `change_pct`:

```python
# backend/services/segment_analysis_service.py, строки 495-497
# FIX: _segment_trends_extended uses "change_q_pct", but snapshot expects "change_pct"
if "change_q_pct" in ext and merged.get("change_pct") is None:
    merged["change_pct"] = ext.get("change_q_pct")
```

### 5. Fallback для `segments` vs `segments_extended`

Разные источники данных сохраняют сегменты под разными именами:
- `segment_analysis_service.py` → `segments_extended`
- `observation_segment_service.py` → `segments`
- `_enrich_adaptation_segment_analysis` → `segments`

JS-рендерер должен поддерживать все варианты:

```javascript
// backend/static/js/chapter_render.js, строки 1133-1137
const segs = snap.segments_extended
  || (snap.segment_analysis && snap.segment_analysis.segments_extended)
  || (snap.segment_analysis && snap.segment_analysis.segments)  // fallback для adaptation блоков
  || snap.segments  // fallback для observation_segment
  || [];
```

### 6. Динамическое вычисление change_dp_pct для старых блоков

Старые блоки `segment_analysis` хранят `change_dp_pct = None` в БД из-за бага.
Добавлена функция `_enrich_segment_analysis_change_dp` для вычисления на лету:

```python
# backend/services/customer_daily_service.py, строки 426-477
def _enrich_segment_analysis_change_dp(block: dict[str, Any]) -> dict[str, Any]:
    """Динамическое вычисление change_dp_pct для сегментов, если оно отсутствует."""
    # Для каждого сегмента (кроме первого):
    # change_dp_pct = (curr.mean_dp - prev.mean_dp) / |prev.mean_dp| * 100
```

Вызывается в:
- `list_blocks()` — для HTML
- `get_blocks_for_report()` — для PDF

### 7. Исправлена ширина таблицы в PDF (tabularx)

Таблица точек перелома в PDF не занимала полную ширину страницы и имела пустую колонку.
Исправлено: первая колонка (дата) изменена с `l` на `X` для растягивания:

```latex
% backend/templates/latex/_attached_blocks.tex, строка ~1582
% Было: |l|c|c|r|r|
% Стало: |X|c|c|r|r|
\begin{tabularx}{\textwidth}{|X|c|c|r|r|}
```

### 8. Исправлено расширение оси X графиков под маски

При анализе периода июнь 2026, графики отображали ось X начиная с мая из-за
маски "Перекл. ГСП", которая начиналась раньше периода данных.

**Причина:** Plotly автоматически расширяет `xaxis.range` под все shapes (включая маски).

**Решение:** Явно задан `xaxis.range` на основе дат данных:

```javascript
// backend/static/js/chapter_render.js
const xRange = dates.length >= 2 ? [dates[0], dates[dates.length - 1]] : null;
// ...
Plotly.newPlot(el, traces, {
  ...layout,
  xaxis: xRange ? { range: xRange } : {},
  // ...
}, cfg);
```

Исправлено в функциях:
- `_renderPeriodSnapshotCharts` (строки ~1020-1080)
- `_renderObservationBlockCharts` (строки ~3327-3400)
- `_renderAdaptationCharts` (строки ~6155-6320)

## Изменённые файлы

| Файл | Изменение |
|------|-----------|
| `backend/static/js/chapter_render.js` | +тоггл `changepoints`, +рендер таблицы, +fallback `segments`, +xaxis.range fix |
| `backend/services/segment_analysis_service.py` | +маппинг `change_q_pct` → `change_pct` |
| `backend/services/customer_daily_service.py` | +`_enrich_segment_analysis_change_dp()` для динамического вычисления ΔΔP |
| `backend/templates/latex/_attached_blocks.tex` | tabularx: `l` → `X` для ширины таблицы |

## Тестирование

### Проверка HTML

1. Открыть страницу с `segment_analysis` блоком
2. Включить тоггл "🔻 Таблица точек перелома (ΔQ, ΔΔP)"
3. Таблица должна отобразиться с колонками: Дата, CP, Тип, ΔQ, ΔΔP
4. Значения ΔQ и ΔΔP должны отображаться (не "—") для сегментов с предшествующим сегментом

### Возможные причины "—" в колонке ΔΔP

1. **Первый сегмент:** `change_dp_pct` = null, т.к. нет предыдущего сегмента (ОЖИДАЕМО)
2. **Нет ΔP данных:** `mean_dp` предыдущего сегмента = 0 или NaN (ИСПРАВЛЕНО: проверена доступность данных)
3. **Несовпадение idx:** `cp.idx` не совпадает с `seg.start_idx` ни одного сегмента (ИСПРАВЛЕНО: fallback)
4. **Несовпадение имён:** JS искал `segments_extended`, но данные в `segments` (ИСПРАВЛЕНО: fallback)
5. **Старые блоки без change_dp_pct:** Блоки, созданные до исправления, хранят `None` в БД (ИСПРАВЛЕНО: динамическое вычисление)

## Архитектурные заметки

- Таблица переломов в `segment_analysis` параллельна таблице в `observation_segment`
- Данные берутся из разных источников: `cp_marks` vs `changepoints`
- Оба типа используют `segments_extended` для получения `change_dp_pct`
- По умолчанию тоггл `changepoints` включён (не в `_PARTS_DEFAULT_OFF`)
- Для главы Периоды нужно создавать блоки типа `segment_analysis` с заполненными `cp_marks`

### Проверка PDF таблицы

1. Собрать PDF с блоком `segment_analysis`
2. Таблица "Точки перелома" должна занимать полную ширину страницы
3. Не должно быть пустой колонки справа

### Проверка диапазона оси X

1. Создать блок с периодом июнь 2026
2. Убедиться, что маска в мае НЕ расширяет ось X графика
3. Ось X должна начинаться с первой даты данных (не с даты маски)

---

## Дополнительные исправления (2026-07-24)

### 9. Приложение 1 — новая страница + неразрывность

**Проблема:** "Приложение 1" начиналось внизу страницы, таблица переносилась на следующую.

**Решение:**
```latex
% backend/templates/latex/_attached_blocks.tex, строка ~1761
\clearpage  %# Приложение 1 всегда с новой страницы
\subsection*{Приложение~1. Суточные сводки выполненных работ на скважине}
\nopagebreak[4]  %# Заголовок неразрывен с таблицей
```

### 10. Вердикт "potential" только для Адаптации

**Проблема:** Вердикт "Нестабильный положительный эффект" (potential) отображался
в главе "Периоды", хотя его текст про "переходные процессы адаптации" не подходит.

**Решение:** Для главы "Периоды" теперь возвращается `borderline` вместо `potential`:

```javascript
// backend/static/js/chapter_render.js, строка ~207
// borderline: оптимум выше порога, средний за период ниже → показываем borderline
// (раньше было potential, но его текст подходит только для Адаптации)
if (_num(dq) && dq >= effDqGood && dqR < effDqGood) return 'borderline';
```

```python
# backend/services/adaptation_report_service.py, строка ~7825
# borderline: оптимум выше порога, средний за период ниже → показываем borderline
if dq is not None and dq >= eff_dq_good and dq_r < eff_dq_good:
    return "borderline"
```

**Редактирование вердикта вручную:** Уже есть в UI — выпадающий список "Свой текст заключения":
- `Вместо штатного` — заменяет заголовок и текст
- `Дополнительно` — добавляет абзац после
- `Только примечания` — скрывает основной текст

## Изменённые файлы (полный список)

| Файл | Изменение |
|------|-----------|
| `backend/static/js/chapter_render.js` | +тоггл changepoints, +рендер таблицы, +fallback segments, +xaxis.range fix, +verdict fix |
| `backend/services/segment_analysis_service.py` | +маппинг `change_q_pct` → `change_pct` |
| `backend/services/customer_daily_service.py` | +`_enrich_segment_analysis_change_dp()` |
| `backend/services/adaptation_report_service.py` | +verdict fix (potential → borderline для Периодов) |
| `backend/templates/latex/_attached_blocks.tex` | tabularx ширина, Приложение 1 clearpage+nopagebreak |
| `backend/templates/latex/adaptation_report.tex` | +tileRed цвет для текста "нестабильный" |

---

## Дополнительные исправления (2026-07-25)

### 11. Отсутствующий цвет tileRed в LaTeX

**Проблема:** PDF-компиляция падала с ошибкой `Undefined color 'tileRed'`.
Цвет использовался для текста "нестабильный" в бимодальном анализе давления.

**Решение:** Добавлено определение цвета:

```latex
% backend/templates/latex/adaptation_report.tex, строка 68
\definecolor{tileRed}{HTML}{DC2626}\definecolor{tileRedBg}{HTML}{FEF2F2}
```

**Контекст:** Существовали цвета `tileBlue`, `tileGreen`, `tileOrange`, `tilePurple`, `tileCyan`,
но `tileRed` отсутствовал. Используется JS-кодом для маркировки нестабильных режимов в
`pressure_spectrum` блоке (Рисунок «Анализ бимодальности»).
