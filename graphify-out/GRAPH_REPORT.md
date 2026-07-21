# Graph Report - /Users/volodymyrnikitin/Documents/PythonFiles/SurgIl_Dashboard  (2026-07-14)

## Corpus Check
- Large corpus: 573 files · ~1,730,878 words. Semantic extraction will be expensive (many Claude tokens). Consider running on a subfolder.

## Summary
- 1363 nodes · 2840 edges · 102 communities (61 shown, 41 thin omitted)
- Extraction: 95% EXTRACTED · 5% INFERRED · 0% AMBIGUOUS · INFERRED: 129 edges (avg confidence: 0.69)
- Token cost: 0 input · 0 output

## Community Hubs (Navigation)
- [[_COMMUNITY_Reagent Effectiveness|Reagent Effectiveness]]
- [[_COMMUNITY_Segment Analysis|Segment Analysis]]
- [[_COMMUNITY_Pressure Spectrum|Pressure Spectrum]]
- [[_COMMUNITY_Adaptation Report|Adaptation Report]]
- [[_COMMUNITY_Financial Acts|Financial Acts]]
- [[_COMMUNITY_Document Generator|Document Generator]]
- [[_COMMUNITY_Work Plan Service|Work Plan Service]]
- [[_COMMUNITY_Chapter Render JS|Chapter Render JS]]
- [[_COMMUNITY_Segment Blocks Widget|Segment Blocks Widget]]
- [[_COMMUNITY_Observation Widget|Observation Widget]]
- [[_COMMUNITY_CMP Segments JS|CMP Segments JS]]
- [[_COMMUNITY_Reagent Analysis JS|Reagent Analysis JS]]
- [[_COMMUNITY_Pressure Spectrum JS|Pressure Spectrum JS]]
- [[_COMMUNITY_Community 13|Community 13]]
- [[_COMMUNITY_Community 14|Community 14]]
- [[_COMMUNITY_Community 15|Community 15]]
- [[_COMMUNITY_Community 16|Community 16]]
- [[_COMMUNITY_Community 17|Community 17]]
- [[_COMMUNITY_Community 18|Community 18]]
- [[_COMMUNITY_Community 19|Community 19]]
- [[_COMMUNITY_Community 20|Community 20]]
- [[_COMMUNITY_Community 21|Community 21]]
- [[_COMMUNITY_Community 22|Community 22]]
- [[_COMMUNITY_Community 23|Community 23]]
- [[_COMMUNITY_Community 24|Community 24]]
- [[_COMMUNITY_Community 25|Community 25]]
- [[_COMMUNITY_Community 26|Community 26]]
- [[_COMMUNITY_Community 27|Community 27]]
- [[_COMMUNITY_Community 28|Community 28]]
- [[_COMMUNITY_Community 29|Community 29]]
- [[_COMMUNITY_Community 30|Community 30]]
- [[_COMMUNITY_Community 31|Community 31]]
- [[_COMMUNITY_Community 32|Community 32]]
- [[_COMMUNITY_Community 33|Community 33]]
- [[_COMMUNITY_Community 34|Community 34]]
- [[_COMMUNITY_Community 35|Community 35]]
- [[_COMMUNITY_Community 36|Community 36]]
- [[_COMMUNITY_Community 37|Community 37]]
- [[_COMMUNITY_Community 38|Community 38]]
- [[_COMMUNITY_Community 39|Community 39]]
- [[_COMMUNITY_Community 40|Community 40]]
- [[_COMMUNITY_Community 41|Community 41]]
- [[_COMMUNITY_Community 42|Community 42]]
- [[_COMMUNITY_Community 43|Community 43]]
- [[_COMMUNITY_Community 44|Community 44]]
- [[_COMMUNITY_Community 45|Community 45]]
- [[_COMMUNITY_Community 46|Community 46]]
- [[_COMMUNITY_Community 48|Community 48]]
- [[_COMMUNITY_Community 50|Community 50]]
- [[_COMMUNITY_Community 51|Community 51]]
- [[_COMMUNITY_Community 52|Community 52]]
- [[_COMMUNITY_Community 56|Community 56]]
- [[_COMMUNITY_Community 57|Community 57]]
- [[_COMMUNITY_Community 58|Community 58]]
- [[_COMMUNITY_Community 59|Community 59]]
- [[_COMMUNITY_Community 60|Community 60]]
- [[_COMMUNITY_Community 61|Community 61]]
- [[_COMMUNITY_Community 62|Community 62]]
- [[_COMMUNITY_Community 63|Community 63]]
- [[_COMMUNITY_Community 65|Community 65]]
- [[_COMMUNITY_Community 66|Community 66]]
- [[_COMMUNITY_Community 69|Community 69]]
- [[_COMMUNITY_Community 70|Community 70]]
- [[_COMMUNITY_Community 71|Community 71]]
- [[_COMMUNITY_Community 72|Community 72]]
- [[_COMMUNITY_Community 73|Community 73]]
- [[_COMMUNITY_Community 75|Community 75]]
- [[_COMMUNITY_Community 76|Community 76]]
- [[_COMMUNITY_Community 77|Community 77]]
- [[_COMMUNITY_Community 78|Community 78]]
- [[_COMMUNITY_Community 79|Community 79]]
- [[_COMMUNITY_Community 80|Community 80]]
- [[_COMMUNITY_Community 81|Community 81]]
- [[_COMMUNITY_Community 82|Community 82]]
- [[_COMMUNITY_Community 83|Community 83]]
- [[_COMMUNITY_Community 84|Community 84]]
- [[_COMMUNITY_Community 85|Community 85]]
- [[_COMMUNITY_Community 86|Community 86]]
- [[_COMMUNITY_Community 87|Community 87]]
- [[_COMMUNITY_Community 88|Community 88]]
- [[_COMMUNITY_Community 89|Community 89]]
- [[_COMMUNITY_Community 90|Community 90]]
- [[_COMMUNITY_Community 91|Community 91]]
- [[_COMMUNITY_Community 92|Community 92]]
- [[_COMMUNITY_Community 93|Community 93]]
- [[_COMMUNITY_Community 94|Community 94]]
- [[_COMMUNITY_Community 95|Community 95]]
- [[_COMMUNITY_Community 96|Community 96]]

## God Nodes (most connected - your core abstractions)
1. `collect_report_data()` - 49 edges
2. `ReagentCatalog` - 42 edges
3. `str` - 41 edges
4. `Session` - 41 edges
5. `DocumentGenerator` - 37 edges
6. `timedelta` - 35 edges
7. `int` - 33 edges
8. `str` - 33 edges
9. `Session` - 29 edges
10. `analyze_reagent_effectiveness()` - 27 edges

## Surprising Connections (you probably didn't know these)
- `Reagent Effectiveness Service` --produces--> `reagent_irv_summary`  [INFERRED]
  backend/services/reagent_effectiveness_service.py → CLAUDE.md
- `PARITY_HTML_PDF` --enforced_by--> `Chapter Render JS`  [EXTRACTED]
  CLAUDE.md → backend/static/js/chapter_render.js
- `Reagent Effectiveness Service` --computes--> `IRV_Score`  [EXTRACTED]
  backend/services/reagent_effectiveness_service.py → ADAPTATION_REPORT_VARS.md
- `HANDOFF_period_comparison_dynamic` --documents--> `Chapter Render JS`  [EXTRACTED]
  /Users/volodymyrnikitin/Documents/PythonFiles/SurgIl_Dashboard/plans/handoffs/HANDOFF_period_comparison_dynamic_2026-07-05.md → backend/static/js/chapter_render.js
- `HANDOFF_segment_widget_data_rule` --documents--> `Segment Demo Router`  [EXTRACTED]
  /Users/volodymyrnikitin/Documents/PythonFiles/SurgIl_Dashboard/plans/handoffs/HANDOFF_segment_widget_data_rule_2026-07-14.md → backend/routers/segment_demo.py

## Hyperedges (group relationships)
- **Segment Analysis Pipeline** — segment_analysis_module, segment_analysis_service, segment_settings_service, customer_daily_service, segment_thresholds, pav_score [INFERRED 0.85]
- **Reagent Effectiveness Analysis Pipeline** — reagent_effectiveness_service, flow_rate_calculator, flow_rate_cleaning, pressure_mask_service, irv_metrics, reagent_score [INFERRED 0.85]
- **Document Generation System** — document_generator, financial_act_service, work_plan_service, document_model, document_item_model [INFERRED 0.85]

## Communities (102 total, 41 thin omitted)

### Community 0 - "Reagent Effectiveness"
Cohesion: 0.06
Nodes (84): DataFrame, float, int, str, bool, DataFrame, datetime, float (+76 more)

### Community 1 - "Segment Analysis"
Cohesion: 0.05
Nodes (79): bool, DataFrame, float, int, ndarray, str, _changepoint_short_tag(), _classify_segment_mode() (+71 more)

### Community 2 - "Pressure Spectrum"
Cohesion: 0.05
Nodes (74): date, datetime, int, Request, Session, str, BaseModel, adaptation_report_page() (+66 more)

### Community 3 - "Adaptation Report"
Cohesion: 0.06
Nodes (52): Document, str, int, Request, Session, str, Any, Session (+44 more)

### Community 4 - "Financial Acts"
Cohesion: 0.07
Nodes (66): api_analytics_filters(), api_consumption_by_wells(), api_create_reagent(), api_daily_consumption(), api_delete_supplies_bulk(), api_delete_supply(), api_depletion_forecast(), api_forecast_by_reagents() (+58 more)

### Community 5 - "Document Generator"
Cohesion: 0.07
Nodes (60): Any, date, datetime, float, int, Session, str, analyze_reagent_for_stage() (+52 more)

### Community 6 - "Work Plan Service"
Cohesion: 0.06
Nodes (58): bool, Path, _build_html_response(), _build_pdf_response(), _finalize_pdf_response(), _normalize_sections(), Общая реализация генерации preview-PDF.      Режимы превью:       • only_chapter, Финализация PDF после collect_report_data (вынесено из _build_pdf_response     ч (+50 more)

### Community 7 - "Chapter Render JS"
Cohesion: 0.10
Nodes (46): $(), _adaptSetupDescriptionHtml(), _buildAdaptationEffectivenessHtml(), _buildAdaptationPeriodAnalysisHtml(), buildFallbackColors(), _buildFormulasHtml(), _buildObservationBlockHtml(), _buildObsIntroSectionsHtml() (+38 more)

### Community 8 - "Segment Blocks Widget"
Cohesion: 0.06
Nodes (47): DataFrame, date, int, Request, Session, str, _aggregate_to_daily(), _aggregate_to_hourly() (+39 more)

### Community 9 - "Observation Widget"
Cohesion: 0.18
Nodes (37): float, int, Request, Session, str, _delete_documents(), financial_act_catalog(), financial_act_create() (+29 more)

### Community 10 - "CMP Segments JS"
Cohesion: 0.14
Nodes (37): date, datetime, Document, int, Session, str, Decimal, _adaptation_by_well() (+29 more)

### Community 11 - "Reagent Analysis JS"
Cohesion: 0.10
Nodes (37): Any, bool, date, int, Session, str, _apply_user_overrides(), _augment_descriptions_for_r1() (+29 more)

### Community 12 - "Pressure Spectrum JS"
Cohesion: 0.07
Nodes (35): Adaptation Report Router, CmpSegments JS, CustomerDailyService, customer_report_block, DEFAULT_SIGS, DocumentGenerator, DocumentItem Model, Document Model (+27 more)

### Community 13 - "Community 13"
Cohesion: 0.08
Nodes (23): Chapter Render JS, collect_report_data, _compute_hourly_flow(), compute_monthly_stats(), detect_optimal_windows(), events table, flow_rate/config.py, HANDOFF_pressure-spectrum-bimodal (+15 more)

### Community 14 - "Community 14"
Cohesion: 0.08
Nodes (31): bool, _format_observation_rfc_block(), _format_param_correlation(), _format_period_block(), _format_period_block_with_meta(), _format_pressure_spectrum(), _format_rose_block(), _format_segment_analysis_for_observation() (+23 more)

### Community 15 - "Community 15"
Cohesion: 0.11
Nodes (27): admin_delete_user(), admin_reagents_import(), admin_reagents_import_page(), admin_reagents_inventory_page(), admin_reagents_page(), admin_toggle_active(), admin_toggle_admin(), admin_toggle_map_access() (+19 more)

### Community 16 - "Community 16"
Cohesion: 0.11
Nodes (22): _buildReagentColorMap(), chartOpts(), esc(), fmtDt(), hideResults(), initDefaults(), _renderChartTooltip(), renderDetailCharts() (+14 more)

### Community 17 - "Community 17"
Cohesion: 0.08
Nodes (18): BER_Score, build_summary, chapter_customer, chapter_works, compute_rose, compute_stability_rose, compute_works_analysis, Flow Rate Data Access (+10 more)

### Community 18 - "Community 18"
Cohesion: 0.14
Nodes (25): Any, bool, date, float, int, ndarray, str, build_pressure_spectrum() (+17 more)

### Community 19 - "Community 19"
Cohesion: 0.18
Nodes (17): _linRegress(), _theilSen(), _wz3cmpAddSegment(), _wz3cmpAddSegmentFromDates(), _wz3cmpBuildAutoDesc(), _wz3cmpFetchSegment(), _wz3cmpLoadSourceChart(), _wz3cmpRedrawSelectionShapes() (+9 more)

### Community 20 - "Community 20"
Cohesion: 0.13
Nodes (11): Any, int, str, PressureCache, In-memory кэш для pressure chart данных.  TTL-based cache с автоматической очист, Thread-safe in-memory cache с TTL., Создать ключ кэша из параметров., Получить значение из кэша. None если не найдено или устарело. (+3 more)

### Community 21 - "Community 21"
Cohesion: 0.13
Nodes (18): admin_latest(), clear_cache(), get_cache_stats(), get_pressure_hourly(), get_pressure_latest(), get_pressure_latest_well(), get_pressure_stats(), pressure_backfill_sensors() (+10 more)

### Community 22 - "Community 22"
Cohesion: 0.26
Nodes (18): _borders(), build_header(), build_safety(), build_table11(), build_table21(), build_table31(), cell_text(), main() (+10 more)

### Community 23 - "Community 23"
Cohesion: 0.21
Nodes (17): add_well_channel(), add_well_equipment(), edit_well_channel(), edit_well_equipment(), edit_well_status(), _parse_dt_local(), str, Установка нового статуса для скважины.      - закрывает предыдущий активный стат (+9 more)

### Community 25 - "Community 25"
Cohesion: 0.18
Nodes (16): datetime, float, int, Response, _chart_from_hourly(), _chart_from_pg(), _chart_from_sqlite(), get_pressure_chart() (+8 more)

### Community 26 - "Community 26"
Cohesion: 0.15
Nodes (13): Customer Baseline Table, DPPhases Dataclass, Flow Rate Calculator, Flow Rate Cleaning, IRVMetrics Dataclass, IRVResult Dataclass, IRV_Score, Pressure Mask Service (+5 more)

### Community 27 - "Community 27"
Cohesion: 0.18
Nodes (14): api_well_baselines(), debug_well_equipment(), delete_well_note(), _fake_events_for_well(), int, Редирект с номера скважины на её ID, Зафиксированные baseline-показатели скв. для горизонтальных линий     на графика, Удаление одной заметки по скважине. (+6 more)

### Community 28 - "Community 28"
Cohesion: 0.14
Nodes (14): Request, str, admin_channels(), admin_sensors(), get_pressure_raw_nearby(), pressure_admin_page(), pressure_reassign_transfer(), pressure_refresh_status() (+6 more)

### Community 29 - "Community 29"
Cohesion: 0.18
Nodes (12): chapter_observation, observation_baseline, observation_period, observation_segment, segment_analysis, snapshot_comparisons, snapshot_diagnostics, snapshot_flags (+4 more)

### Community 30 - "Community 30"
Cohesion: 0.22
Nodes (12): get_well(), get_well_technical_data(), list_wells(), Список всех скважин.      Пока без фильтров: просто всё, что есть в таблице well, Lightweight list for navigation panel: id, number, status, status_color., Получить одну скважину по её ID.     Нужна для страницы конкретной скважины и де, Convert to float, return None for NaN/Inf (not JSON-serializable)., Технические данные скважины: конструкция, перфорация, оборудование.     Использу (+4 more)

### Community 31 - "Community 31"
Cohesion: 0.15
Nodes (13): admin_sync_wells(), admin_toggle_telegram_access(), debug_wells_sync(), delete_well_channel(), delete_well_equipment(), delete_well_status(), get_or_create_reagent(), Session (+5 more)

### Community 32 - "Community 32"
Cohesion: 0.19
Nodes (13): DataFrame, _overlay_event_markers(), Рассчитать 5 метрик для одного окна.      Индексы hourly/df_flow — UTC. w_from/w, Нанести маркеры событий:     - Вбросы реагента → треугольники-стрелки сверху оси, График P трубное / P линейное за период этапа., График ΔP за период с линией тренда., График мгновенного дебита Q(t) за период., Комбинированный график на полную страницу A4: P, ΔP, Q в столбец.      Используе (+5 more)

### Community 33 - "Community 33"
Cohesion: 0.19
Nodes (12): int, str, _autocrop(), _fetch_blocks(), _json_serial(), main(), plotly_png_service — рендер графиков главы в PNG через headless-браузер.  PDF (L, Отрисовать графики главы в PNG. Возвращает {chart_id: png_path}. (+4 more)

### Community 34 - "Community 34"
Cohesion: 0.21
Nodes (11): AUDIT_adaptation_chapter, chapter_adaptation, HANDOFF_scc_spectrum_effectiveness, adaptation_effectiveness, adaptation_period_analysis, optimal_window, pressure_spectrum, reagent_irv_summary (+3 more)

### Community 35 - "Community 35"
Cohesion: 0.23
Nodes (10): del_row(), find_para(), main(), str, Однократно: превращает реальный .docx пользователя в docxtpl-шаблон.  Вход:  /Us, Заменить текст абзаца одним run (формат первого run сохраняется)., set_para(), main() (+2 more)

### Community 36 - "Community 36"
Cohesion: 0.24
Nodes (11): admin_reagents_add_supply(), admin_reagents_inventory_add(), _form_get_str(), _get_or_create_catalog_item(), _parse_datetime_local_to_db_naive(), datetime, Безопасно достаёт строку из формы.     Поддерживает:       - обычный dict, <input type="datetime-local"> ('YYYY-MM-DDTHH:MM') -> naive datetime.     Без ti (+3 more)

### Community 37 - "Community 37"
Cohesion: 0.20
Nodes (11): admin_logins_page(), login_submit(), logout(), _now_db(), Админ-панель: сессии пользователей с фильтрами, сводкой и графиками., Страница отдельной скважины:     - данные скважины     - события по этой скважин, Конвертирует datetime из UTC в UTC+5 (время Кунграда)., Единый источник времени для записи в БД.     Возвращает NAIVE datetime в Кунград (+3 more)

### Community 38 - "Community 38"
Cohesion: 0.36
Nodes (8): $(), _psApplyOverlays(), _psCriteria(), _psDisplay(), _psFetchAvailable(), _psParts(), _psRenderCompareList(), _psRenderPreview()

### Community 39 - "Community 39"
Cohesion: 0.22
Nodes (9): _calc_daily_flow_for_tiles(), _parse_coord(), float, Обновление координат и описания скважины.      - Принимает данные из HTML-формы, Аккуратно парсим координату из строки.     Правила:     - если пусто -> None (ко, Средний суточный дебит за сегодня и вчера для списка скважин.      Использует pr, Главная страница дашборда:     - слева: список скважин с галочками     - справа:, update_well() (+1 more)

### Community 40 - "Community 40"
Cohesion: 0.22
Nodes (9): get_schedule(), Читает schedule_config.json., Сохраняет schedule_config.json., Текущее расписание автообновления., Обновить расписание автообновления.     Можно менять отдельные поля (partial upd, _read_schedule(), ScheduleUpdate, update_schedule() (+1 more)

### Community 41 - "Community 41"
Cohesion: 0.22
Nodes (8): day, end, interval_min, start, enabled, last_run, night, interval_min

### Community 42 - "Community 42"
Cohesion: 0.25
Nodes (8): admin_csv_log(), admin_overview(), admin_readings(), Обзор: статистика + все скважины с давлениями., Сырые записи из pressure.db (локальный SQLite). На Render — пусто., Журнал импорта CSV. На Render — пусто., True если локальный pressure.db содержит таблицу pressure_readings с данными., _sqlite_available()

### Community 43 - "Community 43"
Cohesion: 0.29
Nodes (5): wizard_step_1_well, wizard_step_2_customer, wizard_step_5_adaptation, wizard_step_6_comparison, wizard_step_8_period

### Community 44 - "Community 44"
Cohesion: 0.40
Nodes (5): bool, pressure_reassign(), pressure_refresh(), Запустить пайплайн обновления давлений.     POST /api/pressure/refresh?skip_sync, Пересчёт well_id по текущим датам установки.     POST /api/pressure/reassign?sen

### Community 45 - "Community 45"
Cohesion: 0.67
Nodes (4): chapter_period, HANDOFF_period_report_chapter, period_comparison, period_full_analysis

### Community 46 - "Community 46"
Cohesion: 0.50
Nodes (3): permissions, additionalDirectories, allow

### Community 50 - "Community 50"
Cohesion: 0.67
Nodes (3): PressureCache.get_or_fetch, PressureCache, Pressure Router

## Knowledge Gaps
- **102 isolated node(s):** `allow`, `additionalDirectories`, `Response`, `Request`, `Any` (+97 more)
  These have ≤1 connection - possible missing edges or undocumented components.
- **41 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `timedelta` connect `Community 37` to `Reagent Effectiveness`, `Pressure Spectrum`, `Document Generator`, `Community 39`, `Segment Blocks Widget`, `CMP Segments JS`, `Community 20`, `Community 21`, `Community 23`, `Community 25`, `Community 27`?**
  _High betweenness centrality (0.242) - this node is a cross-community bridge._
- **Why does `collect_report_data()` connect `Document Generator` to `Pressure Spectrum`, `Community 37`, `Work Plan Service`, `Community 14`, `Community 60`?**
  _High betweenness centrality (0.085) - this node is a cross-community bridge._
- **Why does `api_analyze()` connect `Segment Blocks Widget` to `Reagent Effectiveness`, `Segment Analysis`, `Community 37`?**
  _High betweenness centrality (0.080) - this node is a cross-community bridge._
- **Are the 32 inferred relationships involving `ReagentCatalog` (e.g. with `bool` and `datetime`) actually correct?**
  _`ReagentCatalog` has 32 INFERRED edges - model-reasoned connections that need verification._
- **Are the 9 inferred relationships involving `DocumentGenerator` (e.g. with `float` and `int`) actually correct?**
  _`DocumentGenerator` has 9 INFERRED edges - model-reasoned connections that need verification._
- **What connects `allow`, `additionalDirectories`, `Безопасно достаёт строку из формы.     Поддерживает:       - обычный dict` to the rest of the system?**
  _497 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `Reagent Effectiveness` be split into smaller, more focused modules?**
  _Cohesion score 0.057181942544459644 - nodes in this community are weakly interconnected._