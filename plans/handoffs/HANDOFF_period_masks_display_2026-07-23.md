# HANDOFF: Отображение масок в отчёте за период

**Дата:** 2026-07-23
**Статус:** ✅ Завершено

## Проблема

1. Маски коррекции давления не отображались для скважины 30 в апрельском периодическом отчёте,
   хотя для мая они отображались корректно (HTML).
2. После исправления HTML-версии — маски не отображались в PDF-версии.

## Расследование HTML

1. Проверил данные в БД — маски существуют:
   - Апрель: 3 маски (379, 418, 419), из них 2 в диапазоне chart_data
   - Май: 2 маски (420, 421), обе в диапазоне

2. API `/api/pressure-masks` возвращает маски корректно

3. Блоки `period_full_analysis` (1153 и 1160) имели `masks: 0` в снапшоте —
   оба полагались на динамическую загрузку через JS

4. Динамическая загрузка `_fetchMasksIfNeeded` в `chapter_render.js` работала ненадёжно

## Расследование PDF

### Причина 1: Plotly-снапшоты (основной путь)

Plotly-снапшоты для PDF создаются через `plotly_png_service.render_chart_pngs()`.
Payload блоков берётся из `_list_blocks_payload()` в `customer_daily.py`.

**Проблема:** `_list_blocks_payload()` НЕ вызывала `enrich_blocks_with_masks()`,
в отличие от API `api_list_blocks()`. Маски не попадали в снапшот → Plotly
не рисовал их → PDF без масок.

### Причина 2: matplotlib fallback (запасной путь)

Если Plotly-рендер падает, используется matplotlib через
`render_adaptation_charts_from_snapshot` в `block_chart_renderer.py`.

**Проблема:** функция принимает параметр `masks`, но в `adaptation_report_service.py`
он не передавался; `get_blocks_for_report` не обогащала блоки масками.

## Решение

### 1. Загрузка масок с бэкенда — сервисная функция

Функция `enrich_blocks_with_masks` добавлена в `backend/services/customer_daily_service.py`:

```python
def enrich_blocks_with_masks(blocks: list[dict], well_id: int, db: Session) -> None:
    """Добавляет маски коррекции давления в data_snapshot.adaptation.masks.

    Для блоков period_full_analysis и adaptation_period_analysis, у которых
    есть chart_data, но нет masks — загружает маски из БД за период графика.
    """
```

Логика:
- Проверяет блоки на наличие `chart_data` и отсутствие `masks`
- Загружает маски из БД за период графика
- Применяет offset Kungrad (+5h)
- Инжектит маски в снапшот

### 2. Вызов в роутере (для HTML API)

Вызывается в `api_list_blocks` (GET `/api/customer-daily/blocks`):
```python
svc.enrich_blocks_with_masks(blocks, well_id, db)
```

### 3. Вызов для Plotly-снапшотов PDF (ГЛАВНОЕ ИСПРАВЛЕНИЕ)

Добавлен вызов в `_list_blocks_payload` (используется `plotly_png_service`):
```python
def _list_blocks_payload(...):
    ...
    # Обогащаем блоки масками коррекции давления — для Plotly-снапшотов PDF
    svc.enrich_blocks_with_masks(blocks, well_id, db)
    return {"blocks": blocks}
```

### 4. Вызов при сборке PDF (matplotlib fallback)

Вызывается в `get_blocks_for_report` для PDF-рендеринга:
```python
# В конце функции, после сбора всех блоков:
enrich_blocks_with_masks(result, well_id, db)
```

### 5. Передача масок в matplotlib рендерер

В `adaptation_report_service.py` добавлена передача масок:
```python
chart_data = adapt.get("chart_data") or []
events = adapt.get("events_for_chart") or []
masks = adapt.get("masks") or []  # ДОБАВЛЕНО

if chart_data:
    prefix = (TEMP_DIR / f"adapt_block_{block_id}_w{well_id}").resolve()
    paths = render_adaptation_charts_from_snapshot(chart_data, events, prefix, masks=masks)  # masks=masks
```

### 6. Единый жёлтый цвет масок

Изменён `_buildMaskShapesWithLabels` в `backend/static/js/chapter_render.js`:

```javascript
const MASK_COLOR_YELLOW = '#f59e0b';
const MASK_COLORS = {
  hydrate: MASK_COLOR_YELLOW,
  comm_loss: MASK_COLOR_YELLOW,
  sensor_fault: MASK_COLOR_YELLOW,
  gdis: MASK_COLOR_YELLOW,
  gsp_switch: MASK_COLOR_YELLOW,
  well_shutdown: MASK_COLOR_YELLOW,
  manual: MASK_COLOR_YELLOW,
  other: MASK_COLOR_YELLOW,
};
```

## Изменённые файлы

| Файл | Изменение |
|------|-----------|
| `backend/services/customer_daily_service.py` | +`enrich_blocks_with_masks()`, вызов в `get_blocks_for_report()` |
| `backend/routers/customer_daily.py` | +`enrich_blocks_with_masks()` в `_list_blocks_payload` (Plotly PDF) и `api_list_blocks` (HTML) |
| `backend/services/adaptation_report_service.py` | Передача `masks=masks` в `render_adaptation_charts_from_snapshot` |
| `backend/services/block_chart_renderer.py` | Единый жёлтый цвет `#f59e0b` в обеих функциях `_add_mask_zones` |
| `backend/static/js/chapter_render.js` | Единый жёлтый цвет для всех масок (HTML) |

## Проверка HTML

```bash
curl -s "http://localhost:8000/api/customer-daily/blocks?well_id=31&kinds=period_full_analysis" | \
python3 -c "import sys,json; [print(f'Block {b[\"id\"]}: {len(b.get(\"data_snapshot\",{}).get(\"adaptation\",{}).get(\"masks\",[]))} masks') for b in json.load(sys.stdin).get('blocks',[])]"
```

Ожидаемый результат:
```
Block 1160: 2 masks  # май
Block 1153: 2 masks  # апрель
```

## Проверка PDF

1. Открыть wizard, шаг 5 (Адаптация)
2. Создать блок `adaptation_period_analysis` для периода с масками
3. Перейти на шаг 7, собрать PDF
4. Открыть PDF — маски должны быть отображены жёлтыми зонами на графиках давления

## Архитектурные заметки

- JS fallback `_fetchMasksIfNeeded` оставлен для обратной совместимости
- Маски не сохраняются в БД блока — обогащаются на лету при запросе
- Формат масок в снапшоте: `{dt_start, dt_end, problem_type, correction_method, comment}`
- Единая точка обогащения масок — `enrich_blocks_with_masks` в сервисе
- PDF-рендерер `block_chart_renderer.py` уже имел функцию `_add_mask_zones` — нужна только передача данных
