# HANDOFF: Фильтр по периодам + исправление xelatex SIGSEGV

**Дата:** 2026-07-31
**Статус:** Завершено

---

## 1. Фильтр по периодам/событиям на странице скважины

### Что сделано

Добавлена панель фильтрации на странице `/well/{id}`, позволяющая:

1. **Мультивыбор этапов (периодов)** — чекбоксы для этапов из `well_status` (Наблюдение, Адаптация, и т.д.)
   - Даты берутся из `well_status.grid[].items[].start/end`
   - При выборе нескольких этапов — объединение диапазонов (union)

2. **Выбор по событию** — dropdown со списком событий (вбросы, продувки, оборудование)
   - Событие = начало диапазона
   - Конец: либо другое событие из dropdown, либо ручной datetime-local

3. **Синхронизация** — при нажатии «Применить»:
   - Обновляются все графики через `window.updateAllCharts(undefined, undefined, startISO, endISO)`
   - Фильтруется таблица событий по дате
   - Пересчитывается статистика (вбросы, продувки)

### Изменённые файлы

| Файл | Изменение |
|------|-----------|
| `backend/templates/well.html` | Добавлена HTML-панель фильтра (строки ~990-1073), подключён JS (v=2) |
| `backend/static/js/period_filter.js` | **НОВЫЙ** — логика фильтра (~460 строк) |

### Исправленный баг

**Проблема:** фильтр не работал при нажатии «Применить».

**Причина:** вызов `updateAllCharts(null, null, startISO, endISO)` устанавливал `currentInterval = null`, что ломало URL API (`interval=null`).

**Решение:** заменено на `updateAllCharts(undefined, undefined, startISO, endISO)` — `undefined` не перезаписывает текущие значения.

### Как использовать

1. На странице скважины нажать кнопку «▶ Фильтр по этапам/событиям»
2. Выбрать режим: «По этапам» или «От события»
3. Отметить нужные периоды/события
4. Нажать «Применить» — графики и таблица отфильтруются
5. «Сброс» — возврат к 7-дневному периоду

---

## 2. Исправление xelatex SIGSEGV

### Проблема

При генерации PDF документов (акт передачи скважины) xelatex падал с SIGSEGV:
```
Command '['/Library/TeX/texbin/xelatex', ...] died with <Signals.SIGSEGV: 11>.
```

### Причина

В многопоточном сервере (uvicorn) использование `subprocess.run` с PIPE вызывает fork+exec. При fork многопоточного процесса с загруженными библиотеками PROJ/sqlite происходит SIGSEGV на teardown в forked child ДО exec.

### Решение

Переписан `backend/utils/latex.py` → `run_xelatex()`:

| До | После |
|----|-------|
| `subprocess.run` с PIPE | `subprocess.call` с выводом в файлы |
| fork+exec | posix_spawn (нет форка) |
| Простой retry | Retry с детекцией «не стартовал» |

Ключевые изменения:
- Вывод в temp-файлы вместо PIPE
- Абсолютные пути (`tex_abs`, `out_dir_abs`)
- Без параметра `cwd` (критично для posix_spawn)
- Детекция случая «xelatex не стартовал»: пустой вывод + нет .log файла

### Корневая причина (из crash report)

```
"CoreFoundation":["*** multi-threaded process forked ***"]
"libsystem_c.dylib":["crashed on child side of fork pre-exec"]
```

Стек: `fork` → `_pthread_atfork_child_handlers` → PROJ/SQLite cleanup → `sqlite3Close` → SIGSEGV

Python использует **posix_spawn** только если `close_fds=False` И `cwd=None`. Иначе — fork+exec.

### Изменённые файлы

| Файл | Изменение |
|------|-----------|
| `backend/utils/latex.py` | `run_xelatex()`: добавлен `close_fds=False` |
| `backend/services/daily_report_service.py` | `subprocess.call`: добавлен `close_fds=False` |
| `backend/services/flow_rate/report_service.py` | Убран `cwd=`, добавлен `close_fds=False` |
| `backend/services/flow_rate/segment_report_service.py` | Убран `cwd=`, добавлен `close_fds=False` |
| `backend/routers/equipment_documents.py` | Убран `cwd=`, добавлен `close_fds=False`, абс. пути |
| `backend/routers/documents_pages.py` | Добавлен `close_fds=False` |
| `backend/documents/generator.py` | Убран `cwd=`, добавлен `close_fds=False`, абс. пути |

---

## Связанные коммиты

- `b9d9fca` — аналогичное исправление в `daily_report_service.py` (ранее)

---

## Проверка

1. **Фильтр периодов:**
   - Открыть `/well/{id}`
   - Раскрыть панель фильтра
   - Выбрать этап → нажать «Применить»
   - Графики должны показать данные за выбранный период

2. **Генерация PDF:**
   - Создать «Акт передачи скважины на этап адаптации»
   - PDF должен сгенерироваться без ошибок SIGSEGV

---

## Зависимости

- `window.updateAllCharts(days, interval, start, end)` — в `synchronized_chart.js:3626`
- `window.wellEventsData` — данные событий для dropdown'ов
- `well_status.grid` — данные периодов из шаблона
