# RFC: Observation Snapshot Architecture v1.0

**Status:** ✅ Approved (owner sign-off 2026-05-19)
**Version tag:** `observation_v1.0`
**Author:** Architecture checkpoint after Phase A2 + A3 + B1
**Date approved:** 2026-05-19
**Scope:** глава «Наблюдение» в адаптационном отчёте (Step 3 wizard'а).
**Versioning policy after approval:**
- `observation_v1.1` — backward-compatible additions
- `observation_v2.0` — breaking schema changes

---

## 0. Зачем этот документ

Phase B1 (data layer) стабилен. Перед тем как писать preview-сервисы, frontend,
chapter renderer и PDF — нужно зафиксировать **один контракт snapshot'а** для
всех слоёв. Иначе snapshot, formatter, renderer, frontend начнут трактовать
поля по-разному и `data_snapshot` превратится в свалку.

Этот документ — единственный источник истины по схеме и семантике observation-
блоков. Все последующие фазы (C1, C3, C2, C4, E, F) **должны** ссылаться на него.

---

## 1. Unified Observation Snapshot Schema

### 1.1 Six layers — строгое разделение

Каждый observation-snapshot состоит из **шести семантических слоёв**. Один
слой не может писать в поля другого. Тестируется проверкой схемы при save.

```
┌─────────────────────────────────────────────────────────────┐
│ Layer            │ Источник           │ Где живёт          │
├─────────────────────────────────────────────────────────────┤
│ 1. raw           │ pipeline output    │ snapshot.raw       │
│ 2. metrics       │ derived from raw   │ snapshot.metrics   │
│ 3. quality       │ метаданные о raw   │ snapshot.quality   │
│ 4. comparisons   │ metrics + baseline │ snapshot.comparisons│
│ 5. diagnostics   │ rule-based verdicts│ snapshot.diagnostics│
│ 6. flags         │ derived bool/enum  │ snapshot.flags     │
└─────────────────────────────────────────────────────────────┘
```

**Narrative-текст (interpretation, prose) — НЕ хранится в snapshot.**
Renderer собирает его при выводе из diagnostics + comparisons. См. §5.

### 1.2 Semantic boundaries (правила, что куда писать)

| Слой | Что писать | Что НЕЛЬЗЯ |
|---|---|---|
| **raw** | сырые массивы (chart_payload, dates, values), результат pipeline | расчётные метрики, статусы |
| **metrics** | mean/median/std/slope/cv/direction (numeric + formal enum) | narrative-тексты, статусы качества данных |
| **quality** | coverage_pct, gap_count, false_zero_pct, status enum, flags[] | бизнес-выводы, сравнения с B1 |
| **comparisons** | deltas (absolute и pct), verdicts (formal enum), status сравнения | narrative, объяснения |
| **diagnostics** | formal verdicts list: `{target, verdict, magnitude, requires_log_check}` | inferred causes («скважина закрыта затрубным») |
| **flags** | boolean/enum для UI: `low_coverage`, `outdated_baseline` и т.п. | численные значения |

### 1.3 Каноническая структура snapshot

```jsonc
{
  // ─── META ────────────────────────────────────────────────
  "_v": "obs_<kind>_v<n>",          // тип+версия (см. §7)
  "schema_version": "1.0",            // major.minor (см. §7)
  "computed_at": "2026-05-19T10:00:00Z",
  "block_status": "ok" | "legacy_v0" | "corrupted",
  "period": {"from": "ISO", "to": "ISO"},

  // ─── LAYER 1: RAW (только если kind требует) ────────────
  "raw": {
    "chart_payload": {
      "dates": [...],
      "p_tube": [...], "p_line": [...], "dp": [...],
      "q": [...], "shutdown_hours": [...]
    }
    // raw НЕ обязателен. Если отсутствует — renderer
    // показывает только metrics в виде таблицы.
  },

  // ─── LAYER 2: METRICS (derived from raw) ────────────────
  "metrics": {
    "p_tube": {"mean": ..., "median": ..., "min": ..., "max": ...,
               "std": ..., "cv": ..., "slope": ..., "direction": "rising|falling|stable|insufficient_data"},
    "p_line": {...},
    "dp": {...},
    "q": {...},
    "downtime": {
      "total_hours": ..., "events_count": ...,
      "max_event_hours": ..., "downtime_pct_of_period": ...
    },
    "purge_events_count": <int|null>
  },

  // ─── LAYER 3: QUALITY ───────────────────────────────────
  "quality": {
    "status": "ok|sparse|gap|suspicious|no_data|insufficient_for_segmentation",
    "flags": ["low_coverage", "significant_gap", ...],
    "metrics": {
      "coverage_pct": ..., "gap_count": ..., "max_gap_hours": ...,
      "suspicious_spikes_count": ..., "false_zero_pct": ...,
      "days_with_data": ..., "days_requested": ...
    }
  },

  // ─── LAYER 4: COMPARISONS (только observation_period) ───
  "comparisons": {
    "with_b1": {
      "status": "ok|no_baseline|baseline_corrupted|insufficient_overlap",
      "baseline_block_id": <int|null>,
      "baseline_period": {"from": ..., "to": ...},
      "deltas": {
        "p_tube_mean": {"abs": ..., "pct": ...},
        "p_line_mean": {"abs": ..., "pct": ...},
        "dp_mean":     {"abs": ..., "pct": ...},
        "q_mean":      {"abs": ..., "pct": ...},
        "shutdown_pct":{"abs": ...},
        "cv_p_tube":   {"abs": ...}
      }
    },
    "with_customer": {
      "status": "ok|no_customer_data|partial_customer_data|period_mismatch",
      "customer_period": {"from": ..., "to": ...},
      "customer_days_available": ..., "customer_days_requested": ...,
      "mape": {"p_tube": ..., "p_line": ..., "q": ...},
      "q_source_used": "q_gas_working|q_gas_total",
      "daily_table": [
        // Канонический формат — массив объектов (одна строка = один день).
        // Решено в §9.Q1. Не использовать column-arrays.
        {
          "date": "YYYY-MM-DD",
          "our_q_total": <number|null>,
          "our_q_working": <number|null>,
          "customer_q_total": <number|null>,
          "customer_q_working": <number|null>,
          "diff_abs": <number|null>,
          "diff_pct": <number|null>,
          "data_status": "ok|missing_our|missing_customer|invalid"
        }
      ]
    }
  },

  // ─── LAYER 5: DIAGNOSTICS (formal verdicts list) ────────
  "diagnostics": [
    // Каждая запись может содержать опциональное поле `flags` (object {str: bool})
    // для contextual attribution, которая НЕ должна засорять enum verdict
    // (например, `flags.shutdown_related=true` для changepoint). Принято при C2
    // approval (2026-05-19). Backward-compatible addition — старые snapshot'ы
    // без `flags` остаются валидными.
    {
      "target": "p_tube",
      "context": "vs_b1",           // или "vs_customer"
      "verdict": "improvement|degradation|no_significant_change|insufficient_data",
      "magnitude": {"abs": ..., "pct": ...},
      "requires_log_check": true
    },
    {
      "target": "q",
      "context": "vs_customer",
      "verdict": "match|partial_match|diverge|insufficient_data",
      "magnitude": {"mape": ...},
      "requires_log_check": true
    },
    {
      // Overall verdict — ВСЕГДА отдельная запись с target="overall".
      // Решено в §9.Q2. Не использовать отдельное поле overall_verdict.
      "target": "overall",
      "context": "combined",
      "verdict": "improvement|degradation|no_significant_change|insufficient_data",
      "magnitude": null,
      "requires_log_check": true
    }
  ],

  // ─── LAYER 6: FLAGS (UI hints) ──────────────────────────
  "flags": {
    "low_coverage": false,
    "significant_gap": false,
    "outlier_detected": false,
    "short_intersection": false,
    "baseline_mismatch_period": false,
    "outdated_baseline_version": false
  }

  // Specific kind-fields (segments, changepoints, thresholds_used)
  // живут на верхнем уровне для observation_segment.
}
```

### 1.4 Что в snapshot НЕ хранится

Эти вещи renderer вычисляет на лету (factual → diagnostic в snapshot,
narrative — при выводе):

- Тексты «Диагностический признак: ... возможная интерпретация: ...»
- HTML/LaTeX-фрагменты
- Графики PNG (matplotlib рендерит из `raw.chart_payload` при выводе)
- Свободные комментарии пользователя (хранятся в `customer_report_block.comment`, не в snapshot)

---

## 2. Observation Kind Taxonomy

Три kind'а в первом этапе. Каждый имеет минимально-необходимый набор слоёв.

### 2.1 `observation_baseline`

**Семантика:** «зафиксированные базовые значения за период X». Используется
как опорная точка для сравнения. Может быть несколько в одной главе.

**Обязательные слои:** `raw` (опционально), `metrics`, `quality`, `flags`.
**Запрещённые слои:** `comparisons` (baseline не сравнивает себя ни с кем),
`diagnostics` (нет verdicts).

**params:**
```jsonc
{
  "source": "observation", "chapter": "observation",
  "well_id": int, "period": {...},
  "is_primary": bool,            // UI-хинт, не контракт
  "sensor_source": "lora",
  "comment": "..."
}
```

### 2.2 `observation_period`

**Семантика:** «анализ периода со сравнениями». Главный block главы.

**Обязательные слои:** все шесть (`raw`, `metrics`, `quality`,
`comparisons`, `diagnostics`, `flags`). Если baseline не выбран — секция
`comparisons.with_b1` имеет `status="no_baseline"`, остальные поля null.

**params:**
```jsonc
{
  "source": "observation", "chapter": "observation",
  "well_id": int, "period": {...},
  "baseline_block_id": int|null,
  "customer_period": {"from": ..., "to": ..., "use_same_as_analysis": bool}|null,
  "sensor_source": "lora"
}
```

### 2.3 `observation_segment`

**Семантика:** «разбиение периода на сегменты по точкам перелома».
Behavioural layer: чувствительность настраивается, snapshot воспроизводимо.

**Обязательные слои:** `raw`, `quality`, `flags`. Поверх — `segments[]`,
`changepoints[]`, `thresholds_used` на верхнем уровне snapshot'а.
**Запрещённые слои:** `comparisons` (segments не сравнивают периоды),
`metrics` (агрегатные mean/cv за период не имеют смысла — сегменты сами по
себе агрегация).

**Слой `diagnostics`:** РАЗРЕШЁН, но ограниченно (решено в §9.Q3).
Допустимые `target` для `observation_segment`:

- `"segment"` — verdict по тренду конкретного сегмента (rising/falling/stable). Контекст: `"trend_<num>"`, где `<num>` — номер сегмента.
- `"changepoint"` — verdict по точке перелома (например, magnitude изменения). Контекст: `"cp_<idx>"`.
- `"overall"` — общий verdict по всему периоду сегментации.
- НЕ допускать `target` со связью с comparisons (нет vs_b1, vs_customer).

**params:**
```jsonc
{
  "source": "observation", "chapter": "observation",
  "well_id": int, "period": {...},
  "aggregation": "daily|12h|6h|hourly",
  "sensitivity": "low|medium|high|custom",
  "min_segment_days": int,
  "min_change_pct": float,
  "smoothing_window": int,
  "ignore_shutdown_days": bool,
  "ignore_purge_window_hours": int
}
```

### 2.4 Что НЕ является observation kind

- `cmp_segments` — **удалено** (был один блок id=71, удалён в Фазе D).
  Реализация сравнения двух участков на одной скважине теперь покрывается
  `observation_period` с двумя разными `baseline_block_id`.
- `criteria_rose` — отложено на отдельный этап (по ТЗ).
- `baseline` / `period_analysis` / `segment_analysis` (без префикса) —
  принадлежат главе Customer. **Не путать namespace'ы.**

### 2.5 baseline semantics — финальная фиксация

- baseline — **независимый** блок со своими base values, не связан с
  `customer_baseline` ORM.
- В одной главе допустимо **несколько** baseline-блоков (до КРС / после КРС
  / разные штуцеры).
- В `observation_period.params.baseline_block_id` — **явный** id baseline-
  блока для сравнения. Если несколько baseline в главе → пользователь
  выбирает в UI; дефолт = последний по `created_at`.
- `params.is_primary` в baseline-блоке — **только UI-хинт** «по умолчанию».
  Не источник истины для period_analysis.

---

## 3. Quality Model

### 3.1 Иерархия: status → flags → metrics

- **`quality.status`** — один enum, наивысший приоритет. Блок может иметь
  только одно значение. Приоритет (сверху вниз):
  ```
  no_data > suspicious > gap > sparse > ok
  ```
  Для `observation_segment` дополнительный `insufficient_for_segmentation`
  (приоритет = после `suspicious`, до `gap`).

- **`quality.flags[]`** — список независимых boolean-флагов. Могут
  сосуществовать. Не блокируют сохранение, только UI-предупреждения.

- **`quality.metrics{}`** — численные показатели (coverage_pct и т.п.).

### 3.2 Триггеры status

| status | Триггер |
|---|---|
| `no_data` | `days_with_data == 0` |
| `suspicious` | `suspicious_spikes_count > 0` (z-score > 3σ на окне 14 дней) |
| `gap` | `max_gap_hours > 72` |
| `sparse` | `coverage_pct < 80` |
| `ok` | всё остальное |

### 3.3 Триггеры flags

| flag | Триггер | Применим к |
|---|---|---|
| `low_coverage` | `coverage_pct < 80` (т.е. отметка sparse — но даже если status=ok из-за other reason) | period, baseline |
| `significant_gap` | `≥ 5 дней подряд` без валидных данных заказчика | period (only при comparison_with_customer) |
| `outlier_detected` | z-score > 3σ по окну 14 дней | period, baseline |
| `short_intersection` | `customer_days_available < 5` | period (only при comparison_with_customer) |
| `baseline_mismatch_period` | период baseline и текущий разнесены > 90 дней | period (only при comparison_with_b1) |
| `outdated_baseline_version` | baseline-блок имеет `_v` старее текущего | period |
| `invalid_comparison` | baseline_block_id указывает на удалённый/повреждённый блок | period |

### 3.4 noisy_data / unstable

Пользователь упомянул «unstable». В терминах snapshot это:
- **unstable = high CV_P_tube** → попадает в `metrics.p_tube.cv` (численно)
  и в `diagnostics` как verdict сравнения с B1 для CV.
- Отдельного `quality.unstable` флага НЕТ — иначе дублирование.

### 3.5 insufficient_baseline

- Если `baseline_block_id` указывает на блок с `quality.status=no_data` —
  `comparisons.with_b1.status="baseline_corrupted"`, deltas/verdicts null.
- Если baseline с `quality.status=sparse` — comparison считается, но
  поднимается flag `outlier_detected` (по факту — снижается доверие).

---

## 4. Renderer / Frontend Contract

### 4.1 Гарантированные поля (всегда присутствуют)

Renderer и frontend могут полагаться на наличие следующих полей в любом
observation-snapshot:

- `_v` (string)
- `schema_version` (string)
- `computed_at` (string ISO)
- `block_status` (enum)
- `period.from`, `period.to` (string)
- `quality.status` (enum)
- `quality.flags` (array, может быть пустым)

### 4.2 Условно гарантированные

| Условие | Гарантированы |
|---|---|
| `block_status == "ok"` | `metrics` (для baseline/period), `raw` (если запрошено в params) |
| `kind == "observation_period"` | `comparisons.with_b1`, `comparisons.with_customer`, `diagnostics`, `flags` |
| `kind == "observation_segment"` | `segments[]`, `changepoints[]`, `thresholds_used` |
| `comparisons.with_b1.status == "ok"` | `deltas`, формальные verdicts в `diagnostics` |

### 4.3 Опциональные поля

- `raw.chart_payload` — может отсутствовать (для лёгких блоков). Frontend
  показывает только metrics в табличной форме.
- `comment` — берётся из `customer_report_block.comment`, не из snapshot.
- Любые kind-specific поля.

### 4.4 Forward compatibility — правила для frontend

1. **Unknown fields** в snapshot → игнорировать, не падать.
2. **Missing optional field** → graceful degradation (показать «нет данных»
   или скрыть секцию).
3. **`block_status != "ok"`** → показать warning сверху блока:
   - `"legacy_v0"` → «Блок устарел, нужен пересчёт» + кнопка «Пересчитать»
   - `"corrupted"` → две кнопки (решено в §9.Q5):
     - **primary:** «Попробовать восстановить» (запускает recompute с
       текущими `params`; если успешно → блок переходит в `"ok"`)
     - **destructive:** «Удалить» (только с явным confirmation dialog)
     - Если восстановление невозможно — статус остаётся `"corrupted"`,
       показывается причина (validation error), предлагается полностью
       пересчитать блок заново.
4. **`_v` не совпадает с current** → `block_status` автоматически
   `"legacy_v0"` (вычисляется при чтении).

### 4.5 Editor mode vs Report mode

| Mode | Источник данных | Возможности |
|---|---|---|
| **Editor** (Step 3 wizard) | live-пересчёт через preview-endpoint, snapshot ТОЛЬКО при «Сохранить» | редактирование, preview, save |
| **Report** (`/chapter-preview`, PDF) | строго из `customer_report_block.data_snapshot` | только чтение, никакого пересчёта |

Renderer **обязан** уметь работать в Report mode без БД-запросов к
pressure_raw / well_daily. Всё нужное — в snapshot.

---

## 5. Interpretation Policy

### 5.1 Четыре уровня семантики

```
┌──────────────────────────────────────────────────────────┐
│ Level         │ Что это                  │ Где живёт     │
├──────────────────────────────────────────────────────────┤
│ 1. factual    │ числа как есть           │ metrics.*     │
│ 2. diagnostic │ formal verdict (enum)    │ diagnostics[] │
│ 3. interpreted│ narrative-текст          │ renderer      │
│ 4. inferred   │ гипотеза о причине       │ ЗАПРЕЩЕНО     │
└──────────────────────────────────────────────────────────┘
```

### 5.2 Правила distribution

| Level | Куда писать | Кто пишет |
|---|---|---|
| `factual` | `snapshot.metrics.*`, `snapshot.raw.*` | backend (service) |
| `diagnostic` | `snapshot.diagnostics[]`, `snapshot.comparisons.*.deltas` | backend (service) |
| `interpreted` | HTML/PDF при рендере, **НЕ snapshot** | renderer |
| `inferred` | `customer_report_block.comment` (только пользователь) | пользователь |

### 5.3 Защита от семантического дрейфа

Каждая запись в `diagnostics[]` **обязана** иметь:
```jsonc
{
  "target": "p_tube",
  "context": "vs_b1",
  "verdict": "improvement",
  "magnitude": {"pct": 5.2},
  "requires_log_check": true   // ВСЕГДА true для observation
}
```

Renderer при сборке narrative **обязан**:
- использовать **только** `verdict` (один из 4 значений enum) для выбора формулировки
- добавить фразу «требует проверки по журналу работ» (см. memory
  `feedback_diagnostic_interpretation_style`)
- **никогда** не генерировать narrative по самим числам метрик (только по
  diagnostics)

Это исключает дрейф формулировок: если завтра frontend и PDF пишут
narrative независимо, они оба читают тот же diagnostics list.

### 5.4 Что считается inferred (запрещено)

Примеры запрещённых формулировок в snapshot:
- «Скважина закрыта затрубным» (хочешь — добавь в comment)
- «Реагент не работает» (нет causal data)
- «Произошла продувка» (если не основано на purge_cycles)
- «Состояние улучшилось благодаря работам» (без журнала работ)

Допустимые формулировки в narrative:
- «Диагностический признак: дебит вырос на 5.2%. Возможная интерпретация:
  улучшение режима. Требует проверки по журналу работ.»

---

## 6. Persistence rules

### 6.1 Атомарность save

1. Save = single transaction в `customer_report_block`.
2. Если хоть один обязательный слой отсутствует → save отклоняется
   (HTTP 422). НЕ silent fail.
3. `data_snapshot._v` и `params.source` валидируются при save.

### 6.2 Read = строго из snapshot

- Никаких live-пересчётов в read-path.
- При чтении сервис **проверяет** `_v` против текущего и выставляет
  `block_status` (см. §7).

### 6.3 Update vs new block

- Редактирование params (период, baseline_id) → пересчёт preview →
  пользователь нажимает «Обновить блок» → **UPDATE** существующего блока
  (тот же id, новый snapshot).
- Если пользователь хочет сохранить *обе* версии → создаёт новый блок.

---

## 7. Compatibility & Versioning Policy

### 7.1 Два уровня версионирования

- **`_v`** — kind+version tag. Меняется при breaking changes в схеме конкретного
  kind. Формат: `"obs_<kind>_v<n>"`. Примеры: `obs_baseline_v1`, `obs_period_v1`.
- **`schema_version`** — общий semver для всей observation-схемы. Минорные
  bumps (`1.0 → 1.1`) — backward compatible. Мажорные (`1.0 → 2.0`) — нет.

### 7.2 Что считается breaking change

- Удаление обязательного поля
- Изменение enum-значения (например, `direction` enum поменялся)
- Изменение семантики поля (mean стал median)

Не breaking:
- Добавление нового опционального поля
- Добавление нового значения в enum (frontend должен игнорировать unknown)
- Добавление нового kind

### 7.3 Migration policy: lazy on read

- При чтении сервис **сравнивает** `_v` с current. Если устарело →
  `block_status="legacy_v0"`, snapshot возвращается **как есть**.
- Пользователь видит «Блок устарел, нужен пересчёт» и кнопку.
- Нажимает → backend пересчитывает preview → save → snapshot обновлён.
- **Никогда** не делать автоматический migration в фоне — это нарушит
  принцип воспроизводимости.

---

## 8. Phase order (revised)

По решению владельца, после утверждения этого RFC:

| # | Phase | Зависит от |
|---|---|---|
| 0 | RFC approval | — |
| 1 | **C1**: `observation_period_service.py` (стабилизация snapshot) | RFC + B1 |
| 2 | **C3**: `observation_snapshot_service.py` (unification + block_status + compatibility) | C1 |
| 3 | **C2**: `observation_segment_service.py` (sensitivity layer ПОВЕРХ snapshot contract) | C3 |
| 4 | C4: `routers/observation.py` | C1+C3 |
| 5 | C5: extended tests | C1+C2+C3+C4 |
| 6 | alembic migration (3 индекса) | — (можно параллельно с E1) |
| 7 | E1+E2: Frontend в Step 3 | C4 |
| 8 | F: chapter renderer + /chapter-preview | C3+E |
| 9 | G: ValidationEngineer E2E | всё выше |

Логика: snapshot model (C1+C3) стабилизируется ДО behavioural layer (C2).
Sensitivity-настройки в segment_service могут безопасно строиться поверх
зафиксированного контракта, не наоборот.

---

## 9. Resolved decisions (зафиксировано при approval)

**Q1. `comparisons.with_customer.daily_table` — массив объектов.**

Канонический формат — array of row-objects (одна строка = один день). Поля:
`date`, `our_q_total`, `our_q_working`, `customer_q_total`,
`customer_q_working`, `diff_abs`, `diff_pct`, `data_status`.
Перечисление `data_status`: `"ok" | "missing_our" | "missing_customer" | "invalid"`.
См. финальную форму в §1.3.

Причина: проще для frontend и таблиц, легче отлаживать, меньше риска
рассинхронизации параллельных массивов, нативно для JSONB.

**Q2. `overall_verdict` — отдельная запись в `diagnostics[]`.**

Не делать отдельное поле. Финал: `diagnostics[]` всегда содержит запись с
`target="overall"`, `context="combined"`. См. §1.3.

Причина: единый diagnostics contract, renderer читает однообразно, нет
semantic branches.

**Q3. `diagnostics` для `observation_segment` — разрешены ограниченно.**

Допустимые `target`: `"segment"` (трендовые verdicts по сегментам),
`"changepoint"` (verdicts по точкам перелома), `"overall"` (общий verdict
по периоду сегментации). НЕ допускать comparisons-связанных target
(нет vs_b1 / vs_customer для segment). См. §2.3.

**Q4. Schema versioning policy.**

RFC и схема фиксируются как `observation_v1.0` при approval.

- `observation_v1.1` — backward-compatible additions (новые опциональные
  поля, новые значения enum которые frontend может игнорировать)
- `observation_v2.0` — breaking changes (удаление required-полей,
  изменение семантики)

Bump поля `_v` каждого kind следует общей schema_version: при v1.0 →
`obs_baseline_v1`, `obs_period_v1`, `obs_segment_v1`. При v2.0 — `v2`.

**Q5. `block_status="corrupted"` — две кнопки.**

Primary action: «Попробовать восстановить» (recompute с текущими params).
Destructive action: «Удалить» (только с явным confirmation). Если
recompute невозможен — оставить status `corrupted`, показать причину,
предложить пересчитать вручную. См. §4.4.

---

## 10. Definition of Done (для RFC) — ✅ Approved

- [x] Owner approval по §1–§7 (received 2026-05-19)
- [x] Open questions §9 закрыты (resolved decisions выше)
- [x] Phase order §8 принят (C1 → C3 → C2)
- [x] RFC закоммичен в репозиторий как `RFC_observation_snapshot.md`
- [ ] **C1 ждёт явного «СОГЛАСОВАНО C1» от owner перед стартом implementation**

---

**Версия документа: observation_v1.0 — Approved 2026-05-19.**

---

## 10a. Architectural boundary after Phase C3 (added 2026-05-19)

После принятия C3 (`observation_snapshot_service.py`) C3 становится **обязательным gateway** между Storage и любым runtime/render/services consumer'ом.

### Pipeline

```
DB
  ↓
C3.load_and_validate_snapshot()
  ↓
SanitizedSnapshotResult
  ↓
Renderer / UI / C2 / recompute UI / chapter_renderer
```

### Правила для C2 и далее

**Правило B1: C2 работает только через C3.**

- Запрещено читать raw `customer_report_block.data_snapshot` напрямую из БД внутри C2 или последующих сервисов.
- Запрещено обходить `load_and_validate_snapshot()`.
- Если C2 нужен existing snapshot для preview (recompute scenario) — принимать только `SanitizedSnapshotResult` или sanitized snapshot dict.

**Правило B2: C2 не мутирует существующий snapshot.**

Любые derivable артефакты (sensitivity overlays, segment candidates, smoothed runtime series, derived changepoints) — **runtime/transient только**. Никаких inplace mutation existing snapshot. Новый snapshot появляется только через явный save flow (C4).

**Правило B3: C2 не лечит snapshot.**

C2 может: анализировать, фильтровать, сглаживать runtime series, строить segment candidates.

C2 не может: исправлять corrupted snapshot, invent missing metrics, repair comparisons, auto-fill broken structures.

Эти три правила распространяются на все будущие сервисы, читающие observation-блоки (C4, F, E).

---

## 11. Known limitations of observation_v1.0

Зафиксированы при approval Phase C1 (2026-05-19):

**L1. daily_table data_status enum не различает «обе пропущены»**

В `comparisons.with_customer.daily_table[].data_status` четыре значения:
`"ok" | "missing_our" | "missing_customer" | "invalid"`. При одновременном
отсутствии и нашего, и customer-значения за день C1 возвращает `"missing_our"`
(консервативное прочтение). Решение временное.

Если по результатам реальной работы потребуется отдельный статус для
«нет данных ни у кого» — добавлять через **backward-compatible bump до
observation_v1.1**: расширить enum новым значением `"gap"` или `"both_missing"`.
Старые snapshot'ы остаются валидными (frontend и chapter_renderer обязаны
игнорировать неизвестные enum-значения по §4.4).
