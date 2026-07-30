# HANDOFF — Финансовые акты (seq 6)

**Chain:** standalone-ef2b604f · **seq 6** · parent: `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-22.md` (seq 5)
**Date:** 2026-07-23
**Branch:** `feat/financial-acts` · **НЕ закоммичено**
**Auto:** false

> Порядок чтения: `CLAUDE.md` → `CODEMAP.md` → `docs/tz/TZ_financial_acts.md` → seq 1..5 → этот файл.

---

## Goal

«Финансовые акты» — ежемесячный «Акт приёма-передачи выполненных работ» + «Счёт-фактура».

---

## Since Last Handoff (что сделано ПОСЛЕ seq 5)

### 1. ✓ Фикс XeLaTeX crash (период-отчёты)

**Проблема:** XeLaTeX падал с `Unable to load picture chart_adapt-XXX-pres.png` — путь в `plotly_charts` указывал на несуществующий PNG.

**Решение:** `backend/services/plotly_png_service.py:222-234`
```python
if png.exists() and png.stat().st_size > 100:
    result[cid] = str(png)
```
Добавлена проверка существования файла после скриншота перед добавлением в результат.

### 2. ✓ Фикс LibreOffice PDF (абсолютные пути)

**Проблема:** «LibreOffice не создал PDF после 3 попыток» — относительные пути не резолвились корректно при разных рабочих директориях.

**Решение:** `backend/documents/generator.py:541-639`
- Все пути теперь `.resolve()` — абсолютные
- Добавлен `logging.info()` для команды, return code, stdout/stderr
- Логируется список файлов в pdf_dir при ошибке

### 3. ✓ Фикс UniqueViolation при создании акта

**Проблема:** `duplicate key value violates unique constraint "documents_doc_number_key"` — документ с таким номером уже существовал, но не находился запросом.

**Причина:** Запрос искал по `doc_type_id + period_year + period_month`, но документ мог иметь другой `doc_type_id`.

**Решение:** `backend/documents/services/financial_act.py:464-474`
```python
# Fallback: ищем также по doc_number
existing_by_number = (db.query(Document)
                      .filter(Document.doc_number.like(f"Акт №% {period_label}"))
                      .all())
# Объединяем (без дубликатов по id)
```

### 4. ✓ Новый вердикт "potential" для оценки эффективности адаптации

**Задача:** Добавить вердикт для случая, когда оптимальный режим выше порога, но средний за период ниже — «переходные процессы с потенциалом».

**Условие срабатывания:**
- `dq >= eff_dq_good` (оптимальный Δ выше порога)
- `dq_r < eff_dq_good` (средний Δ за период ниже порога)

**Текст вердикта (3 абзаца):**
1. Контекст: переходные процессы адаптации, подбор ПАВ и режимов
2. Результат: найдено стабильное окно с приростом дебита
3. Рекомендация: продолжить с ориентацией на оптимальный режим

**Файлы (PARITY Python ↔ JS):**

| Файл | Изменения |
|------|-----------|
| `adaptation_report_service.py:7724` | Определение вердикта в `EFF_EXPERT_VERDICTS` |
| `adaptation_report_service.py:7811-7813` | Авто-детекция (Адаптация) в `_eff_auto_verdict` |
| `adaptation_report_service.py:7826-7828` | Авто-детекция (Периоды) в `_eff_auto_verdict` |
| `adaptation_report_service.py:7888-7892` | Подстановка шаблона в `_eff_compute_verdict` |
| `chapter_render.js:126` | JS-определение вердикта |
| `chapter_render.js:197-198` | JS авто-детекция (Адаптация) |
| `chapter_render.js:206-207` | JS авто-детекция (Периоды) |
| `chapter_render.js:249-253` | JS подстановка шаблона |

**Логика срабатывания (оба раздела):**
- Адаптация: `dq >= порог` И `dq_r < порог`
- Периоды: `dq >= порог` И `dq_r < порог` И `dq_r < порог - tolerance` (не borderline)

---

## Where We Are (текущее состояние)

4 фикса применены, сервер перезапущен. Изменения НЕ закоммичены.

### Изменённые файлы

| Файл | Изменения |
|------|-----------|
| `backend/services/plotly_png_service.py` | PNG existence check (lines 222-234) |
| `backend/documents/generator.py` | Absolute paths + logging (lines 541-639) |
| `backend/documents/services/financial_act.py` | Fallback search by doc_number (lines 464-474) |
| `backend/services/adaptation_report_service.py` | Вердикт `potential` (lines 7724, 7811-7813, 7885-7889) |
| `backend/static/js/chapter_render.js` | JS-зеркало вердикта `potential` (lines 126, 197-198, 247-251) |

---

## Gotchas (дорого переоткрывать)

1. **LibreOffice macOS + кириллица** — LibreOffice на macOS некорректно обрабатывает кириллицу в путях. Workaround: копируем в `_convert_{attempt}.docx` (ASCII), конвертируем, переименовываем PDF.

2. **Относительные vs абсолютные пути** — `self.output_dir` в `DocumentGenerator` — относительный путь `Path("backend/static/generated")`. При проверке `exists()` нужен `.resolve()`.

3. **UniqueViolation** — уникальный ключ на `doc_number`. При пересборке акта нужно искать существующий документ не только по `doc_type_id + period`, но и по паттерну `doc_number`.

4. **Temp файлы PNG** — графики для PDF генерируются во временную папку и не хранятся. Если скриншот не создался (Playwright race condition), путь не должен попадать в `plotly_charts`.

---

## Evidence (проверено)

- LibreOffice конвертация с ASCII именем работает (manual test)
- Сервер запущен с новым кодом
- Ожидается подтверждение от пользователя

---

## Next Action

1. Пользователь проверяет генерацию PDF акта
2. Если работает — закоммитить изменения
3. Влить `feat/financial-acts` в `main`

---

**Локально:** сервер `uvicorn backend.app:app --reload` :8000
