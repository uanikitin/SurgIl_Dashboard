# HANDOFF: Гарантия диапазона сегментов (min/max) через ruptures

**Дата:** 2026-07-20
**Коммиты:** `235acfd`, `e5dd239`, `e44fbff`
**Ветка:** `feat/financial-acts`

---

## 1. Проблема

Сегментный анализ мог давать:
- **0-1 сегмент** на ровных данных (мало информации для отчёта)
- **25-35 сегментов** на волатильных данных (избыточная детализация)

**Требование:** гарантировать **2-3 сегмента** независимо от волатильности данных.

---

## 2. Решение

Добавлена библиотека **ruptures** для детекции changepoints с гарантией диапазона:

### Параметры

| Параметр | Значение | Описание |
|----------|----------|----------|
| `min_n_segments` | 2 | Минимум сегментов (fallback) |
| `max_n_segments` | 0 | Максимум (0 = без ограничения) |

### Алгоритм

```
1. Детекция CP текущим алгоритмом
2. Если segments < min → ruptures.Binseg добавляет недостающие CP
3. Если segments > max → ruptures.Binseg оставляет только N-1 самых значимых CP
4. Сегментация по финальным CP
```

---

## 3. Изменённые файлы

| Файл | Изменение |
|------|-----------|
| `requirements.txt` | +`ruptures>=1.1.8` |
| `backend/services/segment_analysis_module.py` | +`min_n_segments=2` в SEGMENT_THRESHOLDS, fallback в `_segment_analysis` |
| `backend/services/timeseries_analyzer.py` | +`min_n_segments`, `max_n_segments` в AnalyzerConfig, fallback+ограничение в `analyze_timeseries` |
| `backend/routers/segment_demo.py` | +`max_n_segments` в AnalyzeRequest, передача в config |
| `backend/templates/segment_result.html` | +UI поле "Макс. сегм." |

---

## 4. Использование

### UI (Периоды / segment-demo)

1. Открыть страницу сегментного анализа
2. Установить **"Макс. сегм.: 3"** (или нужное значение)
3. Нажать **"Пересчитать"**
4. Получить ровно 3 сегмента

### API

```json
POST /api/segment-demo/analyze
{
  "well_id": 21,
  "date_from": "2026-05-01",
  "date_to": "2026-05-31",
  "max_n_segments": 3
}
```

---

## 5. Технические детали

### ruptures.Binseg

- **Модель:** `l2` (сумма квадратов отклонений)
- **min_size:** берётся из `min_segment_days` (по умолчанию 3)
- **predict(n_bkps=N):** возвращает N самых значимых changepoints

### Два модуля сегментации

| Модуль | Использование |
|--------|---------------|
| `segment_analysis_module.py` | PDF/отчёты (через `_segment_analysis`) |
| `timeseries_analyzer.py` | UI Периоды (через `analyze_timeseries`) |

Оба модуля теперь поддерживают min/max.

---

## 6. Проверка

```bash
# Тест API с ограничением
curl -X POST "http://localhost:8000/api/segment-demo/analyze" \
  -H "Content-Type: application/json" \
  -d '{"well_id": 21, "date_from": "2026-05-01", "date_to": "2026-05-31", "max_n_segments": 3}'

# Ожидаемый результат: segments=3, changepoints=2
```

---

🤖 Generated with [Claude Code](https://claude.com/claude-code)
