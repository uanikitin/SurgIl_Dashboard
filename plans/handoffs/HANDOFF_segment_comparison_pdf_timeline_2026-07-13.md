# HANDOFF: Timeline-график segment_comparison в PDF — 2026-07-13

Дата: 2026-07-13. Тест-скважина: **well_id=17 (скв.128)**.

---

## 1. Проблема

**Симптом:** Блок `segment_comparison` (вкладка «Периоды», Шаг 8 мастера) — timeline-график «Выбранные участки» отображается в HTML, но отсутствует в PDF.

**Причина:** LaTeX-шаблон `_attached_blocks.tex` не искал timeline-график в `plotly_charts` — использовал только `ab.chart_path` (matplotlib), который для wz3cmp_v1 формата не генерируется.

---

## 2. Что СДЕЛАНО

### `backend/templates/latex/_attached_blocks.tex`

**Для kind `adaptation_comparison`** (wz3cmp_v1 формат):
- Добавлен lookup timeline-графика:
  ```latex
  \BLOCK{ set k_timeline = 'segcmp-' ~ ab.block_id ~ '-timeline' }
  \BLOCK{ if plotly_charts.get(k_timeline) }
  \includegraphics[width=\textwidth,height=0.22\textheight,keepaspectratio]{\VAR{plotly_charts[k_timeline]}}
  \BLOCK{ endif }
  ```
- Добавлен lookup comparison-графика с fallback на matplotlib:
  ```latex
  \BLOCK{ set k_cmpchart = 'segcmp-' ~ ab.block_id ~ '-cmpchart' }
  \BLOCK{ if plotly_charts.get(k_cmpchart) }
  \includegraphics[...]{\VAR{plotly_charts[k_cmpchart]}}
  \BLOCK{ elif ab.chart_path }
  \includegraphics[...]{\VAR{ab.chart_path}}
  \BLOCK{ endif }
  ```

**Для kind `segment_comparison`** (legacy формат):
- Аналогичные lookups для timeline и cmpchart

---

## 3. Архитектура

### ID графиков Plotly
- Timeline: `segcmp-{block_id}-timeline` — полная кривая с цветными зонами участков
- Comparison: `segcmp-{block_id}-cmpchart` — столбчатый график сравнения метрик

### Поток данных
1. `chapter_render.js` → `_buildCmpSegsTimelineHtml()` → создаёт div с id `segcmp-{id}-timeline`
2. `plotly_png_service.py` → `render_chart_pngs()` → headless Chromium снимает `.js-plotly-plot` в PNG
3. `adaptation_report.py` → передаёт `plotly_charts={chart_id: png_path}` в шаблон
4. `_attached_blocks.tex` → lookup по ключу `segcmp-{block_id}-timeline` → `\includegraphics`

### Конверсия kind
`_format_period_block()` (adaptation_report_service.py:7476-7487):
- `segment_comparison` с `wz3cmp_v1` → `adaptation_comparison` kind
- `block_id` берётся из `b.get("id")`

---

## 4. Verify-критерии

1. **HTML**: Шаг 8 → «Сравнение участков» → timeline-график с цветными зонами ✓
2. **PDF**: Собрать PDF chapter='period' → timeline-график присутствует ✓
3. **PARITY**: HTML и PDF содержат одинаковые графики ✓

---

## 5. Карта файлов

| Файл | Изменение |
|------|-----------|
| `templates/latex/_attached_blocks.tex` | Lookup `plotly_charts[k_timeline]` и `plotly_charts[k_cmpchart]` |

---

## 6. Связанные файлы (не изменялись)

| Файл | Роль |
|------|------|
| `services/plotly_png_service.py` | `segment_comparison` уже в `PERIOD_KINDS` |
| `static/js/chapter_render.js` | `_buildCmpSegsTimelineHtml()` создаёт timeline div |
| `services/adaptation_report_service.py` | `_format_period_block()` конверсия kind |

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
