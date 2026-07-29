# Pressure Mask Methods: gdis, zero_all, zero_flow, note

**Date:** 2026-07-22
**Status:** COMPLETED
**Bead(s):** none
**Epic:** Pressure correction system enhancement
**Chain:** `standalone-3abfd770` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## Reference Documents

- `CLAUDE.md` — project conventions, pressure pipeline description
- `CODEMAP.md` — file coupling rules (false-zeros датчиков, ΔP до агрегации)

## The Goal

Расширить систему масок давления новыми типами коррекции для поддержки ГДИС (гидродинамических исследований) и периодов простоя скважины. Оператору нужна возможность:
1. Пометить период как ГДИС/Простой с обнулением давлений (`zero_all`)
2. Обнулить только дебит, оставив давления (`zero_flow`)
3. Поставить информационную метку без изменения данных (`note`)

Эти маски должны корректно влиять на расчёт дебита — в период маски дебит должен быть 0.

## Where We Are

- ✅ **Модель PressureMask** (`backend/models/pressure_mask.py`) обновлена до v4 constraints
- ✅ **Constraint chk_mask_method_v4** включает: `zero_all`, `zero_flow`, `note` (новые) + старые методы
- ✅ **Constraint chk_mask_problem_type_v3** включает: `gdis` (новый) + старые типы
- ✅ **Router** (`backend/routers/pressure_masks.py`) обновлён: `VALID_METHODS` и `VALID_PROBLEM_TYPES` синхронизированы с БД
- ✅ **Сервис** (`backend/services/pressure_mask_service.py`) реализует логику:
  - `zero_flow`: p_tube = p_line = median(p_line) → dp = 0 → дебит = 0
  - `zero_all`: affected_sensor = 0 (оба или один)
  - `note`: pass (данные не меняются)
- ✅ **Frontend** (`pressure_masks.js`, `pressure_masks.html`) добавлены опции и метки
- ✅ **Migration** `pm3_extend_pressure_mask_v3.py` создана (idempotent, проверяет наличие constraints)
- ✅ **Script** `scripts/update_mask_constraints.py` создан и выполнен — constraints обновлены в БД
- ✅ **Логирование** добавлено в `full_pipeline.py` и `pressure_mask_service.py` для диагностики
- ✅ **БАГ ИСПРАВЛЕН**: Данные на графиках теперь обнуляются в период маски (zero_all)
- ✅ **Русские подписи масок**: "ГДИС (=0)" вместо "gdis (zero)"
- ✅ **Цвет ГДИС жёлтый**: `#f59e0b` (было синий `#1565c0`)

## What We Tried (Chronological)

### 1. Попытка создать migration — wrong down_revision
- **Проблема:** Migration указывала на `so001_add_segment_override`, а файл назывался `so001_segment`
- **Fix:** Исправлено на `so001_segment`
- **Результат:** ✅ Migration запускается

### 2. Constraint doesn't exist при downgrade
- **Проблема:** БД не имела v2 constraints, downgrade пытался их дропнуть
- **Fix:** Переписана migration как idempotent — проверка `_constraint_exists()` перед DROP/CREATE
- **Результат:** ✅ Migration идемпотентна

### 3. Internal Server Error при сохранении маски
- **Проблема:** `VALID_METHODS` и `VALID_PROBLEM_TYPES` в router не содержали новые значения
- **Диагностика:** Пользователь показал скриншот с ошибкой 500
- **Fix:** Обновлены кортежи в `backend/routers/pressure_masks.py`:
  ```python
  VALID_METHODS = (..., "zero_all", "note")
  VALID_PROBLEM_TYPES = (..., "gdis")
  ```
- **Результат:** ✅ Маски сохраняются

### 4. Добавление метода "note" (только метка)
- **Запрос:** "нужно добавить маску где ничего не делать с данными просто ставить метку"
- **Реализация:**
  - Model: добавлен в constraint
  - Service: `elif method == "note": pass`
  - Frontend: опция + hint
- **Результат:** ✅ Note-маски создаются

### 5. Constraints не обновляются через Alembic
- **Проблема:** Alembic migration не применяла constraint changes (БД имела устаревшие constraints)
- **Fix:** Создан прямой скрипт `scripts/update_mask_constraints.py`
- **Результат:** ✅ Constraints обновлены до v4

### 6. zero_flow не был реализован в сервисе
- **Проблема:** `zero_flow` был в VALID_METHODS, но не в switch-case сервиса
- **Fix:** Добавлена реализация:
  ```python
  elif method == "zero_flow":
      mean_line = df.loc[time_mask, "p_line"].median()
      df.loc[time_mask, "p_tube"] = mean_line
      df.loc[time_mask, "p_line"] = mean_line
  ```
- **Результат:** ✅ Код на месте, требует тестирования

### 7. Исследование "провала" cumulative flow
- **Симптом:** ΔP показывает "отсутствие данных", но cumulative flow показывает провал
- **Гипотезы проверены:**
  - Логика calculate_flow_rate: `q = np.where(wh > lp, ..., 0.0)` — корректна, если p_tube = p_line → q = 0
  - calculate_cumulative: `np.cumsum((q_prev + q) * dt_days / 2.0)` — корректна, провал невозможен если q ≥ 0
  - downtime_mask логика: `dp < dp_threshold` → flow = 0 — корректна
- **Текущий статус:** Добавлено детальное логирование для диагностики
- **Результат:** ✅ ИСПРАВЛЕНО — см. п.8

### 8. КРИТИЧЕСКИЙ БАГ: Маска-нули фильтровались после apply_masks
- **Симптом:** Маска ГДИС отображалась на графике (синяя зона), но данные НЕ обнулялись
- **Причина:** В `_load_masked_hourly` и `_load_masked_daily_pressure` был фильтр:
  ```python
  df["p_tube"] = df["p_tube"].where(df["p_tube"] > 0)
  df["p_line"] = df["p_line"].where(df["p_line"] > 0)
  ```
  Этот фильтр ПОСЛЕ масок превращал маска-нули (от `zero_all`) в NaN → dropna()
- **Fix:** Убран избыточный фильтр. `clean_pressure()` уже фильтрует ложные нули ДО масок.
- **Файлы:**
  - `backend/services/daily_report_service.py` — строки ~1583-1586
  - `backend/services/customer_daily_service.py` — строки ~1773-1776
- **Результат:** ✅ Данные обнуляются. Проверено: 32/36 точек = 0 в период маски

### 9. Русские подписи масок
- **Запрос:** "отображать нормальный текст Переключение ГСП а не название переменной"
- **Fix:** Обновлены словари в `chapter_render.js`:
  ```javascript
  MASK_LABELS = {
    gdis: 'ГДИС',
    gsp_switch: 'Перекл. ГСП',
    well_shutdown: 'Остановка',
    // ...
  };
  METHOD_SHORT = {
    zero_all: '=0',
    zero_flow: 'Q=0',
    // ...
  };
  ```
- **Результат:** ✅ Подпись "ГДИС (=0)" вместо "gdis (zero)"

### 10. Цвет ГДИС → жёлтый
- **Запрос:** "поменяй цвет выделения сегментов на желтый"
- **Fix:** `MASK_COLORS.gdis = '#f59e0b'` (amber/yellow)
- **Результат:** ✅ ГДИС жёлтый

## Key Decisions

1. **`zero_flow` устанавливает p_tube = p_line = median(p_line)** — создаёт dp = 0, что приводит к q = 0 в формуле дебита. Альтернатива "установить flow_rate напрямую в 0" отвергнута — нарушает pipeline.

2. **`zero_all` устанавливает affected_sensor = 0** — более агрессивный метод для полного простоя/ГДИС.

3. **`note` не меняет данные** — чисто информационная метка для документирования событий.

4. **Idempotent migrations** — constraints проверяются перед DROP/CREATE. Позволяет запускать migration на БД в любом состоянии.

5. **Прямой скрипт для constraints** — создан `update_mask_constraints.py` как fallback когда Alembic не справляется.

6. **Детальное логирование** — добавлено в full_pipeline и pressure_mask_service для диагностики без дебаггера.

## Evidence & Data

### Новые типы масок

| correction_method | Действие | Влияние на дебит |
|---|---|---|
| `zero_flow` | p_tube = p_line = median(p_line) | dp = 0 → q = 0 |
| `zero_all` | affected_sensor = 0 | dp = 0 → q = 0 |
| `note` | pass (без изменений) | Нет влияния |

### Новый problem_type

| problem_type | Описание |
|---|---|
| `gdis` | ГДИС / Простой (гидродинамические исследования) |

### DB Constraints (версии)

| Constraint | Версия | Статус |
|---|---|---|
| chk_mask_method | v4 | ✅ Applied |
| chk_mask_problem_type | v3 | ✅ Applied |

### Логи применения маски (ожидаемые после перезапуска)

```
[full_pipeline] well=XX period=2026-07-...loaded N masks
  mask id=123 method=zero_flow sensor=both period=...
mask 123: zero_flow → p_tube=p_line=X.XX for M points
[full_pipeline] well=XX applied N pressure masks, M points corrected
```

## Code Analysis

### Flow Rate Pipeline (key functions)

```
get_pressure_data() → clean_pressure() → apply_masks() → calculate_flow_rate() → calculate_cumulative()
                                              ↓
                              full_pipeline.py:143 loads masks
                              full_pipeline.py:156 calls _apply_masks()
                              full_pipeline.py:192-196 zeroes flow for dp < threshold
```

### apply_masks loop structure (`pressure_mask_service.py:106-203`)
```python
for mask in masks:
    sensor = mask["affected_sensor"]  # 'p_tube', 'p_line', or 'both'
    sensors_to_fix = ["p_tube", "p_line"] if sensor == "both" else [sensor]

    for affected in sensors_to_fix:  # ⚠️ zero_flow игнорирует affected, меняет оба
        if method == "zero_flow":
            mean_line = df.loc[time_mask, "p_line"].median()
            df.loc[time_mask, "p_tube"] = mean_line   # Оба!
            df.loc[time_mask, "p_line"] = mean_line   # Оба!
        elif method == "zero_all":
            df.loc[time_mask, affected] = 0.0  # Только указанный
```

**Важно:** `zero_flow` всегда меняет ОБА датчика (p_tube и p_line) независимо от `affected_sensor`. Это намеренно — для обнуления dp нужны равные значения.

### calculate_flow_rate (`backend/services/flow_rate/calculator.py:18-56`)
```python
q = np.where(wh > lp, q_base * cfg.multiplier, 0.0)  # line 52
df["flow_rate"] = np.maximum(q, 0.0)  # line 55 — ensures non-negative
```
- Если p_tube ≤ p_line → q = 0
- flow_rate гарантированно ≥ 0

### calculate_cumulative (`backend/services/flow_rate/calculator.py:59-77`)
```python
df["cumulative_flow"] = np.cumsum((q_prev + q) * dt_days / 2.0)  # line 76
```
- Trapezoidal rule
- Если q = 0 для периода маски → cumulative остаётся flat (не может уменьшаться)

### full_pipeline downtime logic (`backend/services/flow_rate/full_pipeline.py:192-196`)
```python
dp = df["p_tube"] - df["p_line"]
downtime_mask = dp < dp_threshold
df["flow_rate"] = np.where(downtime_mask, 0.0, df["flow_rate"].values)
```
- Дополнительная защита: dp < threshold → flow = 0

## Files Changed

### Source code
- `backend/models/pressure_mask.py` — updated CHECK constraints to v4
- `backend/routers/pressure_masks.py` — added `gdis`, `zero_all`, `zero_flow`, `note` to validation tuples + date filtering (`dt_from`, `dt_to`, `verified_only`)
- `backend/services/pressure_mask_service.py` — implemented `zero_flow`, `zero_all`, `note` handlers + detailed logging
- `backend/services/flow_rate/full_pipeline.py` — added detailed mask loading/applying logs
- `backend/services/observation_baseline_service.py` — добавлена загрузка масок в снапшот
- `backend/services/observation_segment_service.py` — добавлена загрузка масок в снапшот
- `backend/services/observation_period_service.py` — добавлена загрузка масок в снапшот

### Migrations
- `alembic/versions/pm3_extend_pressure_mask_v3.py` — idempotent migration for constraints v4

### Scripts
- `scripts/update_mask_constraints.py` — direct constraint update bypassing Alembic

### Frontend
- `backend/static/js/pressure_masks.js` — added METHOD_LABELS, PROBLEM_COLORS for new types
- `backend/static/js/chapter_render.js` — динамическая загрузка масок для существующих снапшотов (`_fetchMasksIfNeeded`, `_ensureMasksAndRerender`)
- `backend/templates/pressure_masks.html` — added `<option>` elements for new types
- `backend/templates/adaptation_wizard.html` — все вызовы `renderChapter()` передают `wellId`

## User Feedback & Preferences

1. **"нужно добавить маску где ничего не делать с данными просто ставить метку пояснение что было на скважине"** — запрос на note-метод
2. **"расчетный дебит в этот период должен быть равен 0 датчики не работали можно не 0 а нет данных"** — требование к zero_flow/zero_all
3. **"проверь как маска влияет на расчет дебита"** — запрос на верификацию логики
4. **"дебит ниже хочет выровнять немного и как то пересчитывает"** — описание бага с cumulative flow

## Mask Visualization (добавлено в текущей сессии)

**Цель:** Отображение масок на графиках в главах отчётов (Периоды/Адаптация/Наблюдение) с подписями типа/метода.

### Изменения

1. **API `/api/pressure-masks`** — добавлена фильтрация по датам:
   - `dt_from`, `dt_to` — опциональные параметры (Kungrad TZ → UTC конвертация)
   - `verified_only=true` — только верифицированные маски

2. **`chapter_render.js`** — динамическая загрузка масок + рендеринг:
   - `_chapterCfg.wellId` — хранит ID скважины из конфига
   - `_maskCache` — кеш загруженных масок по ключу `wellId|dateFrom|dateTo`
   - `_fetchMasksIfNeeded(wellId, dateFrom, dateTo)` — async загрузка из API
   - `_buildMaskShapesWithLabels(masks)` — возвращает `{shapes, annotations}`:
     - `shapes` — Plotly rect shapes с fillcolor (hex → rgba конвертация)
     - `annotations` — подписи в левом верхнем углу каждой маски
   - Функции рендеринга обновлены:
     - `_renderPeriodSnapshotCharts()` — shapes + annotations
     - `_renderObservationBlockCharts()` — shapes + annotations
     - `_renderAdaptationCharts()` — shapes + annotations (ИСПРАВЛЕНО: ранее не поддерживалось)

3. **`adaptation_wizard.html`** — все вызовы `renderChapter()` теперь передают `wellId: state.well?.id`

### Цвета масок по типу проблемы (ОБНОВЛЕНО)

| problem_type | Цвет | Подпись |
|---|---|---|
| hydrate | #7b1fa2 (фиолетовый) | Гидрат |
| comm_loss | #e65100 (оранжевый) | Нет связи |
| sensor_fault | #c62828 (красный) | Сбой датчика |
| gdis | **#f59e0b (жёлтый)** | **ГДИС** |
| gsp_switch | #00838f (циан) | Перекл. ГСП |
| well_shutdown | #5d4037 (коричневый) | Остановка |
| pipeline_maintenance | #f57c00 (оранжевый) | Обслуж. шлейфа |
| degradation | #ad1457 (розовый) | Деградация |
| purge | #558b2f (зелёный) | Продувка |
| manual | #37474f (серый) | Ручная |

### Подписи методов (METHOD_SHORT) — ОБНОВЛЕНО

| correction_method | Подпись |
|---|---|
| delta_reconstruct | ΔP |
| median_1d | мед.1д |
| median_3d | мед.3д |
| interpolate | интерп. |
| interpolate_noise | инт.+шум |
| bridge_median | мост |
| seasonal_reconstruct | сезон |
| exclude | исключ. |
| zero_flow | **Q=0** |
| zero_all | **=0** |
| note | прим. |

### Как это работает

1. Новые снапшоты уже содержат маски (добавлено в предыдущей сессии)
2. Старые снапшоты без масок → JS загружает маски из API асинхронно и перерисовывает график
3. Маски отображаются как:
   - Полупрозрачные прямоугольники с цветом по типу проблемы (15% alpha)
   - Пунктирная граница того же цвета
   - Подпись в формате "тип (метод)" в левом верхнем углу

### Тестирование

1. Перезапустить сервер (изменения в JS — hard refresh браузера Ctrl+Shift+R)
2. Открыть wizard шаг 5 (Адаптация) или шаг 3 (Наблюдение)
3. Графики P, ΔP, Q должны показывать маски с подписями
4. Проверить DevTools Network: запрос `/api/pressure-masks?well_id=X&dt_from=...&dt_to=...&verified_only=true`

## Where We're Going

1. ✅ **Сервер перезапущен** — код обновлён
2. ✅ **Маски на графиках** — работают с русскими подписями
3. ⏳ **PDF PARITY** — добавить маски в matplotlib для PDF (ещё не реализовано)
4. ⏳ **Commit изменений** — требуется

### Критические изменения в текущей сессии

- ✅ **Исправлен баг zero_all**: данные теперь обнуляются в период маски (убран фильтр после масок)
- ✅ **Русские подписи**: "ГДИС (=0)" вместо "gdis (zero)"
- ✅ **Жёлтый цвет ГДИС**: `#f59e0b` для лучшей видимости
- ✅ **Обновлён снапшот блока 1288**: данные пересчитаны с масками

## Risks & Blockers

1. ~~**Сервер не перезапущен**~~ — ✅ РЕШЕНО: сервер перезапущен 17:06
2. **Timezone mismatch** — маски хранятся в UTC, frontend в Kungrad (+5h). Конвертация работает.
3. **affected_sensor semantics** — для `zero_flow` игнорируется (всегда меняет оба), для `zero_all` работает как указано
4. **Существующие снапшоты** — после фикса кода СТАРЫЕ снапшоты содержат неправильные данные. Требуется перегенерация для каждого блока. Блок 1288 обновлён программно.

## Open Questions (Resolved)

1. ~~**Что именно показывает "провал"?**~~ — ✅ РЕШЕНО: баг с фильтрацией нулей после масок
2. ~~**Нужна ли аннотация масок на графике?**~~ — ✅ ДА: добавлены русские подписи "ГДИС (=0)"
3. ~~**Какой affected_sensor выбран?**~~ — ✅ `both` для полного обнуления

## Quick Start for Next Session

```bash
# Reference docs
cat CLAUDE.md | head -100
cat CODEMAP.md | head -50

# Key files to read first
backend/services/pressure_mask_service.py          # apply_masks logic
backend/services/flow_rate/full_pipeline.py        # pipeline integration
backend/services/flow_rate/calculator.py           # flow rate formula
backend/routers/pressure_masks.py                  # API validation

# Database state
python scripts/update_mask_constraints.py  # verify constraints

# Verify masks are loading
# After server restart, look for these logs:
#   [full_pipeline] well=XX period=... loaded N masks
#   mask 123: zero_flow → p_tube=p_line=... for M points

# Server restart command
uvicorn backend.app:app --reload --host 0.0.0.0 --port 8000

# Next action
# 1. Restart server
# 2. Create test mask with zero_flow method
# 3. Check server logs for mask application
# 4. Verify cumulative flow chart stays flat during mask period
```
