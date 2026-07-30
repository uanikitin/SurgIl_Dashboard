# HANDOFF: Реорганизация навигации wizard'а адаптационного отчёта

Дата: 2026-07-03
Файл: `backend/templates/adaptation_wizard.html`

## Резюме изменений

1. **CSS**: добавлены стили для разделителя и вспомогательных шагов
2. **state.steps**: добавлены поля `group` ('main'|'aux') и `displayOrder` (1-6 для основных)
3. **renderStepper()**: переписана логика — основные шаги с номерами, разделитель, вспомогательные с точками
4. **goToStep()**: отслеживание `lastMainStep` для корректной навигации
5. **navButtons()**: умная навигация (основные → по displayOrder, вспомогательные → возврат на lastMainStep)
6. **renderStep1()**: добавлена загрузка технических данных
7. **renderTiles()**: показывает только main-шаги в порядке displayOrder
8. **API endpoint**: добавлен `/api/wells/{well_id}/technical-data` для техданных скважины

## Новый порядок

**Основные (group: 'main'):**
| displayOrder | id | Название |
|--------------|----|----------|
| 1 | 1 | Скважина |
| 2 | 2 | Заказчик (B1) |
| 3 | 3 | Наблюдение (B2) |
| 4 | 5 | Адаптация |
| 5 | 8 | Периоды |
| 6 | 7 | Сборка отчёта |

**Вспомогательные (group: 'aux'):**
| id | Название |
|----|----------|
| 4 | Кросс-валидация |
| 6 | Сводное сравнение |
| 9 | Стабильность работ |

## Сохранённая обратная совместимость

- Числовые id шагов (1-9) НЕ изменены — WZ7_BLOCK_CATALOG.source работает как прежде
- include/status/data логика не затронута

## Новый API endpoint

**GET** `/api/wells/{well_id}/technical-data`

Возвращает технические данные скважины:
```json
{
  "construction": {
    "prod_casing_diam_mm": 168.0,
    "prod_casing_depth_m": 2500.0,
    "current_bottomhole_m": 2480.0,
    "horizon": "J-VII",
    "tubing_diam_mm": 73.0,
    "tubing_shoe_depth_m": 2450.0,
    "packer_depth_m": 2400.0,
    "adapter_depth_m": null,
    "pattern_stuck_depth_m": null,
    "choke_diam_mm": 10.0,
    "data_as_of": "2026-01-15"
  },
  "perforation": [
    {"interval_index": 1, "top_depth_m": 2410.0, "bottom_depth_m": 2420.0}
  ],
  "equipment": [
    {"type": "ПГА", "name": "ПГА-100", "installed_at": "2026-01-10", "document_id": 123}
  ]
}
```

Файл: `backend/api/wells.py`
