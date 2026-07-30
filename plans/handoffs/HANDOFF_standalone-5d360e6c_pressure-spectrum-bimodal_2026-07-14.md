# Pressure Spectrum: Bimodal Detection + Toggle + Comparison Fix

**Date:** 2026-07-14
**Status:** COMPLETED
**Bead(s):** none
**Epic:** Pressure Spectrum Widget (стабильность скважины)
**Chain:** `standalone-5d360e6c` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## The Goal

Улучшить виджет «Спектр распределения давления» (pressure_spectrum) для анализа стабильности скважин:
1. Смягчить слишком строгие пороги nIQR (часто показывалось «нестабильно» когда визуально всё нормально)
2. Добавить детекцию бимодальности (когда скважина работает в нескольких режимах — 2+ пика на гистограмме)
3. Исправить запутывающую интерпретацию: если режим бимодальный, нельзя называть его «нестабильным» — это разные вещи
4. Добавить UI toggle для переключения режима анализа бимодальности

## Where We Are

- **Пороги nIQR смягчены** в `pressure_spectrum_service.py`:
  - P_уст: `0.06/0.15` → `0.10/0.25`
  - ΔP: `0.10/0.25` → `0.20/0.45`
- **Детекция бимодальности работает** — функция `_detect_modes()`:
  - Сглаживание гистограммы (window=5)
  - Поиск локальных максимумов с prominence ≥25%
  - Минимальное расстояние между пиками: 5 бинов
  - Минимальная доля режима: 15% точек
  - Для каждого режима: center, share_pct, nIQR, stability_class
- **Классификация стабильности**:
  - stable → «стабильный» (зелёный)
  - moderate → «умеренный» (оранжевый)
  - unstable → «нестабильный» (красный)
  - bimodal → «бимодальный» (фиолетовый) — НОВЫЙ
- **UI toggle добавлен** — checkbox «Анализ режимов» в модалке
- **Таблица сравнения исправлена**:
  - Заголовок «Ширина» → «Режим»
  - Показывает «бимодальный» вместо «нестабильный» когда `is_bimodal=true`
  - Добавлена цветовая индикация в ячейках
- **PDF PARITY обеспечен** — те же изменения в `adaptation_report_service.py`

## What We Tried (Chronological)

1. **Смягчение порогов nIQR** — пользователь жаловался что часто «нестабильно» при визуально нормальном спектре
   - Изменил пороги в `STABILITY_THRESHOLDS`
   - Результат: меньше ложных «нестабильно»

2. **Замена терминологии на нейтральную** (узкий/средний/широкий)
   - Пользователь отверг: «не говорит ни о чём, лучше вернуть классификацию стабильности»
   - Откатил к stable/moderate/unstable

3. **Детекция бимодальности v1** — параметры слишком мягкие
   - MIN_PEAK_PROMINENCE = 0.08 (8%)
   - MIN_MODE_SHARE = 0.05 (5%)
   - Результат: 7 режимов вместо 2 на реальных данных

4. **Детекция бимодальности v2** — ужесточил параметры
   - MIN_PEAK_PROMINENCE: 8% → 25%
   - MIN_MODE_SHARE: 5% → 15%
   - MIN_PEAK_DISTANCE_BINS: 3 → 5
   - SMOOTHING_WINDOW: 3 → 5
   - Результат: корректное определение 2 режимов

5. **Добавление toggle для бимодальности**
   - Параметр `params.parts.show_bimodal` в блоке
   - Если false — бимодальность не показывается, возвращается к raw stability_class
   - Пользователь: «не вижу где отключить»

6. **UI toggle + fix comparison table** (финальная версия)
   - Checkbox «Анализ режимов» в модалке (checked по умолчанию)
   - Comparison builder теперь передаёт `base_bimodal`, `ov_bimodal`
   - Display code проверяет `show_bimodal && is_bimodal` → показывает «бимодальный»
   - Заголовок таблицы: «Ширина» → «Режим»

## Key Decisions

1. **Бимодальность — отдельный класс, не подвид нестабильности**
   - Два режима работы ≠ нестабильность
   - Стабильность оценивается ВНУТРИ каждого режима отдельно

2. **Сохранили терминологию стабильности** (стабильный/умеренный/нестабильный)
   - Нейтральные термины (узкий/широкий) пользователь отверг

3. **Формулировка распределения**: «с переходными режимами» вместо «не нормальное»
   - Менее пугающе для оператора

4. **Toggle по умолчанию включён** (`show_bimodal: true`)
   - Пользователь хочет видеть режимы сразу

5. **Параметры детекции бимодальности консервативные**
   - Prominence 25% — только выраженные пики
   - Mode share 15% — игнорируем мелкие артефакты

## Evidence & Data

### Пороги nIQR (было → стало)

| Сигнал | Порог stable | Порог moderate |
|--------|--------------|----------------|
| P_уст  | 0.06 → 0.10  | 0.15 → 0.25    |
| ΔP     | 0.10 → 0.20  | 0.25 → 0.45    |

### Параметры детекции бимодальности (было → стало)

| Параметр | v1 | v2 (final) | Причина |
|----------|----|-----------| --------|
| MIN_PEAK_PROMINENCE | 0.08 | 0.25 | 7 режимов → 2 |
| MIN_MODE_SHARE | 0.05 | 0.15 | Фильтрация мелких |
| MIN_PEAK_DISTANCE_BINS | 3 | 5 | Разделение пиков |
| SMOOTHING_WINDOW | 3 | 5 | Сглаживание шума |

### Классификация стабильности

| Класс | Русское название | Цвет |
|-------|------------------|------|
| stable | стабильный | #16a34a (зелёный) |
| moderate | умеренный | #d97706 (оранжевый) |
| unstable | нестабильный | #dc2626 (красный) |
| bimodal | бимодальный | #7c3aed (фиолетовый) |
| degenerate | вырожденный | #6b7280 (серый) |

### Структура данных режима (mode)

```python
{
    "center": 28.5,        # центр режима, кгс/см²
    "share_pct": 45.2,     # доля точек, %
    "range_lo": 27.1,      # нижняя граница режима
    "range_hi": 29.8,      # верхняя граница
    "niqr": 0.082,         # nIQR внутри режима
    "stability_class": "stable"  # стабильность ВНУТРИ режима
}
```

## Code Analysis

### pressure_spectrum_service.py

```python
# Пороги стабильности (lines 43-50)
STABILITY_THRESHOLDS = {
    "p_tube": {"stable": 0.10, "moderate": 0.25},
    "dp": {"stable": 0.20, "moderate": 0.45},
}

# Параметры бимодальности (lines 107-111)
MIN_PEAK_PROMINENCE = 0.25
MIN_PEAK_DISTANCE_BINS = 5
MIN_MODE_SHARE = 0.15
SMOOTHING_WINDOW = 5

# Функция детекции режимов
def _detect_modes(values, bin_width, thresholds_key) -> list[dict]
```

### chapter_render.js

```javascript
// Comparison builder (line 1558-1559)
const bBimodal = !!(snap.signals[key] || {}).is_bimodal;
const oBimodal = !!((ov.signals || {})[key] || {}).is_bimodal;

// Return includes bimodal flags (line 1598-1599)
return { ..., base_bimodal: bBimodal, ov_bimodal: oBimodal, verdict };

// Display logic (lines 1757-1759)
const ovKey = (bimodalEnabled && s.ov_bimodal) ? 'bimodal' : s.ov_class;
const baseKey = (bimodalEnabled && s.base_bimodal) ? 'bimodal' : s.base_class;
```

### pressure_spectrum_widget.js

```javascript
// Функция чтения parts (lines 84-88)
function _psParts() {
    const sb = $('ps-show-bimodal');
    return { show_bimodal: sb ? !!sb.checked : true };
}
```

## Files Changed

### Backend Services
- `backend/services/pressure_spectrum_service.py` — пороги nIQR, детекция бимодальности `_detect_modes()`, класс «bimodal»
- `backend/services/adaptation_report_service.py` — PDF formatter: comparison table header «Режим», проверка `ov_bimodal`/`base_bimodal`

### Frontend JS
- `backend/static/js/chapter_render.js` — `_psBuildComparison()` с bimodal flags, `_buildPressureSpectrumHtml()` с toggle и цветами
- `backend/static/js/pressure_spectrum_widget.js` — `_psParts()`, checkbox reset, сохранение parts в блок

### Templates
- `backend/templates/components/_pressure_spectrum_modal.html` — checkbox «Анализ режимов» (`ps-show-bimodal`)

## User Feedback & Preferences

1. **«Часто распределение не нормальное хотя визуально неплохо выглядит»** — пороги были слишком строгие
2. **«Мне не нравится узкий/широкий — это не говорит ни о чём, лучше вернуть классификацию стабильности»**
3. **«Если бимодальное распределение — оно будет идентифицироваться как разброс широкий, так ведь?»** — да, поэтому добавили отдельный класс
4. **«Давай A но мне нравится и B, можно переключать — я хочу потестить на реальных данных»** — добавили toggle
5. **«Мне кажется выделено слишком много режимов, визуально напрашивается 2 основных, 7 режимов это много»** — ужесточили параметры
6. **«Я не вижу где отключить режим бимодальности»** — добавили checkbox в модалку
7. **«Нужно переосмыслить режим стабильности — если мы учитываем режим бимодальности, то говорить о нестабильном режиме не совсем правильно»** — разделили интерпретацию

## Where We're Going

1. **Тестирование на реальных данных** — проверить детекцию бимодальности на разных скважинах
2. **Калибровка параметров** — если 2 режима не детектируются там где надо, корректировать MIN_PEAK_PROMINENCE и MIN_MODE_SHARE
3. **Возможно**: добавить визуализацию режимов на графике (вертикальные линии или заливка областей)

## Risks & Blockers

- **Параметры бимодальности** могут требовать калибровки под конкретные скважины — сейчас настроены консервативно
- **PDF рендеринг** — нужно проверить что фиолетовый цвет `tilePurple` определён в LaTeX

## Open Questions

1. Нужно ли показывать режимы на самом графике гистограммы (не только карточками)?
2. Какой порог mode share оптимален для реальных данных? (сейчас 15%)

## Quick Start for Next Session

```bash
# Key files to read first
backend/services/pressure_spectrum_service.py      # _detect_modes(), пороги
backend/static/js/chapter_render.js:1550-1800      # comparison + bimodal display
backend/static/js/pressure_spectrum_widget.js      # _psParts(), toggle logic

# UI modal
backend/templates/components/_pressure_spectrum_modal.html

# Verify current state
# 1. Открыть wizard адаптации → шаг 5 → виджет «Спектр давления»
# 2. Проверить checkbox «Анализ режимов»
# 3. Рассчитать спектр для скважины с бимодальным распределением
# 4. Убедиться что показывается «бимодальный» вместо «нестабильный»

# Next action
Тестировать детекцию бимодальности на реальных скважинах с известными переключениями режимов
```
