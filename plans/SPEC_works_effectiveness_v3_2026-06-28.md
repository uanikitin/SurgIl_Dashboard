# SPEC v3 — Анализ эффективности наших работ на скважине

Дата: 2026-06-28. ЗАМЕНЯЕТ `SPEC_works_stability_2026-06-26.md` (тот был на well_daily — неверный
источник, отвергнут владельцем). Критерии определены аналитическим агентом + уточнены владельцем.

## Цель
Оценить, как изменился режим газовой скважины после **начала наших работ** (ТПАВ/ГРП/штуцер/чистка):
стало лучше или хуже, по измеримым признакам, с осторожной интерпретацией. База = период ДО первого вброса.

## ИСТОЧНИК ДАННЫХ (критично)
**Только поминутный пайплайн давления** (страница «Дебит газа (расчёт по давлениям)»):
`get_pressure_data → clean_pressure (false-zeros p>0) → маски → calculate_flow_rate →
calculate_purge_loss → PurgeDetector → detect_downtime_periods → build_summary`.
**`well_daily` НЕ использовать** (кончается раньше, продувки грубые — прошлый провал был из-за неё).
`build_summary()` уже отдаёт: `median_flow_rate, median_p_tube, median_p_line, median_dp,
utilization_pct, total_downtime_periods, downtime_total_hours, purge_venting_count,
purge_venting_hours, purge_buildup_hours, purge_loss*`.

## ОКНА (2 окна, выбор владельца)
- **BASELINE «до работ»** = данные ДО первого вброса реагента (авто-поиск первого вброса; ручная правка опц.).
- **WORK «период работ»** = от первого вброса до сегодня (или до заданной даты).
- (AFTER — опционально, позже.)
Авто-поиск первого вброса: `_get_reagent_injections(well_id, ...)` → мин. дата.
Флаг достоверности при `< 8` рабочих точек в окне (аналог `N_MIN_HARD`).

## КРИТЕРИИ (финал, Δ = WORK − BASELINE, медианы)

| # | Критерий | Формула (кратко) | Источник (функция) | «Хорошо» |
|---|---|---|---|---|
| C1 | **Медиана дебита Q** | `median_Q_during − median_Q_before` (+ ΔQ_rel %) | `build_summary.median_flow_rate` | ↑ |
| C2 | **Стабильность ΔP (спектр)** | `nIQR = IQR(ΔP)/median(ΔP)` для каждого окна; сравнить ширину | `pressure_spectrum_service._compute_signal_spectrum().niqr` (сигнал dp) | nIQR ↓ (уже) |
| C2′ | **Уровень ΔP** | `Δ median_dp` (с декомпозицией, см. флаг C8) | `build_summary.median_dp` | ↑ |
| C3 | **Частота вбросов** | `N_inj / period_days`; тренд частоты внутри WORK | `_get_reagent_injections` (events) | ↓ |
| C4 | **Реакция Q на вброс** | `median(Q_uplift% )` в окнах ±t_вброса (>15%=ярко) | поминутный `flow_rate` вокруг t_inj | прирост/ярко ↑ |
| C4b | **ИРВ-Score реакции** | `median(Score)` по ИРВ | `reagent_effectiveness._compute_extended_metrics.score` | ↑ |
| C5 | **Кол-во продувок** | `Δ (purge_count/days)` (нет=хорошо) | `build_summary.purge_venting_count` | ↓ |
| C6a | **Время стравливания** | `Δ median(venting_duration_min)` | `PurgeCycle.venting_duration_min` | ↓ |
| C6b | **Время набора давления** | `Δ median(buildup_duration_min)` — **быстрый набор=хорошо** | `PurgeCycle.buildup_duration_min` | ↓ |
| C6c | **Глубина просадки P** | `Δ median(p_start − p_bottom)` | `PurgeCycle.p_start/.p_bottom` | ↓ |
| C7 | **КИВ (uptime)** | `Δ utilization_pct` (+ total_downtime_periods) | `build_summary.utilization_pct` | ↑ |
| C8 | **Флаг внешнего P_шлейф** | `Δp_line/(|Δdp|+0.01)`; флаг если линия объясняет >50% | `build_summary.median_p_tube/median_p_line` | диагностика |
| C9 | **Тренд Q внутри WORK** | Theil–Sen наклон ежесут. Q | `stability_rose._compute_factors` (trend_raw) | ≥ 0 |
| C+ | **Потери газа** | `Δ purge_loss_daily` | `build_summary.purge_loss*` | ↓ |

Примечание C6b: владелец подтвердил «быстрый набор = хорошо» (физика: пласт быстро восстанавливает
давление). «Скорость набора кгс/см²/мин» НЕ использовать (двусмысленно).

### Декомпозиция ΔP (внешний фактор — обязательна, крит. 2a)
Если ΔP падает из-за роста P_линии (не наша вина): флаг «внешний фактор» при `Δp_line ≥ порог`
(дефолт 0.3 кгс/см², согласовать) ИЛИ при нестабильной линии (`CV(p_line) > 0.05` в WORK, аналог
`KAPPA_LINE`). При флаге вклад ΔP-уровня в Балл не штрафуется.

## ЕДИНЫЙ БАЛЛ (БЭР, 0..100 — индикативный до калибровки)
Взвешенная сумма нормированных Δ (clip 0..1). Стартовые веса (агент):
`0.30·Q + 0.25·ΔP_уровень·(1−внеш.флаг) + 0.20·КИВ + 0.15·частота_вбросов + 0.10·T_vent`
(+ места для ΔP_спектр, реакция, потери — финальные веса калибруются).
Профили под тип работ: ТПАВ (ΔP/T_vent), ГРП (Q), штуцер (флаг смены + нормировка), чистка (КИВ/T_build).
**Первично — Δ-таблица «до vs работы»; Балл вторичен.**

## РЕАКЦИЯ Q НА ВБРОС (крит. 4)
Из `reagent_effectiveness_service`: переиспользовать `T_resp`, `ΔP_peak_gain`, `T_plateau`, `V_decay`
как подметрики выраженности отклика на вброс. Score ИРВ целиком НЕ переиспользовать (он про 1 ИРВ/7сут,
а у нас горизонт недель). Показать выраженность отклика по периоду работ.

## ФЛАГИ (предупреждения, не блокеры)
- внешний фактор ΔP (P_лин↑ / линия нестабильна);
- смена штуцера (`choke_mm` WORK ≠ BASELINE) → не сравнивать Q/ΔP напрямую;
- мало данных (`< 8` точек в окне);
- низкое качество (`> 10%` false-zeros в окне);
- продувки без маркеров (`purge_marker_count = 0`) → точность снижена;
- TZ: events (UTC) ↔ давление (Asia/Tashkent +5) — выровнять окна.

## ВИЗУАЛ (РЕШЕНО)
**Роза overlay** — одна роза, два контура (до vs период работ) по нормированным критериям +
Δ-таблица «до/работы/Δ» (цвет по направлению «хорошо») + Балл БЭР. PARITY HTML↔PDF обязателен;
изоляция `chapter='works'`. Роза рисуется Plotly (как stability_rose/criteria_rose), PDF снимает PNG.

## ПЕРЕИСПОЛЬЗОВАНИЕ
`build_summary` и весь `flow_rate/` пайплайн (calculator, downtime, purge_detector),
`_get_reagent_injections`, метрики отклика из `reagent_effectiveness_service`,
`pressure_spectrum_service` (для крит. 2b спектр). НЕ использовать `well_daily`/`compute_raw_metrics`.

## ОТКРЫТЫЕ ВОПРОСЫ (агент)
baseline при отсутствии чистого периода; порог внешнего фактора; калибровка шкал БЭР по 5–10 скважинам;
поведение при малом WORK-окне; продувки без маркеров; TZ; false-zeros качество.

## СТАТУС
Старый код (works_stability_service на well_daily, кастомные _format_works_block/.tex/ветка) —
ПЕРЕДЕЛАТЬ под этот SPEC. Каркас (глава works в PDF, API-эндпоинт, шаг 9 мастера, изоляция) — переиспользуем.
