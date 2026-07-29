# HANDOFF — Финансовые акты (seq 5)

**Chain:** standalone-ef2b604f · **seq 5** · parent: `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-16.md` (seq 4)
**Date:** 2026-07-22
**Branch:** `feat/financial-acts` · **закоммичено** до `d498126`
**Auto:** false

> Порядок чтения: `CLAUDE.md` → `CODEMAP.md` → `docs/tz/TZ_financial_acts.md` → seq 1..4 → этот файл.

---

## Goal

«Финансовые акты» — ежемесячный «Акт приёма-передачи выполненных работ» + «Счёт-фактура».

---

## Since Last Handoff (что сделано ПОСЛЕ seq 4)

1. **✓ Коммит `d498126`** — все изменения seq 4 закоммичены:
   - Сводная таблица с группировкой по типам работ
   - Русскоязычная нумерация: `Акт №1 01-30 июня 2026`
   - API `/catalog` расширен: items, totals, period

2. **🔧 Фикс LibreOffice PDF** — диагностирована и решена проблема:
   - Ошибка: «LibreOffice не создал PDF после 3 попыток»
   - Причина: GUI LibreOffice блокировал headless режим
   - Решение: `pkill -9 soffice` + очистка профилей `rm -rf backend/static/generated/temp/lo_*`

---

## Where We Are (текущее состояние)

Всё работает. Коммит `d498126` на ветке `feat/financial-acts`.

### Файлы в коммите

| Файл | Изменения |
|------|-----------|
| `backend/documents/services/financial_act.py` | `_MONTH_RU`, `_period_label_ru()`, новый формат `doc_number` |
| `backend/routers/financial_acts.py` | `/catalog` расширен: items, totals, period |
| `backend/templates/documents/financial_acts.html` | Сводная таблица с группировкой, цветами, итогами, USD |

---

## Gotchas (дорого переоткрывать)

1. **LibreOffice GUI блокирует headless** — если LibreOffice открыт как приложение, PDF не генерируется. Решение: закрыть GUI или `pkill -9 soffice`.

2. **Профили LibreOffice** — временные профили `lo_0`, `lo_1`, `lo_2` в `backend/static/generated/temp/` могут накапливаться. Безопасно удалять: `rm -rf backend/static/generated/temp/lo_*`.

3. **Кириллица в именах файлов** — новый формат `Акт №1 01-30 июня 2026.docx` работает корректно с LibreOffice на macOS.

4. См. также gotchas из seq 4.

## Evidence (проверено)

- PDF `Акт №1 01-30 июня 2026.pdf` генерируется успешно
- Сводка в UI показывает группы с цветами и подытогами
- Конвертация USD работает
- После `pkill soffice` проблема с генерацией решена

## Next Action

1. Влить `feat/financial-acts` в `main` (когда готово)
2. Мониторинг: если LibreOffice ошибки повторяются — добавить автоматический pkill перед конвертацией

**Локально:** сервер `uvicorn backend.app:app --reload --reload-dir backend` :8000.
