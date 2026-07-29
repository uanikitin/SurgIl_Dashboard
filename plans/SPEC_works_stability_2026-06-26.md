# SPEC — Анализ «Стабильность работы скважины в период проведения работ»

Версия: 2026-06-26. Режим: SPEC (согласовано с владельцем). Источник задания:
`plans/handoffs/HANDOFF_works_stability_2026-06-26.md`. Опорная логика:
`STABILITY_ANALYSIS_LOGIC.md` §4.

## РЕШЕНИЯ ВЛАДЕЛЬЦА (2026-06-26)

1. **inj_freq** — учитывать **ВСЕ вбросы реагента** из таблицы `events` (не только ТПАВ/ПАВ).
2. **Разбивка продувок** — **полная разбивка в v1**: время самой продувки vs время набора
   давления через минутные LoRa-данные (`_lora_downtime_episodes`). При недоступности LoRa —
   деградация до `purge_count`+`purge_total_min`, флаг `purge_split_available=false`.
3. **Смена штуцера** — в v1 **только флаг-предупреждение** `choke_changed_during`,
   Балл не корректировать. Нормировка ΔP на сечение штуцера — отложена (v2).

---

## 0. Назначение

Независимый анализ изменения режима скважины до / во время / после наших работ
(ТПАВ, ГРП, смена штуцера, чистка). Итог — «Балл эффективности работ» (0..100) + вердикт.
Блок `kind='works_analysis'`, изолированная глава `chapter='works'`. Не вмешивается в
`stability_rose` / `criteria_rose`.

## 1. Окна анализа

```
before = [work_from − baseline_days ; work_from)
during = [work_from ; work_to]
after  = (work_to   ; work_to + baseline_days]
```
- Дефолт `baseline_days = 14`.
- При `< 8` рабочих точек в окне (`N_MIN_HARD=8`): трендовые метрики обнуляются;
  медианы считаются, но `confidence='insufficient'`, `score_reliable=false`,
  вердикт + оговорка «ориентировочно, мало данных».
- `during` (1–5 дней) — всегда справочный.
- Если фактических дней `before < 7` → `ok=False` с объяснением.

## 2. Метрики окна (все МЕДИАННЫЕ)

| Метрика | Описание | Источник |
|---|---|---|
| `q_median` | медиана `q_gas_total` по рабочим дням (`shutdown_min≤30`) | well_daily |
| `dp_median` | медиана ΔP = `p_wellhead − p_flowline`, рабочие дни, ΔP>0 (построчно, не разность средних) | well_daily |
| `inj_freq` | кол-во **всех** вбросов реагента / календарные дни окна (шт/сут) | events |
| `downtime_fraction` | Σ`shutdown_min` / (N_days·1440) | well_daily |
| `purge_count` | кол-во продувочных эпизодов (`shutdown_min ≤ DSTAR=300`) | `_count_shutdown_episodes` |
| `purge_total_min` | суммарное время продувок | well_daily |
| `purge_self_min` / `purge_recovery_min` | время продувки vs набор давления (**LoRa, v1**) | `_lora_downtime_episodes` |

Волатильность/пилы (Q, P) в Балл **не входят**; `rough`/`cyc` могут быть в снимке справочно.

## 3. Знак вклада в Балл

| Метрика | «хорошо» | Δ в Балл |
|---|---|---|
| q_median | ↑ | after−before |
| dp_median | ↑ | after−before (× коррекция внешнего фактора) |
| inj_freq | ↓ | before−after |
| downtime_fraction | ↓ | before−after |
| purge_count / purge_total_min / purge_self_min | ↓ | before−after |

Если `inj_freq_before=0` → исключить из Балла (`inj_freq_excluded=true`, деление на 0).

## 4. Спец-правило ΔP (внешний фактор)

```
Δ_flowline = median(p_flowline_after) − median(p_flowline_before)
Δ_total_dp = ΔP_after − ΔP_before
external_fraction = Δ_flowline / abs(Δ_total_dp)   # при Δ_total_dp < 0
```
- `external_fraction ≥ 0.5` → `dp_decline_external=true`.
- Вклад ΔP × `(1 − external_fraction)`; при ≥0.9 — полностью исключён.
- Гейт стабильности линии: CV(p_flowline_after) > 0.1 → `dp_split_reliable=false`,
  `external_fraction=0.5` (нейтрально).
- Текст: «Снижение ΔP обусловлено ростом давления в шлейфе (внешний фактор — сторона
  заказчика). Вклад в оценку снижен.»

## 5. Базы сравнения

- Основная: окно `before` (все Δ Балла).
- Справочно (не в Балле): «прошлый период» — явный `ref_from/ref_to`, иначе дефолт
  `week_ref=[work_from−7;work_from)` и `month_ref=[work_from−30;work_from)`.
- Перцентильный ранг `after` против истории до `work_from` (отфильтр. по штуцеру),
  через `_iter_history_windows`+`_percentile_rank`; нужно ≥10 окон, иначе
  `percentile_rank_available=false`.

## 6. Балл (0..100)

Нормировка к `before`, зажим `clip(·,−1,1)`:
```
Δ_Q_norm    = (Q_after−Q_before)/max(Q_before,0.1)
Δ_DP_norm   = (DP_after−DP_before)/max(DP_before,0.1)   × (1−external_fraction)
Δ_inj_norm  = (inj_before−inj_after)/max(inj_before,1e-3)
Δ_down_norm = (down_before−down_after)/max(down_before,1e-4)
Δ_purge_norm= (purge_before−purge_after)/max(purge_before,1e-3)

raw = Σ wₖ·clip(Δₖ_norm,−1,1)      # [−1,1], Σwₖ=1 по включённым метрикам
Балл = 50 + raw·50                  # [0,100]
```
Метрики с `before=0` исключаются, веса перенормируются.
`score_after` (основной), `score_during` (справочный).

Вердикты по `score_after`: ≥70 эффективны · 55–69 умеренный + · 45–54 без изменений ·
30–44 слабое ухудшение · <30 ухудшение. При `score_reliable=false` — оговорка.

## 7. Профили весов

| Метрика | ТПАВ | ГРП | Штуцер | Чистка |
|---|---|---|---|---|
| q_median | 0.30 | 0.40 | 0.25 | 0.25 |
| dp_median | 0.25 | 0.30 | 0.40 | 0.20 |
| inj_freq | 0.15 | 0.05 | 0.05 | 0.10 |
| downtime_fraction | 0.15 | 0.10 | 0.10 | 0.25 |
| purge_count | 0.15 | 0.15 | 0.20 | 0.20 |

Режим `custom` — `custom_weights` в params.

## 8. Контракт снимка

`params`: `chapter='works'`, `work_type`, `work_from`, `work_to`, `baseline_days`,
`weight_profile`, `custom_weights?`, `ref_from?`, `ref_to?`.

`data_snapshot` (ключевые блоки): `windows`, `confidence`, `metrics_by_window`
(before/during/after), `delta_after_vs_before`, `delta_during_vs_before`,
`dp_external_factor`, `score_after/during` + `*_reliable`, `verdict_*`,
`weight_profile`/`weights`/`weights_used`/`excluded_metrics`, `flags`,
`percentile_ranks`, `comparison_periods` (week_ref/month_ref/custom_ref),
`descriptions` (ЗАМОРОЖЕНЫ в снимке — изменение текстов требует Alembic-миграции данных).

## 9. Рендер (PARITY HTML↔PDF)

- **HTML (source of truth):** ветка `case 'works_analysis':` в `chapter_render.js`.
  Шапка работ → таблица 3 окон (до/во время/после, Δ со знаком и цветом, during серым) →
  Балл крупно + score_during мелко → флаги (внешний ΔP, смена штуцера) → описания из
  снимка → перцентильные ранги → справочный контекст (неделя/месяц).
- **PDF:** `_format_works_block` в `adaptation_report_service.py` (по образцу
  `_format_stability_block`), partial в `adaptation_report.tex`. Описания — из
  `data_snapshot['descriptions']`, не из кода.
- Нормализация `only_chapter→'works'` для Plotly-снимков (инвариант №3).
- Маршрутизация без catch-all `else`: `elif kind=='works_analysis' and chapter=='works'`.
- Добавить `'works'` в `_SEC_KEYS` (~стр.7818 adaptation_report_service.py) + секцию LaTeX.
- **API:** `POST /api/customer-daily/works-analysis/preview` (образец `/stability-rose/preview`).

## 10. Переиспользование

`compute_raw_metrics`, `_iter_history_windows`+`_percentile_rank`,
`_count_shutdown_episodes`, `_select_current_choke`/`_filter_by_choke`,
`_lora_downtime_episodes`, паттерн запроса вбросов из `_treatment_effectiveness`,
`load_for_well`. **НЕ** брать `_compute_factors` (абсолютные пороги нерелевантны).

Новый сервис `backend/services/works_stability_service.py`:
```
compute_works_analysis(db, well_number, *, work_from, work_to,
    baseline_days=14, work_type='tpav', weight_profile='tpav',
    custom_weights=None, ref_from=None, ref_to=None, source='well_daily') -> dict
```
Доп. шаг: медианы Q/ΔP считать явно (`np.median(...)`), т.к. не входят в `RawMetrics`.

## 11. Критерий «работает»

1. `POST /api/customer-daily/works-analysis/preview` на скв.128 (well_id=17),
   `work_type='tpav'`, реальные даты вброса → `ok=true`, ненулевой `score_after`.
2. Блок в `customer_report_block`: `kind='works_analysis'`, `chapter='works'`.
3. Блок НЕ виден на `/customer-daily` (изоляция).
4. PDF `POST /api/adaptation-report/preview-pdf` без LaTeX-ошибок.
5. Поабзацная/потабличная сверка HTML↔PDF: таблица 3 окон, Балл, вердикт совпадают.
6. При `dp_decline_external=true` Балл по ΔP скорректирован, предупреждение в HTML и PDF.
7. При `baseline_days=5` → `confidence='insufficient'` + оговорка.
8. Детерминированность: повтор `preview` даёт идентичный `score_after`.

## Риски (учесть при IMPLEMENT)

- Медианы Q/ΔP не в `RawMetrics` → доп. вычисление.
- `inj_freq` требует запроса `events` (все реагенты).
- LoRa-разбивка продувок требует калибровки порога «давление восстановилось».
- Заморозка `descriptions` → миграция при смене текстов.
- Новая глава `works` отсутствует в `.tex`/`_SEC_KEYS` → минимальная правка 2 файлов.
- Нет тестов → добавить smoke-тест на скв.128.
- Осторожность формулировок (только «возможно», «может указывать»).
