# HANDOFF — Финансовые акты (seq 7)

**Chain:** standalone-ef2b604f · **seq 7** · parent: `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-23.md` (seq 6)
**Date:** 2026-07-24
**Branch:** `feat/financial-acts` · **закоммичено**
**Auto:** false

> Порядок чтения: `CLAUDE.md` → `CODEMAP.md` → `docs/tz/TZ_financial_acts.md` → seq 1..6 → этот файл.

---

## Goal

«Финансовые акты» — ежемесячный «Акт приёма-передачи выполненных работ» + «Счёт-фактура».

---

## Since Last Handoff (что сделано ПОСЛЕ seq 6)

### 1. ✓ Вердикт `potential` + режим `notes_only` для оценки эффективности

**Задача:** Расширить систему вердиктов для гибкой настройки экспертного заключения.

**Реализовано:**

| Функционал | Описание |
|------------|----------|
| Вердикт `potential` | «Нестабильный положительный эффект» — когда оптимальный режим выше порога, но средний за период ниже |
| Режим `notes_only` | Скрыть основной текст вердикта, показать только примечания (внешние факторы, задержка поставки) |

**PARITY Python ↔ JS:**

| Файл | Изменения |
|------|-----------|
| `adaptation_report_service.py` | `potential` в `EFF_EXPERT_VERDICTS`, авто-детекция в `_eff_auto_verdict` (оба раздела), `notes_only` в `_eff_compute_verdict` |
| `chapter_render.js` | Зеркальные изменения: `potential` в `EFF_EXPERT_VERDICTS`, `_effAutoVerdict`, `_effComputeVerdict` |

### 2. ✓ UI «Оценка эффективности» в разделе Адаптация (step 5)

**Задача:** Добавить плитку «Оценка эффективности» в раздел Адаптация по аналогии с разделом Периоды.

**Реализовано:**

1. **Новая плитка** в «Виды анализа» — 4-я карточка `⚖️ Оценка эффективности`
2. **Новая секция** `wz5-sec-effectiveness` — открывается в модалке при клике
3. **Полный набор контролов** (как в Периодах):
   - Тип графика / ориентация / цветовая схема
   - Чекбоксы отображения частей
   - Выбор вердикта (auto, effective, potential, borderline, reduced, insufficient, nodata)
   - Режим своего текста (off, replace, append, notes_only)
   - Чекбокс «Комментарий о внешних факторах»
   - Чекбокс «Примечание о задержке поставки» с текстовым полем
4. **Placeholder** — если анализ не запущен, показывается подсказка

**Файлы:**

| Файл | Изменения |
|------|-----------|
| `adaptation_wizard.html:8708-8719` | HTML-секция `wz5-sec-effectiveness` |
| `adaptation_wizard.html:9118,9123` | `secEffectiveness` добавлен в stash |
| `adaptation_wizard.html:9197-9207` | Плитка в массиве `tiles` |
| `adaptation_wizard.html:10817-10904` | `wz5RenderEffectivenessTile()` — рендер контролов |

---

## Where We Are (текущее состояние)

Все изменения применены, закоммичены.

### Изменённые файлы (этот коммит)

| Файл | Изменения |
|------|-----------|
| `backend/services/adaptation_report_service.py` | Вердикт `potential`, режим `notes_only` |
| `backend/static/js/chapter_render.js` | JS-зеркало: `potential`, `notes_only` |
| `backend/templates/adaptation_wizard.html` | Плитка + секция «Оценка эффективности» для Адаптации |

---

## Gotchas (дорого переоткрывать)

1. **PARITY Python ↔ JS** — при изменении логики вердиктов/режимов менять ОБА файла синхронно.

2. **Секции в stash** — `wz5SetupTiles()` переносит секции в stash при инициализации. Новые секции нужно добавлять в массив `[secTimeline, secSource, ..., secEffectiveness]`.

3. **display:none** — НЕ ставить на секции в HTML, иначе при переносе в модалку они останутся скрытыми.

4. **Placeholder при отсутствии данных** — `wz5RenderEffectivenessTile(r)` показывает подсказку если `r` не содержит `optimal`/`observation`.

---

## Evidence (проверено)

- Плитка «Оценка эффективности» появляется в Виды анализа (step 5)
- При клике открывается модалка с контролами
- Без запуска анализа — показывается placeholder
- После анализа — показываются настройки + превью

---

## Next Action

1. Влить `feat/financial-acts` в `main`
2. Проверить PDF-генерацию актов

---

**Локально:** сервер `uvicorn backend.app:app --reload` :8000
