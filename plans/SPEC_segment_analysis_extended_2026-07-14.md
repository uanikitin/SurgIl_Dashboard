# Спецификация: Расширенный сегментный анализ

**Дата:** 2026-07-14
**Статус:** Черновик
**Автор:** Claude Code

---

## 1. Текущее состояние

### 1.1 Архитектура существующего кода

**segment_analysis_service.py** — wrapper-сервис для интеграции сегментного анализа в SurgIl Dashboard:

- `compute_segment_block(db, well, d_from, d_to)` — главная точка входа для UI/PDF
- `build_segment_snapshot(...)` — формирует snapshot для `customer_report_block`
- Применяет user-overrides порогов через context manager `_apply_user_overrides()`
- Делегирует вычисления в standalone-модуль `segment_analysis_module`
- Поддержка R1-режима: promote only_working changepoints до границ сегментов

**segment_analysis_module.py** — standalone модуль сегментного анализа газовых скважин:

- `_segment_analysis(df)` — базовый анализ одного ряда Q
- `_segment_analysis_dual(df)` — dual-анализ Q_total и Q_working
- `_compute_pav_score(dual, sub)` — расчёт ПАВ-балла (накопление жидкости)
- `_detect_changepoints_extended(...)` — детекция точек перелома с учётом простоев, давлений, штуцера
- `_segment_trends_extended(...)` — построение сегментов с линейными трендами и extended-полями
- `_find_shutdown_clusters(...)` — поиск кластеров простоев
- `_determine_change_cause(...)` — определение причины изменения режима
- `SEGMENT_THRESHOLDS` — словарь ~50 настраиваемых порогов

**cmp_segments.js** — UI-модуль «Выбор участков для сравнения»:

- Drag-select сегментов на 4 графиках (P трубное, P линейное, DP, Q)
- Наложение сегментов на общую ось «день от начала»
- Расчёт трендов (линейная регрессия / Theil-Sen)
- Таблица характеристик: slope, intercept, среднее, медиана
- Сохранение блока сравнения в `customer_report_block`

### 1.2 Текущие метрики сегментов

Каждый сегмент содержит:
- Границы: `start_idx`, `end_idx`, `start_date`, `end_date`, `days`
- Q общий: `slope_total`, `intercept_total`, `mean_q_total`, `change_pct`
- Q рабочий: `slope_working`, `mean_q_working`, `change_q_working_pct`
- Давления: `mean_dp`, `slope_dp`, `change_dp_pct`, `mean_p_wellhead`, `mean_p_flowline`
- Простои: `mean_shutdown`, `total_shutdown`, `working_pct`, `change_shutdown`
- Штуцер: `mean_choke_mm`, `change_choke`
- Классификация: `type`, `cause`, `is_shutdown_cluster`, `is_workover`
- Плавный тренд: `gradual_trend`, `gradual_drift_pct`

### 1.3 Ограничения текущей реализации

1. **Нет интегральных показателей периода** — только посегментные метрики
2. **Нет анализа структуры режима** — доли времени в росте/стабильном/снижении
3. **Нет частоты смены режима** — показатель нестабильности
4. **Нет Recovery Index** — соотношение восстановления к деградации
5. **Нет Stability Score** — композитный индекс стабильности работы
6. **Нет матрицы переходов** — вероятности смены типов сегментов
7. **Нет автогенерации заключения** — только per-segment descriptions

---

## 2. Новые метрики

### 2.1 Общий тренд периода (Period Trend)

**Назначение:** Оценка направления изменения дебита за весь анализируемый период.

**Алгоритм:**
1. Линейная регрессия Q(t) = a*t + b по всем точкам периода (МНК)
2. Робастная регрессия Theil-Sen для устойчивости к выбросам
3. Коэффициент детерминации R² — качество аппроксимации
4. p-value наклона — статистическая значимость тренда

**Интерпретация наклона `a` (тыс.м³/сут за сут):**
- `a > +0.05` — **рост** (положительная динамика)
- `|a| ≤ 0.05` — **стабильный** (без выраженного тренда)
- `a < -0.05` — **деградация** (отрицательная динамика)

**Структура данных:**
```python
period_trend = {
    "slope_ols": float,        # наклон МНК, тыс.м³/сут/сут
    "intercept_ols": float,    # intercept МНК
    "r2": float,               # коэффициент детерминации [0..1]
    "p_value": float,          # p-value для slope
    "slope_theil_sen": float,  # наклон Theil-Sen (робастный)
    "interpretation": str,     # "рост" | "стабильный" | "деградация"
}
```

### 2.2 Структура режима (Mode Distribution)

**Назначение:** Распределение времени по типам режимов.

**Алгоритм:**
1. Классифицировать каждый сегмент по `slope_total`:
   - `slope > +threshold` → «рост»
   - `|slope| ≤ threshold` → «стабильный»
   - `slope < -threshold` → «снижение»
2. Суммировать дни по каждому типу
3. Вычислить процентные доли

**Пороги (из SEGMENT_THRESHOLDS или новые):**
- `mode_slope_threshold`: 0.05 тыс.м³/сут/сут

**Дополнительно:**
- Количество сегментов каждого типа
- Средняя / медианная / мин / макс продолжительность сегмента

**Структура данных:**
```python
mode_distribution = {
    "rise_days": int,
    "stable_days": int,
    "decline_days": int,
    "rise_pct": float,         # % времени в росте
    "stable_pct": float,       # % времени в стабильном
    "decline_pct": float,      # % времени в снижении
    "rise_count": int,         # кол-во сегментов роста
    "stable_count": int,
    "decline_count": int,
    "avg_segment_days": float, # средняя длительность сегмента
    "median_segment_days": float,
    "min_segment_days": int,
    "max_segment_days": int,
}
```

### 2.3 Частота смены режима (Mode Change Frequency)

**Назначение:** Показатель нестабильности эксплуатации.

**Алгоритм:**
```
K = (количество_смен_режима) / (длительность_периода_дней)
```

Смена режима = переход между типами (рост↔стабильный↔снижение).

**Интерпретация:**
- `K < 0.2` — **устойчивый** режим (редкие смены, <1 раза в 5 дней)
- `0.2 ≤ K < 0.5` — **умеренный** (смены каждые 2-5 дней)
- `K ≥ 0.5` — **нестабильный** (частые смены, каждые 1-2 дня)

**Структура данных:**
```python
mode_frequency = {
    "changes_count": int,      # кол-во смен режима
    "period_days": int,        # длительность периода
    "k_per_day": float,        # K = changes / days
    "k_per_month": float,      # K * 30 (для удобства)
    "interpretation": str,     # "устойчивый" | "умеренный" | "нестабильный"
}
```

### 2.4 Скорость деградации и восстановления

**Назначение:** Характеристика интенсивности процессов.

**Алгоритм:**
1. Для сегментов с `slope_total < -threshold` (снижение):
   - Средняя скорость деградации = mean(|slope|)
   - Максимальная скорость = max(|slope|)
2. Для сегментов с `slope_total > +threshold` (рост):
   - Средняя скорость восстановления = mean(slope)
   - Максимальная скорость = max(slope)

**Единицы:** тыс.м³/сут за сут (или тыс.м³/сут за месяц для читаемости).

**Структура данных:**
```python
degradation = {
    "avg_speed": float,        # средняя скорость снижения (отрицательная)
    "max_speed": float,        # максимальная скорость снижения
    "segments_count": int,     # кол-во сегментов снижения
    "total_days": int,         # суммарная длительность
}

recovery = {
    "avg_speed": float,        # средняя скорость роста (положительная)
    "max_speed": float,        # максимальная скорость роста
    "segments_count": int,
    "total_days": int,
}
```

### 2.5 Recovery Index (RI)

**Назначение:** Соотношение сил восстановления и деградации.

**Алгоритм:**
```
RI = |Σ (slope_i × days_i) для сегментов роста| / |Σ (slope_i × days_i) для сегментов снижения|
```

Взвешенная сумма: учитывается и интенсивность (slope), и длительность (days).

**Интерпретация:**
- `RI > 1.0` — **восстановление преобладает** (скважина «выздоравливает»)
- `RI ≈ 1.0` — **баланс** (процессы компенсируют друг друга)
- `RI < 1.0` — **деградация преобладает** (скважина «угасает»)
- `RI = ∞` — нет снижения (только рост/стабильный)
- `RI = 0` — нет роста (только снижение/стабильный)

**Структура данных:**
```python
recovery_index = {
    "ri": float,               # RI значение (capped at 10 для визуализации)
    "rise_integral": float,    # Σ(slope × days) для роста
    "decline_integral": float, # |Σ(slope × days)| для снижения
    "interpretation": str,     # "восстановление" | "баланс" | "деградация"
}
```

### 2.6 Амплитуда колебаний (Oscillation Amplitude)

**Назначение:** Характеристика «нервности» режима — насколько сильно меняется Q между соседними сегментами.

**Алгоритм:**
```
Δ_avg = mean(|Q_mean_i+1 - Q_mean_i|) для всех пар соседних сегментов
Δ_max = max(|Q_mean_i+1 - Q_mean_i|)
```

**Нормировка:**
```
Δ_rel = Δ_avg / Q_median_period × 100%
```

**Интерпретация:**
- `Δ_rel < 10%` — низкая амплитуда (плавные переходы)
- `10% ≤ Δ_rel < 25%` — умеренная амплитуда
- `Δ_rel ≥ 25%` — высокая амплитуда (резкие скачки)

**Структура данных:**
```python
oscillation = {
    "delta_avg": float,        # среднее |ΔQ| между сегментами, тыс.м³/сут
    "delta_max": float,        # максимальное |ΔQ|
    "delta_rel_pct": float,    # Δ_avg / Q_median × 100%
    "interpretation": str,     # "низкая" | "умеренная" | "высокая"
}
```

### 2.7 Stability Score (0-100)

**Назначение:** Единый композитный индекс, оценивающий стабильность работы скважины за период.

**Формула:**
```
Score = w1 × f1(avg_segment_days)
      + w2 × f2(1 - K_norm)
      + w3 × f3(stable_pct)
      + w4 × f4(1 - delta_rel_norm)
      + w5 × f5(R²)
      + w6 × f6(min(RI, 1))
```

**Веса:**
| Компонент | Вес | Описание |
|-----------|-----|----------|
| avg_segment_days | 25% | Средняя длительность сегмента (длиннее = стабильнее) |
| 1 - K_norm | 20% | Инверсия частоты смен режима |
| stable_pct | 20% | Доля времени в стабильном режиме |
| 1 - delta_rel_norm | 15% | Инверсия относительной амплитуды |
| R² | 10% | Качество аппроксимации общего тренда |
| RI (capped) | 10% | Recovery Index, ограниченный 1.0 сверху |

**Функции нормировки f(x) → [0, 1]:**
- `f1(days)`: `min(days / 14, 1)` — сегмент ≥14 дней = 1.0
- `f2(k)`: `max(0, 1 - K/0.5)` — K=0 → 1.0, K≥0.5 → 0.0
- `f3(pct)`: `pct / 100`
- `f4(delta)`: `max(0, 1 - delta/25)` — delta=0% → 1.0, delta≥25% → 0.0
- `f5(r2)`: `r2` напрямую
- `f6(ri)`: `min(ri, 1)`

**Интерпретация Score:**
- `80-100` — **устойчивый** (зелёный)
- `60-79` — **умеренный** (жёлтый)
- `40-59` — **нестабильный** (оранжевый)
- `0-39` — **критический** (красный)

**Структура данных:**
```python
stability_score = {
    "score": int,              # итоговый балл 0-100
    "breakdown": {
        "segment_duration": float,  # компонент 1
        "mode_stability": float,    # компонент 2
        "stable_ratio": float,      # компонент 3
        "amplitude": float,         # компонент 4
        "trend_fit": float,         # компонент 5
        "recovery": float,          # компонент 6
    },
    "interpretation": str,     # "устойчивый" | "умеренный" | "нестабильный" | "критический"
    "color": str,              # "#22c55e" | "#eab308" | "#f97316" | "#ef4444"
}
```

### 2.8 Матрица переходов (Transition Matrix)

**Назначение:** Вероятности перехода между типами режимов.

**Алгоритм:**
1. Для каждой пары соседних сегментов фиксируем переход `type_i → type_i+1`
2. Строим матрицу подсчётов 3×3 (рост, стабильный, снижение)
3. Нормируем по строкам → вероятности

**Пример:**
```
              → рост  → стаб  → сниж
из роста     [  0.2    0.5     0.3  ]
из стабильн. [  0.3    0.4     0.3  ]
из снижения  [  0.4    0.4     0.2  ]
```

**Интерпретация:**
- Диагональ > 0.5 → режимы «залипают», устойчивы
- Высокие off-diagonal → частые переключения
- P(снижение → рост) высокий → хорошее восстановление

**Структура данных:**
```python
transition_matrix = {
    "matrix": [[float, float, float], ...],  # 3x3 вероятности
    "counts": [[int, int, int], ...],        # 3x3 подсчёты
    "labels": ["рост", "стабильный", "снижение"],
    "total_transitions": int,
}
```

### 2.9 Сегменты без вмешательств (Natural Segments)

**Назначение:** Идентификация периодов «естественной» динамики без внешних воздействий.

**Алгоритм:**
1. Для каждого сегмента проверить:
   - Нет реагентов внутри (по таблице событий)
   - Нет продувок внутри
   - Нет смены штуцера (`change_choke = 0` или None)
   - Не `is_workover`
2. Пометить как `is_natural = True`
3. Подсчитать статистику

**Назначение:** Позволяет оценить «собственную» динамику скважины без влияния ГТМ.

**Структура данных:**
```python
natural_segments = {
    "count": int,              # кол-во «чистых» сегментов
    "total_days": int,         # суммарная длительность
    "pct_of_period": float,    # доля от всего периода
    "avg_slope": float,        # средний тренд в естественных сегментах
    "indices": [int, ...],     # индексы сегментов (0-based)
}
```

### 2.10 Composite Segment Score (Top Segments)

**Назначение:** Выделение «лучших» сегментов по совокупности показателей.

**Формула для каждого сегмента:**
```
SegScore = 0.40 × Q_norm
         + 0.30 × (1 - ΔP_norm)
         + 0.20 × duration_norm
         + 0.10 × (1 - shutdown_norm)
```

где:
- `Q_norm = (mean_q - Q_min) / (Q_max - Q_min)` — нормализованный дебит
- `ΔP_norm = (mean_dp - DP_min) / (DP_max - DP_min)` — нормализованный перепад (меньше = лучше для накопления)
- `duration_norm = min(days / 14, 1)` — длительность
- `shutdown_norm = min(mean_shutdown / 600, 1)` — простои (меньше = лучше)

**Вывод:** ТОП-3 сегмента по Score для анализа «что работало лучше всего».

**Структура данных:**
```python
top_segments = [
    {"idx": int, "score": float, "start": str, "end": str, "days": int},
    ...
]  # до 3 элементов, отсортировано по score desc
```

### 2.11 Итоговое заключение (Conclusion)

**Назначение:** Автоматическая генерация текстового резюме.

**Шаблон:**
```
За период {date_from}–{date_to} ({days_count} сут) выполнен сегментный анализ скважины {well_number}.

Общий тренд периода: {trend_interpretation} (slope = {slope:.4f} тыс.м³/сут/сут, R² = {r2:.2f}).

Структура режима: {rise_pct:.0f}% времени в росте, {stable_pct:.0f}% — стабильный, {decline_pct:.0f}% — снижение.
Всего выделено {segments_count} сегментов, средняя длительность — {avg_days:.1f} сут.

Частота смены режима: K = {k_per_month:.1f} смен/мес ({frequency_interpretation}).

Recovery Index: RI = {ri:.2f} ({ri_interpretation}).

Стабильность работы: Stability Score = {score}/100 ({score_interpretation}).

{top_segments_text}

{recommendations}
```

**Подстановки:**
- `{top_segments_text}` — «Лучшие периоды работы: ...» или пусто если <3 сегментов
- `{recommendations}` — короткие рекомендации на основе метрик (опционально)

---

## 3. Структура данных (JSON)

### 3.1 Полная структура extended_metrics

```json
{
  "period_summary": {
    "stability_score": 72,
    "stability_interpretation": "умеренный",
    "stability_color": "#eab308",
    "recovery_index": 1.15,
    "ri_interpretation": "восстановление преобладает",
    "avg_segment_duration_days": 4.3,
    "median_segment_duration_days": 3.0,
    "trend_slope_ols": 0.0082,
    "trend_slope_theil_sen": 0.0078,
    "trend_r2": 0.65,
    "trend_p_value": 0.003,
    "trend_interpretation": "рост",
    "mode_changes_count": 8,
    "mode_changes_per_month": 8.5,
    "mode_frequency_interpretation": "умеренный"
  },

  "mode_distribution": {
    "rise_days": 14,
    "stable_days": 10,
    "decline_days": 16,
    "rise_pct": 35.0,
    "stable_pct": 25.0,
    "decline_pct": 40.0,
    "rise_count": 4,
    "stable_count": 3,
    "decline_count": 5
  },

  "degradation": {
    "avg_speed": -0.11,
    "max_speed": -1.58,
    "segments_count": 5,
    "total_days": 16
  },

  "recovery": {
    "avg_speed": 0.14,
    "max_speed": 2.10,
    "segments_count": 4,
    "total_days": 14
  },

  "oscillation": {
    "delta_avg": 3.2,
    "delta_max": 8.5,
    "delta_rel_pct": 12.5,
    "interpretation": "умеренная"
  },

  "stability_breakdown": {
    "segment_duration": 0.77,
    "mode_stability": 0.66,
    "stable_ratio": 0.25,
    "amplitude": 0.50,
    "trend_fit": 0.65,
    "recovery": 1.00
  },

  "transition_matrix": {
    "matrix": [
      [0.25, 0.50, 0.25],
      [0.33, 0.34, 0.33],
      [0.40, 0.40, 0.20]
    ],
    "counts": [
      [1, 2, 1],
      [1, 1, 1],
      [2, 2, 1]
    ],
    "labels": ["рост", "стабильный", "снижение"],
    "total_transitions": 12
  },

  "natural_segments": {
    "count": 5,
    "total_days": 18,
    "pct_of_period": 45.0,
    "avg_slope": -0.02,
    "indices": [1, 3, 5, 8, 10]
  },

  "top_segments": [
    {"idx": 3, "score": 87, "start": "2026-06-05", "end": "2026-06-12", "days": 8},
    {"idx": 7, "score": 82, "start": "2026-06-20", "end": "2026-06-25", "days": 6},
    {"idx": 1, "score": 78, "start": "2026-06-01", "end": "2026-06-04", "days": 4}
  ],

  "conclusion_text": "За период 01.06.2026–10.07.2026 (40 сут) выполнен сегментный анализ скважины 123. ..."
}
```

### 3.2 Интеграция в существующий snapshot

Extended-метрики добавляются как новое поле верхнего уровня в результат `compute_segment_block()`:

```python
return {
    "ok": True,
    "_v": "segment_v2",  # версия увеличена
    # ... существующие поля ...
    "segments_extended": [...],
    "cp_marks": [...],
    "descriptions": [...],

    # НОВОЕ
    "extended_metrics": {
        "period_summary": {...},
        "mode_distribution": {...},
        "degradation": {...},
        "recovery": {...},
        "oscillation": {...},
        "stability_breakdown": {...},
        "transition_matrix": {...},
        "natural_segments": {...},
        "top_segments": [...],
        "conclusion_text": "..."
    }
}
```

---

## 4. UI-представление

### 4.1 Карточка «Визитка» (Summary Card)

Компактная плашка с ключевыми показателями:

```
┌─────────────────────────────────────────────────────────────────┐
│  🎯 Сводка периода                                              │
├─────────────────────────────────────────────────────────────────┤
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐           │
│  │ Stability    │  │ Recovery     │  │ Avg Segment  │           │
│  │    72        │  │   1.15       │  │   4.3 дн     │           │
│  │  умеренный   │  │ восст.↑      │  │              │           │
│  └──────────────┘  └──────────────┘  └──────────────┘           │
│                                                                  │
│  Тренд: ↗ +0.008 (R²=0.65)  │  Частота смен: 8.5/мес (умер.)    │
└─────────────────────────────────────────────────────────────────┘
```

**CSS-классы для цветов:**
- `.stability-high` (score ≥80): зелёный фон
- `.stability-medium` (60-79): жёлтый фон
- `.stability-low` (40-59): оранжевый фон
- `.stability-critical` (<40): красный фон

### 4.2 Таблица «Структура режима» (Mode Distribution)

```
┌─────────────────────────────────────────────────────────────────┐
│  📊 Структура режима                                            │
├──────────────┬──────────┬──────────┬──────────┬────────────────┤
│  Тип         │  Дни     │  %       │  Кол-во  │  Ср.длит.     │
├──────────────┼──────────┼──────────┼──────────┼────────────────┤
│  ↗ Рост      │   14     │  35%     │    4     │   3.5 дн      │
│  → Стабильн. │   10     │  25%     │    3     │   3.3 дн      │
│  ↘ Снижение  │   16     │  40%     │    5     │   3.2 дн      │
├──────────────┼──────────┼──────────┼──────────┼────────────────┤
│  ИТОГО       │   40     │  100%    │   12     │   3.3 дн      │
└──────────────┴──────────┴──────────┴──────────┴────────────────┘
```

### 4.3 Мини-матрица переходов (Heatmap)

Компактная 3×3 таблица с цветовой градацией:

```
                 → рост   → стаб   → сниж
из роста        [0.25]   [0.50]   [0.25]
из стабильн.    [0.33]   [0.34]   [0.33]
из снижения     [0.40]   [0.40]   [0.20]
```

Цвет ячейки: градиент от белого (0.0) до синего (1.0).

### 4.4 ТОП-3 сегмента

```
┌─────────────────────────────────────────────────────────────────┐
│  🏆 Лучшие периоды работы                                       │
├─────────────────────────────────────────────────────────────────┤
│  1. 05.06–12.06 (8 дн) — Score 87 — Q=25.3, ΔP=4.2, простой<60 │
│  2. 20.06–25.06 (6 дн) — Score 82 — Q=24.1, ΔP=4.5, простой<30 │
│  3. 01.06–04.06 (4 дн) — Score 78 — Q=23.8, ΔP=4.3, простой<90 │
└─────────────────────────────────────────────────────────────────┘
```

### 4.5 Блок заключения

```
┌─────────────────────────────────────────────────────────────────┐
│  📋 Заключение                                                  │
├─────────────────────────────────────────────────────────────────┤
│  За период 01.06.2026–10.07.2026 (40 сут) выполнен сегментный   │
│  анализ скважины 123.                                           │
│                                                                  │
│  Общий тренд периода: рост (slope = +0.0082 тыс.м³/сут/сут,    │
│  R² = 0.65).                                                    │
│                                                                  │
│  Структура режима: 35% времени в росте, 25% — стабильный,      │
│  40% — снижение. Всего выделено 12 сегментов, средняя          │
│  длительность — 3.3 сут.                                        │
│                                                                  │
│  Recovery Index: RI = 1.15 (восстановление преобладает).       │
│  Стабильность работы: Score = 72/100 (умеренный).              │
└─────────────────────────────────────────────────────────────────┘
```

---

## 5. Интеграция

### 5.1 Backend: segment_analysis_service.py

Добавить функцию `compute_extended_metrics(segments_extended, df, ...)`:

```python
def compute_extended_metrics(
    segments: list[dict],
    df: pd.DataFrame,
    *,
    events: list[dict] | None = None,  # для natural_segments
) -> dict:
    """Вычисляет расширенные метрики по списку сегментов.

    Args:
        segments: результат _build_segments_extended()
        df: исходный DataFrame с данными well_daily
        events: список событий (реагенты, продувки) для определения natural_segments

    Returns:
        dict с полями: period_summary, mode_distribution, degradation,
        recovery, oscillation, stability_breakdown, transition_matrix,
        natural_segments, top_segments, conclusion_text
    """
```

Вызывать из `compute_segment_block()` после построения `segments_extended`:

```python
# После: segments_extended = _build_segments_extended(...)
extended_metrics = compute_extended_metrics(segments_extended, df)
# Добавить в результат
```

### 5.2 Backend: segment_analysis_module.py

Новые функции (чистые, без side effects):

```python
def _compute_period_trend(q_total: np.ndarray) -> dict:
    """Общий тренд периода: slope, R², p-value, Theil-Sen."""

def _compute_mode_distribution(segments: list[dict], mode_threshold: float = 0.05) -> dict:
    """Распределение по типам режимов."""

def _compute_mode_frequency(segments: list[dict], period_days: int) -> dict:
    """Частота смены режима K."""

def _compute_speeds(segments: list[dict], mode_threshold: float = 0.05) -> tuple[dict, dict]:
    """Скорости деградации и восстановления."""

def _compute_recovery_index(segments: list[dict], mode_threshold: float = 0.05) -> dict:
    """Recovery Index."""

def _compute_oscillation(segments: list[dict], q_median: float) -> dict:
    """Амплитуда колебаний."""

def _compute_stability_score(
    mode_dist: dict, freq: dict, osc: dict, trend: dict, ri: dict, avg_days: float
) -> dict:
    """Stability Score 0-100 с breakdown."""

def _compute_transition_matrix(segments: list[dict], mode_threshold: float = 0.05) -> dict:
    """Матрица переходов 3x3."""

def _find_natural_segments(segments: list[dict], events: list[dict] | None) -> dict:
    """Сегменты без вмешательств."""

def _compute_top_segments(segments: list[dict], top_n: int = 3) -> list[dict]:
    """ТОП-N сегментов по Composite Score."""

def _generate_conclusion(
    well: str, d_from, d_to, metrics: dict, segments_count: int
) -> str:
    """Автогенерация текста заключения."""
```

### 5.3 Frontend: chapter_render.js

Добавить рендеринг extended_metrics в `renderChapter()` для блока `segment_analysis`:

```javascript
function renderExtendedMetrics(metrics, container) {
    // Карточка "Визитка"
    renderSummaryCard(metrics.period_summary, container);

    // Таблица "Структура режима"
    renderModeTable(metrics.mode_distribution, container);

    // Мини-матрица переходов
    renderTransitionMatrix(metrics.transition_matrix, container);

    // ТОП-3 сегмента
    renderTopSegments(metrics.top_segments, container);

    // Заключение
    renderConclusion(metrics.conclusion_text, container);
}
```

### 5.4 PDF: Jinja2-шаблон

Добавить секцию в `adaptation_report.tex` / LaTeX шаблон главы «Сегментный анализ»:

```latex
\subsection{Расширенные показатели}

\textbf{Stability Score:} {{ extended_metrics.period_summary.stability_score }}/100
({{ extended_metrics.period_summary.stability_interpretation }})

\textbf{Recovery Index:} {{ extended_metrics.period_summary.recovery_index | round(2) }}

% ... таблицы и т.д.
```

### 5.5 Хранение в БД

Extended-метрики сохраняются в `customer_report_block.params['extended_metrics']` при создании блока `kind='segment_analysis'`.

---

## 6. Тестирование

### 6.1 Unit-тесты

```python
# tests/test_segment_extended_metrics.py

def test_period_trend_rising():
    """Тест тренда на растущем ряде."""
    q = np.linspace(10, 20, 30)  # линейный рост
    result = _compute_period_trend(q)
    assert result["slope_ols"] > 0
    assert result["r2"] > 0.95
    assert result["interpretation"] == "рост"

def test_stability_score_stable_well():
    """Стабильная скважина должна иметь высокий score."""
    # ... создать segments с длинными стабильными периодами
    assert score["score"] >= 80

def test_recovery_index_no_decline():
    """RI = inf при отсутствии сегментов снижения."""
    segments = [{"slope_total": 0.1, "days": 10}, {"slope_total": 0.0, "days": 5}]
    ri = _compute_recovery_index(segments)
    assert ri["ri"] == float("inf") or ri["ri"] >= 10  # capped
```

### 6.2 Integration-тесты

- Проверить, что `compute_segment_block()` возвращает `extended_metrics`
- Проверить сохранение в `customer_report_block`
- Проверить рендеринг в HTML через `/api/customer-daily/segment-analysis/preview`

---

## 7. Миграция и совместимость

### 7.1 Версионирование

- Новая версия snapshot: `_v: "segment_v2"`
- Старые блоки (`_v: "segment_v1"`) не имеют `extended_metrics` — UI показывает только базовые метрики
- Backend проверяет `_v` и не падает на старых данных

### 7.2 Backward Compatibility

- Существующие API эндпоинты не меняются
- Новые метрики — дополнительное поле, не обязательное для клиентов
- `chapter_render.js` проверяет наличие `extended_metrics` перед рендерингом

---

## 8. Открытые вопросы

1. **Пороги классификации slope:** 0.05 — эмпирический, требует калибровки на реальных данных
2. **Веса Stability Score:** предложены экспертно, можно настроить через SEGMENT_THRESHOLDS
3. **Natural segments:** требует интеграции с таблицей событий (events) — пока stub
4. **Рекомендации в заключении:** опционально, требует согласования с заказчиком

---

## 9. План реализации

| Этап | Задача | Оценка |
|------|--------|--------|
| 1 | Добавить функции в segment_analysis_module.py | 2-3 часа |
| 2 | Интегрировать в segment_analysis_service.py | 1 час |
| 3 | Обновить snapshot schema (_v: segment_v2) | 0.5 часа |
| 4 | Добавить рендеринг в chapter_render.js | 2 часа |
| 5 | Добавить в LaTeX шаблон | 1 час |
| 6 | Unit + integration тесты | 2 часа |
| 7 | Калибровка порогов на реальных данных | 1-2 часа |

**Итого:** ~10-12 часов разработки.
