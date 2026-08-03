# HANDOFF — Финансовые акты (seq 8)

**Chain:** standalone-ef2b604f · **seq 8** · parent: `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-24.md` (seq 7)
**Date:** 2026-07-30
**Branch:** `feat/financial-acts` · **не закоммичено**
**Auto:** false

> Порядок чтения: `CLAUDE.md` → `CODEMAP.md` → `docs/tz/TZ_doc_control.md` → seq 1..7 → этот файл.

---

## Goal

«Контроль полноты документации» — страница `/doc-control` показывает полный чек-лист обязательных документов для каждой скважины по сценариям жизненного цикла.

---

## Since Last Handoff (что сделано ПОСЛЕ seq 7)

### 1. ✓ Полный чек-лист документов по сценариям

**Задача:** Показать ВСЕ обязательные документы для каждой скважины в зависимости от её этапов (Наблюдение / Адаптация / Оптимизация).

**Сценарии:**

| Сценарий | Этапы | Обязательные документы |
|----------|-------|------------------------|
| 1 | Только Наблюдение | Акт приёма скважины, акт монтажа, акт демонтажа, акт передачи |
| 2 | Наблюдение + Адаптация | + Акт приёма на этап, план работ, отчёт, фин. акт, СФ |
| 3 | Полный цикл (+ Оптимизация) | + Акт приёма на Оптимизацию, ежемесячные акты |

**Дополнительно:** Ежемесячные акты дозирования реагентов с первого вброса.

**Реализовано:**

| Файл | Изменения |
|------|-----------|
| `doc_control_service.py` | Новые функции: `compute_full_checklist()`, `_get_all_wells_with_stages()`, `_find_doc()`, `_doc_item()`, `_get_first_reagent_date()`, `_get_reagent_expense_acts()` |
| `doc_control.py` | Новый endpoint `/api/doc-control/full` |
| `doc_control.html` | JS: 4-колоночная таблица с документами по секциям |

### 2. ✓ Исправлены ошибки

| Ошибка | Причина | Исправление |
|--------|---------|-------------|
| `'str' has no attribute 'strftime'` | `doc.meta.get("act_date")` возвращает ISO-строку | `_doc_item()` теперь обрабатывает строки |
| `No module 'backend.models.event'` | Неверный путь импорта | `from backend.models.events import Event` |
| `Event has no attribute 'well_id'` | В модели Event поле `well` (строка), не `well_id` | `_get_first_reagent_date(well_number)` фильтрует по `Event.well` и `Event.event_time` |

---

## Where We Are (текущее состояние)

Страница `/doc-control` работает:
- 4 колонки: Скважина | Наблюдение | Адаптация | Оптимизация
- Каждый документ показан с индикатором статуса (✓/❌/⚠️/⏳)
- Документы сгруппированы по этапам

### Изменённые файлы (не закоммичено)

| Файл | Изменения |
|------|-----------|
| `backend/services/doc_control_service.py` | +200 строк: полный чек-лист по сценариям |
| `backend/routers/doc_control.py` | +6 строк: endpoint `/api/doc-control/full` |
| `backend/templates/doc_control.html` | JS: 4-колоночный рендеринг |

---

## Gotchas (дорого переоткрывать)

1. **Event.well — это строка** (номер скважины "1367"), не `well_id`. Фильтровать по `Event.well == well_number`.

2. **Event.event_time**, не `event_date` — дата/время события в модели Event.

3. **doc.meta["act_date"] — ISO-строка** ("2026-07-15"), не объект date. Преобразовывать через `date.fromisoformat()`.

4. **Импорт Event:** `from backend.models.events import Event` (с 's').

---

## Evidence (проверено)

- Страница `/doc-control` загружается без ошибок
- Таблица показывает 4 колонки
- Документы отображаются с правильными статусами

---

## Next Action

1. Закоммитить изменения
2. Влить `feat/financial-acts` в `main`

---

**Локально:** сервер `uvicorn backend.app:app --reload` :8000
