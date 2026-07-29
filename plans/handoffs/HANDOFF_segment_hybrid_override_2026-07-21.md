# HANDOFF: Гибридный режим сегментов + PARITY фиксы

**Дата:** 2026-07-21
**Ветка:** `feat/financial-acts`

---

## 1. Гибридный режим сегментов (авто + ручные дельты)

### Проблема
Пользователь хотел **редактировать сегменты** (добавлять/удалять CP) и чтобы правки **сохранялись** при следующем открытии страницы.

### Решение
**Гибридный режим:**
```
авто_changepoints + added_changepoints - removed_changepoints = финальные_CP
```

Хранятся только **дельты** (что добавлено, что удалено), не полный набор CP.

### Модель БД

```python
# backend/models/segment_override.py
class SegmentOverride(Base):
    id: int
    well_id: int (FK → wells.id)
    date_from: date
    date_to: date
    added_changepoints: JSON = []    # [idx1, idx2, ...]
    removed_changepoints: JSON = []  # [idx1, idx2, ...]
    created_at, updated_at
```

Уникальный ключ: `(well_id, date_from, date_to)`

### API Endpoints

| Method | URL | Описание |
|--------|-----|----------|
| GET | `/api/segment-demo/override?well_id=X&date_from=Y&date_to=Z` | Получить дельты |
| POST | `/api/segment-demo/override` | Сохранить дельты |
| DELETE | `/api/segment-demo/override?well_id=X&date_from=Y&date_to=Z` | Удалить (сбросить к авто) |

### Изменённые файлы

| Файл | Изменение |
|------|-----------|
| `backend/models/segment_override.py` | Новая модель |
| `backend/models/__init__.py` | +import |
| `alembic/versions/so001_add_segment_override.py` | Миграция |
| `backend/routers/segment_demo.py` | +API endpoints |
| `backend/templates/segment_result.html` | +JS функции для override |

---

## 2. PARITY: Обновление вводного текста §3 «Наблюдение»

### Проблема
Нужно было обновить вводный текст раздела «Этап наблюдения» и соблюсти PARITY (HTML = PDF).

### Решение
Обновлены оба шаблона с идентичным текстом:

**Новый текст:**
- **Этап наблюдения** — период детальной оценки фактического режима работы скважины до начала этапа адаптации.
- Анализ выполняется на основании данных непрерывной регистрации давления датчиками LoRa системы мониторинга SMOD-03.001U...
- Ежеминутная фиксация параметров позволяет с высокой временной точностью определять...
- **Цель этапа** — оценить текущее состояние и динамику работы скважины...
- В разделе представлены период и условия наблюдения (§3.1), применяемые средства измерения...

### Форматирование
- **HTML**: `text-align:justify` + `text-indent:1.5em` для каждого `<p>`
- **LaTeX**: `\setlength{\parindent}{1.5em}` + `\par` перед абзацами

### Изменённые файлы

| Файл | Строки | Изменение |
|------|--------|-----------|
| `backend/static/js/chapter_render.js` | 7507-7514 | Новый текст с justify + indent |
| `backend/templates/latex/adaptation_report.tex` | 1225-1235 | Новый текст с \parindent |

---

## 3. Удаление пустой колонки «Тренд /сут»

### Проблема
В таблице метрик `observation_analysis` колонка «Тренд /сут» показывала только "—" для всех строк (тренды не вычислялись).

### Решение
Удалена колонка «Тренд /сут» из HTML-таблицы. LaTeX таблица уже была без неё.

### Изменённые файлы

| Файл | Строки | Изменение |
|------|--------|-----------|
| `backend/static/js/chapter_render.js` | 2580-2625 | Удалены: `trendLabel()`, колонка th, все td с трендами |

### До/После

**До:** Показатель | Среднее | Медиана | Ед. | Тренд /сут (все "—")
**После:** Показатель | Среднее | Медиана | Ед.

---

## 4. Исправление: ΔΔP в таблице changepoints

### Проблема
В таблице changepoints (точки перелома) колонка ΔΔP показывала "—" для всех строк.

### Причина
В снапшоте сегментов (`_segment_analysis()`) **не сохранялись** поля:
- `start_idx` — для сопоставления сегментов с changepoints
- `change_dp_pct` — процентное изменение перепада давления

Функция `_build_cp_rows()` пыталась получить `seg.get("change_dp_pct")`, но `seg` был `None` из-за отсутствия `start_idx` в словаре сегментов.

### Решение
Добавлены поля в снапшот сегментов:

```python
# segment_analysis_module.py строки 1549, 1557-1560
"start_idx": s["start_idx"],  # для сопоставления с changepoints
"change_dp_pct": (round(s["change_dp_pct"], 1)
                  if s.get("change_dp_pct") is not None
                  and np.isfinite(s.get("change_dp_pct", float("nan")))
                  else None),
```

### Изменённые файлы

| Файл | Строки | Изменение |
|------|--------|-----------|
| `backend/services/segment_analysis_module.py` | 1549, 1557-1560 | +start_idx, +change_dp_pct в снапшот |
| `backend/static/js/chapter_render.js` | 2911-2963 | +ΔΔP колонка в HTML-таблице |

---

## 5. Скрытие колонки «Метка» при одинаковых CP

### Проблема
Колонка «Метка» показывала «только Q общ» для всех строк — избыточная информация.

### Решение
Колонка скрывается, если все changepoints имеют одинаковый `source`:

1. **Backend** (`_build_cp_rows`): возвращает флаг `hide_source_column`
2. **LaTeX**: условное отображение таблицы 5 или 6 колонок
3. **HTML (JS)**: аналогичная логика скрытия

### Изменённые файлы

| Файл | Строки | Изменение |
|------|--------|-----------|
| `backend/services/adaptation_report_service.py` | 6943-6991, 6622, 6680 | Возврат кортежа (rows, hide_source_column) |
| `backend/templates/latex/_attached_blocks.tex` | 1541-1573 | Условная таблица без "Метка" |
| `backend/static/js/chapter_render.js` | 2911-2963 | Условное скрытие колонки в HTML |

---

## 6. Исправление терминологии Q для LoRa-данных

### Проблема
Для данных LoRa (observation, adaptation, periods) есть только **один Q** (фактический/расчётный по давлению).
Термины "Q общий" / "Q рабочий" применяются **только** к данным заказчика (customer daily / well_daily).

Ранее код ошибочно показывал колонки "Q общ" / "Q раб" для LoRa-данных, где "Q раб" всегда был "—".

### Решение
Добавлен флаг `is_lora_segments` (backend) и `isLoraSegments` (JS) для условного отображения:

**LoRa данные (один Q):**
- Заголовок таблицы: "Q" (не "Q общ.")
- Описание сегмента: "Q +X%" (не "Q общ +X%")
- Intro графика: "Q (фактический дебит, рассчитанный по давлению)..."
- Секция "Сравнение Q общий ↔ Q рабочий": **скрыта**

**Customer данные (Q общий + Q рабочий):**
- Заголовки: "Q общ." / "Q раб."
- Описания: "Q общ +X%, Q раб +Y%"
- Intro: описание dual-Q analysis
- Секция сравнения: **показана**

### Изменённые файлы

| Файл | Строки | Изменение |
|------|--------|-----------|
| `backend/services/adaptation_report_service.py` | 6594-6599, 6678 | Флаг `is_lora_segments` |
| `backend/static/js/chapter_render.js` | 975-977 | Флаг `isLoraSegments` |
| `backend/static/js/chapter_render.js` | 1050 | "Q общ." → "Q" (уже сделано) |
| `backend/static/js/chapter_render.js` | 1107-1112 | Условный текст "Q" vs "Q общ" |
| `backend/static/js/chapter_render.js` | 1022-1037 | Условный intro для графика |
| `backend/static/js/chapter_render.js` | 1195-1196 | Условие `!isLoraSegments` для dual-Q секции |
| `backend/templates/latex/adaptation_report.tex` | 856-875 | Условие `not sb.is_lora_segments` |
| `backend/templates/latex/_attached_blocks.tex` | 1470 | Условная таблица (уже было) |

---

## 7. Фиксы: ΔΔP и is_lora_segments в PDF

### Проблема 1: is_lora_segments всегда False
`_fmt_num(None)` возвращает `"---"` (три минуса), но условие проверяло `"—"` (em-dash).

### Решение
```python
# adaptation_report_service.py строка 6597
# Было: row.get("q_working_fmt") == "—"
# Стало: row.get("q_working_fmt") == "---"
```

### Проблема 2: ΔΔP показывает "---" для всех строк
`_build_cp_rows` не имел fallback на `changepoints` (использовал только `cp_marks`) и на `segments` (использовал только `segments_extended`).

### Решение
```python
# adaptation_report_service.py строки 6626, 6630
cp_bullets = _build_cp_bullets(
    snap.get("cp_marks") or snap.get("changepoints") or [],  # +fallback
    snap.get("segments_extended") or snap.get("segments") or [],  # +fallback
)
cp_rows, hide_source_column = _build_cp_rows(
    snap.get("cp_marks") or snap.get("changepoints") or [],
    snap.get("segments_extended") or snap.get("segments") or [],
)
```

### Проблема 3: observation_segment не имел change_dp_pct
`observation_segment_service.py` не вычислял `change_pct` и `change_dp_pct`.

### Решение
Добавлена функция `_compute_segment_changes()`:
```python
# observation_segment_service.py строки 801-844
def _compute_segment_changes(segments: list[dict]) -> list[dict]:
    """Вычисляет change_pct и change_dp_pct между соседними сегментами."""
    for i, seg in enumerate(segments):
        if i == 0:
            seg["change_pct"] = seg["change_dp_pct"] = None
        else:
            prev = segments[i - 1]
            # change_pct = (curr.mean_q - prev.mean_q) / |prev.mean_q| * 100
            # change_dp_pct = (curr.mean_dp - prev.mean_dp) / |prev.mean_dp| * 100
```

Вызывается после `_compute_segment_trends` (строка 263).

### Изменённые файлы

| Файл | Строки | Изменение |
|------|--------|-----------|
| `backend/services/adaptation_report_service.py` | 6597 | `"—"` → `"---"` |
| `backend/services/adaptation_report_service.py` | 6626-6631 | +fallback на changepoints/segments |
| `backend/services/observation_segment_service.py` | 263, 801-844 | +_compute_segment_changes() |

---

## 8. Проверка

```bash
# Гибридный режим сегментов
curl "http://localhost:8000/api/segment-demo/override?well_id=21&date_from=2026-05-01&date_to=2026-05-31"

# HTML превью главы «Наблюдение»
# → текст должен быть выровнен по ширине с абзацными отступами
# → таблица метрик без колонки «Тренд»
# → таблица changepoints с колонкой ΔΔP
# → колонка «Метка» скрыта если все CP одного типа
# → таблица сегментов: колонка "Q" (не "Q общ.")
# → описание сегментов: "Q +X%" (не "Q общ +X%")
# → секция "Сравнение Q общий ↔ Q рабочий" НЕ показывается для LoRa

# PDF генерация
# → тот же текст, то же форматирование (PARITY)
```

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
