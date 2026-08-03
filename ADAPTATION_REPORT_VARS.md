# СВОДНЫЙ ОТЧЁТ: Переменные и связи Отчёта Адаптации

> Автоматически собранный документ. Все переменные и связи для вкладки "Сборка".

---

## 1. ИСТОЧНИКИ ДАННЫХ (откуда берутся переменные)

| Шаг | Название | Что даёт | Основные переменные |
|-----|----------|----------|---------------------|
| **Step 2** | Заказчик (B1) | Базовый период, данные УзКорГаз | `customer_chapter.periods[]` |
| **Step 3** | Наблюдение (B2) | Этап наблюдения | `observation.*`, `observation_blocks[]` |
| **Step 5** | Адаптация (R) | Этап адаптации + оптимум | `adaptation.*`, `optimal_regime.*`, `adaptation_blocks[]` |
| **Step 6** | Сводное сравнение | Дельты между этапами | `comparison.*`, `comparison_charts.*` |

---

## 2. ВСЕ ПЕРЕМЕННЫЕ ПО РАЗДЕЛАМ

### 2.1. WELL (Скважина) — Step 1
```
well.number              - номер скважины
well.name                - наименование
well.horizon             - пласт/горизонт
well.choke_mm            - диаметр штуцера
well.map_chart_path      - путь к карте расположения
well.choke_history[]     - история изменения штуцера
  .data_as_of            - дата
  .choke_mm              - диаметр

well.construction.*      - конструкция скважины:
  .prod_casing_diam_mm   - диаметр экспл. колонны
  .prod_casing_depth_m   - глубина спуска колонны
  .current_bottomhole_m  - текущий забой
  .tubing_diam_mm        - диаметр НКТ
  .tubing_shoe_depth_m   - глубина башмака НКТ
  .packer_depth_m        - глубина пакера
  .adapter_depth_m       - глубина переводника
  .pattern_stuck_depth_m - глубина непрохода шаблона
  .data_as_of            - дата актуализации
```

### 2.2. CUSTOMER_CHAPTER (Заказчик) — Step 2
```
customer_chapter.periods[]            - массив периодов
  .period_from                        - начало периода
  .period_to                          - конец периода
  .days_count                         - кол-во дней
  .justification_tex                  - обоснование выбора
  .prefix_note_tex                    - примечание (префикс)
  .suffix_note_tex                    - примечание (суффикс)
  .description_tex                    - описание
  .period_summary                     - краткая сводка

  # Метрики периода:
  .q_total_avg                        - Q общий, среднее
  .q_total_median                     - Q общий, медиана
  .q_working_avg                      - Q рабочий, среднее
  .q_working_median                   - Q рабочий, медиана
  .dp_avg                             - ΔP среднее
  .dp_median                          - ΔP медиана
  .p_wellhead_median                  - P устье (медиана)
  .p_flowline_median                  - P шлейф (медиана)
  .shutdown_min_total                 - простой (минут)
  .shutdown_days_count                - дней с простоем

  .charts[]                           - графики периода
    .path                             - путь к файлу
    .label                            - подпись
    .caption                          - описание

  .stats[]                            - статистика
    .label, .n, .mean, .std, .min, .median, .max

  .monthly_stats[]                    - помесячная агрегация
    .month_label, .days
    .mean_q_total, .median_q_total
    .mean_q_working, .median_q_working
    .mean_dp, .median_dp
    .trend_q_total, .trend_dp

  .strict_compare                     - сравнение УзКорГаз vs LoRa
    .days, .dates_from, .dates_to
    .rows[]: label, cust_mean, cust_median, our_mean, our_median, delta_mean, delta_median

customer_chapter.comparisons[]        - блоки сравнения участков
  .title, .metric_label, .method_label
  .prefix_note_tex, .suffix_note_tex
  .comment
  .segments[]: letter, source, duration, n, mean_fmt, median_fmt, slope_h_fmt, slope_d_fmt, arrow
  .chart_path

customer_chapter.segment_blocks[]     - блоки сегментного анализа
  .title, .well_number
  .date_from, .date_to
  .segments_rows, .n_points
  .chart_q_path
  .prefix_note_tex, .suffix_note_tex

customer_chapter.regime_blocks[]      - блоки оценки режима (роза критериев)
  .title, .well_number
  .period_from, .period_to, .period_days
  .choke_mm_fmt, .mode_label, .history_windows
  .score_fmt, .comment
  .chart_rose_path, .chart_contrib_path
  .metrics_rows[]: label, current_fmt, history_fmt, unit, rank_fmt, weight_fmt, actual_fmt, zone
```

### 2.3. OBSERVATION (Наблюдение B2) — Step 3
```
observation.date_from               - начало периода
observation.date_to                 - конец периода
observation.duration_days           - длительность
observation.duration_label          - "XX сут."
observation.choke_label             - штуцер

observation.description             - описание этапа
observation.narrative               - текстовый анализ
observation.intro.intro_text        - вводный текст

# Метрики давления:
observation.p_tube_median           - P трубное (медиана)
observation.p_tube_median_fmt       - форматированное
observation.p_line_median           - P линейное (медиана)
observation.p_line_median_fmt       - форматированное
observation.dp_median               - ΔP (медиана)
observation.dp_median_fmt           - форматированное
observation.dp_trend_fmt            - тренд ΔP

# Метрики дебита:
observation.flow_median             - Q медианный
observation.flow_median_fmt         - форматированное
observation.flow_avg                - Q средний
observation.flow_avg_fmt            - форматированное
observation.flow_cumulative         - накопленная добыча
observation.flow_cumulative_fmt     - форматированное
observation.q_min_fmt               - Q минимум
observation.q_max_fmt               - Q максимум

# Время работы:
observation.working_hours_fmt       - часов в работе
observation.utilization_pct_fmt     - КИВ (%)
observation.downtime_hours_fmt      - часов простоя
observation.downtime_loss_fmt       - потери от простоя

# События:
observation.purge_count             - кол-во продувок
observation.reagent_count           - кол-во вбросов
observation.reagent_qty_fmt         - объём реагентов
observation.reagents[]: name, count, total_qty_fmt

# Датчики:
observation.sensors[]: serial, label, position_label, installed_at_fmt

# Графики:
observation.combined_chart_path     - комбинированный график
observation.pressure_chart_path     - график давления
observation.dp_chart_path           - график ΔP
observation.flow_chart_path         - график дебита
observation.chart_path              - основной график (для HTML)

# Блоки главы Наблюдение:
observation_blocks[]                - массив блоков
  .title                            - заголовок
  .date_from, .date_to              - период
  .days                             - длительность
  .is_b2                            - флаг базового B2
  .latex_content                    - готовый LaTeX

  # Метрики блока:
  .q_total_avg_fmt, .q_total_median_fmt
  .q_working_avg_fmt, .q_working_median_fmt
  .dp_avg_fmt, .dp_median_fmt
  .p_wellhead_avg_fmt, .p_wellhead_median_fmt
  .p_flowline_avg_fmt, .p_flowline_median_fmt
  .utilization_pct_fmt
  .working_hours_fmt
  .shutdown_min_total, .shutdown_hours_fmt
  .purge_count, .reagent_count

  # Графики блока:
  .chart_pressures, .chart_dp, .chart_flow

# Сравнение B2 vs B1:
obs_vs_baseline.baseline.*          - данные базового периода
obs_vs_baseline.customer.*          - дельты:
  .delta_q_med, .delta_q_med_pct
  .delta_dp_med, .delta_dp_med_pct
  .delta_p_tube_med, .delta_p_tube_med_pct
  .delta_p_line_med, .delta_p_line_med_pct
  .delta_downtime, .delta_downtime_pct

# Tile для B2:
b2_tile.name, .period_from, .period_to, .days, .notes
b2_tile.q_total_avg_fmt, .q_total_median_fmt
b2_tile.q_working_avg_fmt, .q_working_median_fmt
b2_tile.dp_avg_fmt, .dp_median_fmt
b2_tile.p_wellhead_median_fmt, .p_flowline_median_fmt
b2_tile.shutdown_min_total, .shutdown_hours_fmt
b2_tile.chart_pressures, .chart_dp, .chart_flow
```

### 2.4. ADAPTATION (Адаптация R) — Step 5
```
adaptation.date_from                - начало периода
adaptation.date_to                  - конец периода
adaptation.duration_days            - длительность
adaptation.duration_label           - "XX сут."
adaptation.choke_label              - штуцер
adaptation.description              - описание этапа
adaptation.narrative                - текстовый анализ

# Метрики давления (аналогично observation):
adaptation.p_tube_median_fmt
adaptation.p_line_median_fmt
adaptation.dp_median_fmt
adaptation.dp_trend_fmt

# Метрики дебита:
adaptation.flow_median_fmt
adaptation.flow_avg_fmt
adaptation.flow_cumulative_fmt
adaptation.q_min_fmt, .q_max_fmt

# Время работы:
adaptation.working_hours_fmt
adaptation.utilization_pct_fmt
adaptation.downtime_hours_fmt
adaptation.downtime_loss_fmt

# События:
adaptation.purge_count
adaptation.reagent_count
adaptation.reagent_qty_fmt
adaptation.reagents[]: name, count, total_qty_fmt

# Графики:
adaptation.combined_chart_path
adaptation.pressure_chart_path
adaptation.dp_chart_path
adaptation.flow_chart_path
adaptation.chart_path               - основной график (для HTML)

# Блоки главы Адаптация:
adaptation_blocks[]                 - массив блоков
  .kind                             - тип блока (см. ниже)
  .title                            - заголовок
  .latex_content                    - готовый LaTeX (если есть)

  # Для kind=adaptation_period_analysis:
  .date_from, .date_to
  .adapt_duration_days
  .adapt_working_hours_fmt
  .adapt_utilization_fmt
  .comment, .intro_text, .narrative

  .chart_pressures, .chart_dp, .chart_flow
  .segment_chart_path
  .segment_cp_count, .segment_summary
  .changepoints[]: tag, date

  .events_count
  .events[]: ts, type, label, qty, p_tube, p_line
  .reagent_count_ev, .reagent_qty_sum
  .purge_count_ev

  # Сравнение B2 → R:
  .obs_flow_median_fmt, .adapt_flow_median_fmt, .delta_flow_median_fmt, .delta_flow_median_pct
  .obs_dp_median_fmt, .adapt_dp_median_fmt, .delta_dp_fmt, .delta_dp_pct
  ... (аналогичные для p_tube, p_line, utilization, purge_count, reagent_count)

  # Карточка 4-х периодов (R, R★, B2, B1):
  .adapt_*, .opt_*, .obs_*, .b1_* (все метрики)

  # Тренды:
  .q_trend_dir, .q_trend_slope_fmt, .q_trend_sig
  .dp_trend_dir, .dp_trend_slope_fmt
  .p_tube_trend_dir, .p_tube_trend_slope_fmt
  .p_line_trend_dir, .p_line_trend_slope_fmt

  # Окно R★:
  .opt_date_from, .opt_date_to, .opt_duration_label, .opt_score_fmt
  .opt_flow_median_fmt, .opt_dp_median_fmt

  # Для kind=optimal_window:
  .regime_from, .regime_to, .duration_label
  .p_tube_median_fmt, .p_line_median_fmt, .dp_median_fmt
  .flow_median_fmt, .flow_avg_fmt
  .utilization_pct_fmt, .score_fmt

  # Для kind=reagent_irv_summary:
  .injections_total, .irv_count
  .best_reagent
  .reagent_scores[]: name, score_fmt

  # Для kind=adaptation_segment_analysis:
  .well_number, .n_points
  .segments_rows[]: num, period_tex, days, q_total_fmt, q_working_fmt, slope_fmt, change_fmt_tex, shutdown_fmt, working_fmt, p_flowline_fmt, p_wellhead_fmt, dp_fmt, type_tex
  .chart_q_path
  .segment_notes[], .key_findings[], .recommendations[], .bullets[]
  .dual_summary_tex.*

  # Для kind=adaptation_comparison:
  .period_from, .period_to
  .summary: days_matched, days_total, sensor_q_avg, customer_q_avg, delta_q_avg, delta_q_pct, sensor_dp_avg, customer_dp_avg, delta_dp_avg, delta_dp_pct
  .rows[]: date, sensor_q, customer_q, delta_q, sensor_dp, customer_dp, delta_dp
  .total_rows, .conclusion
```

### 2.5. OPTIMAL_REGIME (Оптимальный режим R★)
```
optimal_regime.date_from            - начало окна
optimal_regime.date_to              - конец окна
optimal_regime.duration_label       - длительность

optimal_regime.p_tube_median_fmt    - P трубное
optimal_regime.p_line_median_fmt    - P линейное
optimal_regime.dp_median_fmt        - ΔP

optimal_regime.flow_median_fmt      - Q медианный
optimal_regime.flow_avg_fmt         - Q средний
optimal_regime.q_min_fmt            - Q минимум
optimal_regime.q_max_fmt            - Q максимум
optimal_regime.flow_cumulative_fmt  - накопленная добыча

optimal_regime.utilization_pct_fmt  - КИВ (%)
optimal_regime.purge_count          - продувок
optimal_regime.reagent_count        - вбросов

optimal_regime.score_fmt            - Score (0-100)
optimal_regime.narrative            - текстовый анализ
optimal_regime.combined_chart_path  - график
```

### 2.6. COMPARISON (Сравнение B2 vs R) — Step 6
```
comparison.delta_p_tube             - Δ P трубное (число)
comparison.delta_p_tube_fmt         - форматированное
comparison.delta_p_tube_pct_fmt     - в процентах

comparison.delta_p_line_fmt         - Δ P линейное
comparison.delta_p_line_pct_fmt

comparison.delta_dp                 - Δ ΔP (число)
comparison.delta_dp_fmt             - форматированное
comparison.delta_dp_pct_fmt         - в процентах

comparison.delta_flow_median        - Δ Q медиана (число)
comparison.delta_flow_median_fmt    - форматированное
comparison.delta_flow_median_pct_fmt- в процентах

comparison.delta_flow_avg_fmt       - Δ Q среднее
comparison.delta_flow_avg_pct_fmt

comparison.delta_utilization_pct    - Δ КИВ (число)
comparison.delta_utilization_pct_fmt- форматированное

comparison.delta_purge_count_fmt    - Δ продувок

# Сравнение R vs R★:
comparison_optimal.*                - аналогичные поля
```

### 2.7. COMPARISON_CHARTS (Графики сравнения)
```
comparison_charts.pressure_obs      - P наблюдение
comparison_charts.pressure_adapt    - P адаптация
comparison_charts.dp_obs            - ΔP наблюдение
comparison_charts.dp_adapt          - ΔP адаптация
comparison_charts.flow_obs          - Q наблюдение
comparison_charts.flow_adapt        - Q адаптация
```

### 2.8. REAGENT_EFFECTIVENESS (Эффективность реагентов)
```
reagent_effectiveness.injections_total   - всего вбросов
reagent_effectiveness.irv_count          - всего ИРВ
reagent_effectiveness.valid_irv_count    - валидных ИРВ

reagent_effectiveness.best_reagent       - лучший реагент
  .reagent                               - название
  .score                                 - Score
  .level_name                            - уровень

reagent_effectiveness.summary[]          - сводка по реагентам
  .reagent                               - название
  .choke_mm                              - штуцер
  .irv_count                             - кол-во ИРВ
  .valid_irv_count                       - валидных
  .score                                 - Score
  .level_name                            - уровень
  .median_q_per_unit                     - Q на ед. реагента
  .median_dp_gain                        - прирост ΔP
  .median_effect_hours                   - длительность эффекта
```

### 2.9. СЛУЖЕБНЫЕ ПЕРЕМЕННЫЕ
```
doc_number                          - номер документа
generated_at                        - дата генерации
warnings[]                          - предупреждения
conclusions[]                       - выводы
include_sections.*                  - флаги включения секций
```

---

## 3. INCLUDE_SECTIONS (Управление видимостью)

Эти флаги контролируют, какие секции включаются в отчёт:

```python
include_sections = {
    # Титульный блок
    "title_meta_table": True,      # Шапка с номером/датами
    "warnings_list": True,         # Предупреждения

    # §1. Технические данные (well)
    "well_info": True,
    "well_summary_table": True,    # Табл. сводных параметров
    "well_location_map": True,     # Карта расположения
    "well_construction_table": True,  # Конструкция скважины

    # §2. Заказчик (customer_chapter)
    "customer_data": True,
    "customer_describe_table": True,  # Статистика периода

    # §3. Наблюдение (observation)
    "observation": True,
    "obs_period_description": True,   # Описание периода
    "obs_working_params_table": True, # Рабочие параметры
    "obs_combined_chart": True,       # График

    # §4. Адаптация (adaptation)
    "adaptation": True,
    "adapt_period_description": True,
    "adapt_working_params_table": True,
    "adapt_combined_chart": True,
    "optimal_window_table": True,     # Таблица R★

    # §5. Графики сравнения (comparison_charts)
    "charts_compare": True,
    "cmp_pressure_pair": True,
    "cmp_dp_pair": True,
    "cmp_flow_pair": True,

    # §6. Сводное сравнение (comparison)
    "comparison": True,
    "summary_comparison_table": True,
    "conclusions_list": True,

    # Подписи
    "signatures_table": True
}
```

---

## 4. KINDS БЛОКОВ (для Step 7 — Сборка)

| Kind | Глава | Источник (Step) | Описание |
|------|-------|-----------------|----------|
| `chapter_intro` | Заказчик | 2 | Введение главы |
| `period_analysis` | Заказчик | 2 | Анализ периода B1 |
| `baseline` | Заказчик | 2 | Базовый период |
| `comparison` | Заказчик | 2 | Сравнение участков |
| `criteria_rose` | Заказчик | 2 | Роза критериев |
| `segment_analysis` | Заказчик | 2 | Сегментный анализ |
| `observation_analysis` | Наблюдение | 3 | Анализ блока B2 |
| `segment_comparison` | Наблюдение | 3 | Сравнение сегментов |
| `adaptation_period_analysis` | Адаптация | 5 | Анализ периода R |
| `optimal_window` | Адаптация | 5 | Окно R★ |
| `reagent_irv_summary` | Адаптация | 5 | ИРВ и реагенты |
| `adaptation_comparison` | Адаптация | 5 | Сравнение LoRa vs УзКорГаз |
| `adaptation_segment_analysis` | Адаптация | 5 | Сегментный анализ R |

---

## 5. СВЯЗИ МЕЖДУ СЕРВИСАМИ

```
adaptation_report_service.py (4700 строк) — ЯДРО
    │
    ├─── customer_daily_service.py     ↔48 (сильнейшая связь)
    │      └── customer_chapter.periods[]
    │      └── _live_flow_daily()
    │      └── _load_masked_daily_pressure()
    │
    ├─── observation_chapter_renderer.py  ↔22
    │      └── observation_blocks[]
    │      └── рендер LaTeX для B2
    │
    ├─── daily_report_service.py
    │      └── build_well_day_data()
    │      └── _render_pressure_chart()
    │
    ├─── block_chart_renderer.py
    │      └── render_baseline_tile_charts()
    │      └── render_adaptation_charts_from_snapshot()
    │
    └─── reagent_effectiveness_service.py
           └── reagent_effectiveness.*
```

---

## 6. API ENDPOINTS

```
# Генерация данных
GET  /api/adaptation-report/preview
     → возвращает HTML/PDF + все переменные

POST /api/adaptation-report/generate
     → body: { well_id, observation_from, observation_to, adaptation_from, adaptation_to, include_sections }

# Блоки
GET  /api/customer-daily/blocks?well_id=X&kinds=Y
     → возвращает blocks[] по kinds

POST /api/customer-daily/blocks
     → создаёт блок (kind, params, well_id, ...)

# Статистика периодов
GET  /api/adaptation-report/stage-stats
     → collect_stage_stats() → метрики периода
```

---

## 7. ФАЙЛЫ СИСТЕМЫ

| Файл | Описание |
|------|----------|
| `backend/services/adaptation_report_service.py` | Ядро: сбор данных, агрегация, LaTeX |
| `backend/routers/adaptation_report.py` | API endpoints + preview |
| `backend/templates/adaptation_wizard.html` | UI визард (7 шагов) |
| `backend/templates/adaptation_report_preview.html` | HTML-превью |
| `backend/templates/latex/adaptation_report.tex` | LaTeX-шаблон PDF |
| `backend/services/customer_daily_service.py` | Данные заказчика |
| `backend/services/observation_chapter_renderer.py` | Рендер блоков B2 |
| `backend/services/block_chart_renderer.py` | Рендер графиков |

---

## 8. ДЛЯ ШАГА 7 (Сборка)

Чтобы Step 7 показывал актуальные данные с галочками:

1. **Загрузка блоков**: запросить `/api/customer-daily/blocks` с `kinds=` для всех kinds из таблицы выше
2. **Проверка доступности**: для каждого блока проверить, есть ли данные на соответствующем шаге
3. **include_sections**: управляет видимостью секций в PDF
4. **Галочки**: каждая галочка = ключ в `include_sections`

---

*Документ сгенерирован автоматически.*
