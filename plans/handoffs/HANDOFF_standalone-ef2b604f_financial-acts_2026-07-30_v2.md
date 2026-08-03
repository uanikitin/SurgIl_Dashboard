# HANDOFF — Финансовые акты (seq 9)

**Chain:** standalone-ef2b604f · **seq 9** · parent: `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-30.md` (seq 8)
**Date:** 2026-07-30
**Branch:** `main` · **merged**
**Auto:** false

> Порядок чтения: `CLAUDE.md` → `CODEMAP.md` → `docs/tz/TZ_doc_control.md` → seq 1..8 → этот файл.

---

## Goal

«Контроль полноты документации» — страница `/doc-control` показывает полный чек-лист обязательных документов для каждой скважины по сценариям жизненного цикла.

---

## Since Last Handoff (что сделано ПОСЛЕ seq 8)

### 1. ✓ Ссылки на создание для отсутствующих документов

**Задача:** При клике на отсутствующий документ (❌) перенаправлять на страницу создания.

**Реализовано:**

| Файл | Изменения |
|------|-----------|
| `doc_control_service.py` | Добавлен параметр `create_url` в `_doc_item()`, все вызовы передают URL создания |
| `doc_control.html` | JS `dcRenderDoc()` показывает «→ создать» для missing-документов |

**Типы документов и их страницы создания:**

| Тип | URL создания |
|-----|--------------|
| Акт приёма скважины | `/documents/well-handover/new?kind=well_acceptance` |
| Акт монтажа | `/documents/equipment/new?kind=install` |
| Акт демонтажа | `/documents/equipment/new?kind=remove` |
| Акт передачи | `/documents/well-handover/new?kind=well_transfer` |
| Акт приёма на этап | `/documents/well-handover/new?kind=well_stage_accept&stage=...` |
| План работ | `/documents/work-plans` |
| Отчёт адаптации | `/adaptation-report/wizard?well_id=...` |
| Финансовый акт | `/documents/financial-acts` |
| Акт расхода реагента | `/documents/reagent-expense/new?well_id=...&year=...&month=...` |

### 2. ✓ Merge в main

Ветка `feat/financial-acts` влита в `main` (коммит `b16c8f4`).

---

## Where We Are (текущее состояние)

Страница `/doc-control` полностью функциональна:
- 4 колонки: Скважина | Наблюдение | Адаптация | Оптимизация
- Документы с индикаторами ✓/❌/⚠️/⏳
- Ссылки «→ создать» для отсутствующих документов
- Автогенерация актов монтажа/демонтажа
- Экспорт PDF в папку

**Коммиты (последние):**

| SHA | Описание |
|-----|----------|
| `b16c8f4` | Merge branch 'feat/financial-acts' |
| `5f7c4a2` | feat(doc-control): ссылки на создание для отсутствующих документов |
| `9608dfa` | feat(doc-control): автогенерация актов монтажа и демонтажа |

---

## Gotchas (дорого переоткрывать)

1. **Event.well — это строка** (номер скважины "1367"), не `well_id`. Фильтровать по `Event.well == well_number`.

2. **Event.event_time**, не `event_date` — дата/время события в модели Event.

3. **doc.meta["act_date"] — ISO-строка** ("2026-07-15"), не объект date. Преобразовывать через `date.fromisoformat()`.

4. **Импорт Event:** `from backend.models.events import Event` (с 's').

5. **create_url** передаётся в `_doc_item()` и рендерится в JS как `<a href="...">→ создать</a>`.

---

## Evidence (проверено)

- Страница `/doc-control` загружается без ошибок
- Таблица показывает 4 колонки с документами
- Ссылки «→ создать» отображаются для отсутствующих документов
- Ветка влита в main

---

## Status

**ЗАВЕРШЕНО** — ветка `feat/financial-acts` влита в `main`, функционал готов.

---

**Локально:** сервер `uvicorn backend.app:app --reload` :8000
