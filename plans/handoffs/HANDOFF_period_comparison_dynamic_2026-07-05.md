# HANDOFF: Динамическое сравнение периодов — 2026-07-05

Дата: 2026-07-05. Тест-скважина: **well_id=17 (скв.128)**.

---

## 1. Что СДЕЛАНО

### Backend (`adaptation_report_service.py`)
- **Метрики продувок в снапшоте** (строки ~540, ~661, ~900):
  - `purge_venting_count` — количество продувок (детекция)
  - `purge_venting_hours` — время стравливания (ч)
  - `purge_buildup_hours` — время набора давления (ч)
- Данные берутся из `summary_flow` (`compute_full_flow` → `build_summary`)

### Frontend (`adaptation_wizard.html`)
- **`_prMetricsFromObj()`** (строка ~13665):
  - Добавлены: `purge_venting_count`, `purge_venting_hours`, `purge_buildup_hours`
  - Добавлены: `reagent_count`, `reagent_qty`
- **`PERIOD_PART_LABELS.period_comparison`** (строка ~13098):
  - 7 частей: intro, summary_table, purge_table, overlay_charts, purge_charts, captions, description

### Рендер (`chapter_render.js`)
- **`PCMP_ROWS`** (строка ~3363):
  - Добавлены: «Вбросов реагента, шт», «Расход реагента, л»
- **`PCMP_PURGE_ROWS`** (строка ~3376):
  - Отдельный массив для таблицы продувок
  - `PCMP_PURGE_LOWER_BETTER` — меньше = лучше для всех метрик продувок
- **`_buildPeriodComparisonHtml()`** (строка ~3415):
  - Отдельная таблица продувок (красный фон `#fef2f2`, border `#fecaca`)
  - 2 новых графика продувок: `prcmp-${bid}-purge-cnt`, `prcmp-${bid}-purge-q`
- **`_renderPeriodComparisonCharts()`** (строка ~3527):
  - Рендер 5 графиков: Q, ΔP, downtime + purge-cnt + purge-q (stacked bar)
- **`PART_LABELS.period_comparison`** (строка ~245):
  - 7 частей с паритетом wizard

---

## 2. Архитектура сравнения

### Динамическая загрузка источников (`_prBuildCmpSources`)
Уже была реализована. Источники:
1. **Текущий период** — `_prLastResult.adaptation` + `optimal`
2. **Baselines API** — B1 (customer), B2 (observation)
3. **Сохранённый блок адаптации** — `adaptation_period_analysis` (chapter='adaptation')
4. **Другие period-отчёты** — `/api/period-report/{well}/list` → snapshot

### Структура снапшота `period_comparison`
```javascript
{
  _v: 'period_comparison_v1',
  current: { label, sublabel, metrics },
  targets: [{ key, label, sublabel, metrics }, ...]
}
```

### Метрики (`metrics`)
```javascript
{
  q_median, q_avg, dp_median,
  p_tube_median, p_line_median,
  utilization_pct, downtime_hours,
  reagent_count, reagent_qty,           // NEW
  purge_venting_count,                   // NEW
  purge_venting_hours, purge_buildup_hours  // NEW
}
```

---

## 3. UI/UX

### Таблицы (2 шт)
1. **Основная** — 9 строк (Q×2, ΔP, P×2, КИВ, простой, реагенты×2)
2. **Продувки** — 3 строки (количество, стравливание, набор), красный фон

### Графики (5 шт)
1. ⛽ Дебит Q (bar)
2. 📉 Перепад ΔP (bar)
3. ⏱ Простой (bar)
4. 🌬️ Количество продувок (bar)
5. ⏱ Качество продувок (stacked bar: стравливание + набор давления)

### Части блока (parts)
- `intro` — введение
- `summary_table` — основная таблица
- `purge_table` — таблица продувок
- `overlay_charts` — графики Q/ΔP/простой
- `purge_charts` — графики продувок
- `captions` — подписи
- `description` — заключение

---

## 4. TODO: PDF-паритет

### `adaptation_report_service.py`
- Обновить `_format_period_comparison()`:
  - Добавить `purge_rows` (таблица продувок)
  - Добавить `cmp_purge_charts` (id для Plotly)

### `templates/latex/_attached_blocks.tex`
- Ветка `period_comparison`:
  - Таблица продувок (3 строки)
  - Графики `prcmp-{id}-purge-cnt`, `prcmp-{id}-purge-q`

### `services/plotly_png_service.py`
- Добавить в `PERIOD_KINDS` или расширить диспетчер:
  - `prcmp-{id}-purge-cnt`
  - `prcmp-{id}-purge-q`

---

## 5. Карта файлов

| Файл | Изменение |
|------|-----------|
| `services/adaptation_report_service.py` | `collect_stage_stats` += purge metrics |
| `templates/adaptation_wizard.html` | `_prMetricsFromObj` + `PERIOD_PART_LABELS` |
| `static/js/chapter_render.js` | `PCMP_ROWS`, `PCMP_PURGE_ROWS`, HTML builder, chart renderer, `PART_LABELS` |

---

## 6. Verify-критерии

1. **HTML**: Шаг 8 → «Оценка эффективности» → отметить источники → «Построить»:
   - Основная таблица (9 строк) ✓
   - Таблица продувок (3 строки, красный фон) — если есть данные ✓
   - 5 графиков (Q, ΔP, простой, кол-во продувок, качество продувок) ✓
2. **PDF**: (TODO) Собрать PDF chapter='period', сверить набор таблиц/графиков

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
