# Раздельные ТОП-2 реагентов по Реакции и Эффективности

**Date:** 2026-07-16
**Status:** COMPLETED
**Bead(s):** none
**Epic:** Reagent Effectiveness Scoring Overhaul
**Chain:** `standalone-9a8aa2aa` seq `1`
**Parent:** `none — first in chain`
**Prior chain:** none — first in chain

---

## Reference Documents

- `CLAUDE.md` — project conventions, router workflow, parity rules
- `CODEMAP.md` — file relationships and invariants
- `plans/handoffs/HANDOFF_score_formula_refactor_2026-07-11.md` — prior split of Score into Reaction + Effectiveness

---

## The Goal

Изменить систему ранжирования ТОП-2 реагентов с единого комбинированного Score на **раздельные рейтинги**: отдельный ТОП по Реакции (reaction_score) и отдельный ТОП по Эффективности (effectiveness_score).

Это позволяет оператору видеть:
- Какой реагент **быстрее всего реагирует** (снижение ΔP после вброса)
- Какой реагент **наиболее эффективен** (стабильный результат, длительность плато)

Ранее использовался единый Score = dp_area×50% + above_baseline×30% + Q/шт×20%.

---

## Where We Are

**Backend:**
- `reagent_effectiveness_service.py` — добавлены поля `top_by_reaction` и `top_by_effectiveness` в результат `analyze_reagent_effectiveness()`
- Сортировка: `sorted(..., key=lambda s: s.reaction_score or 0, reverse=True)[:2]`
- Warning обновлён: проверка по `effectiveness_score < 40` вместо старого Score
- Empty return обновлён: включает оба новых поля как пустые списки

**Frontend JS:**
- `chapter_render.js` — новая функция `buildTopCard()` для отображения двух секций (ЭФФЕКТ. / РЕАКЦИЯ)
- Fallback логика: если `snap.top_by_reaction` пуст, но `scores` содержит `reaction_score` — вычисляем из scores
- Аналогичный fallback для `top_by_effectiveness`
- `reagent_analysis.js` — то же самое для страницы анализа реагентов

**LaTeX/PDF:**
- `adaptation_report_service.py` — новые переменные: `eff1_name`, `eff1_score`, `eff1_cat`, `eff2_*`, `react1_*`, `react2_*`
- Флаг `has_new_tops` для условного рендеринга
- Fallback: вычисление tops из `scores_raw` если отсутствуют в snapshot
- `_attached_blocks.tex` — условный блок: `if ab.has_new_tops` → новый формат, иначе старый

**Граф:**
- Обновлён через graphify: 1363 узла, 2840 рёбер, 102 сообщества
- Ключевые: Reagent Effectiveness, Chapter Render JS, Adaptation Report

---

## What We Tried (Chronological)

1. **Анализ текущей логики TOP-2**
   - Изучил `reagent_effectiveness_service.py` → нашёл старую сортировку по `s.Score`
   - Score = dp_area×50% + above_baseline×30% + Q/шт×20%
   - Результат: понял структуру, готов к изменению

2. **Предложил 4 варианта пользователю:**
   - A: сортировка только по effectiveness_score
   - B: комбинация 30/70 (reaction + effectiveness)
   - C: два раздельных топа
   - D: минимум из двух
   - Пользователь выбрал **вариант C**

3. **Реализация backend (reagent_effectiveness_service.py)**
   - Добавил вычисление `top_by_reaction` и `top_by_effectiveness`
   - Фильтрация: `with_reaction = [s for s in scores if s.reaction_score is not None]`
   - Сортировка: `sorted(..., reverse=True)[:2]`
   - Результат: backend возвращает два раздельных списка

4. **Реализация frontend (chapter_render.js)**
   - Создал `buildTopCard()` с двумя секциями
   - Зелёный цвет для ЭФФЕКТ., синий для РЕАКЦИЯ
   - Результат: карточка отображается корректно

5. **Проблема: старый формат всё ещё показывается**
   - Пользователь прислал скриншот — карточка показывала старый Score/Уровень
   - Причина: snapshot не содержал новые поля (старые данные)
   - Решение: добавить fallback логику

6. **Добавление fallback в три места:**
   - `chapter_render.js` — вычисление из `scores` если `top_by_*` пусты
   - `reagent_analysis.js` — аналогично
   - `adaptation_report_service.py` — вычисление из `scores_raw`
   - Результат: обратная совместимость со старыми snapshot'ами

7. **Обновление графа**
   - Запустил graphify --update
   - 88 изменённых файлов, 3 subagent'а для семантической экстракции
   - Результат: graph.json обновлён

---

## Key Decisions

1. **Раздельные топы вместо комбинированного Score** — пользователь выбрал вариант C, потому что разные метрики показывают разные аспекты эффективности реагента
2. **Fallback логика для обратной совместимости** — старые snapshot'ы не содержат `top_by_*`, но содержат `scores` с новыми полями → вычисляем из scores
3. **Три места для fallback** — chapter_render.js, reagent_analysis.js, adaptation_report_service.py — все точки рендеринга
4. **Цветовая индикация** — зелёный для Эффективности (результат), синий для Реакции (скорость)
5. **Условный рендеринг в LaTeX** — `has_new_tops` флаг позволяет показывать старый или новый формат

---

## Evidence & Data

### Изменения в файлах (git diff --stat)

| Файл | Изменения |
|------|-----------|
| reagent_effectiveness_service.py | +399 строк (включая предыдущие изменения) |
| chapter_render.js | +468 строк |
| adaptation_report_service.py | +696 строк |
| _attached_blocks.tex | +479 строк |

### Структура данных top_by_*

```python
# Формат элемента в top_by_reaction / top_by_effectiveness
{
    "reagent": "Reaсорб-3",
    "reaction_score": 80.5,
    "reaction_level": "Хорошая",
    "effectiveness_score": 72.3,
    "effectiveness_level": "Хорошая",
    ...
}
```

### Fallback алгоритм

```javascript
// chapter_render.js
let topEffectiveness = snap.top_by_effectiveness || [];
if (!topEffectiveness.length && scores.some(s => s.effectiveness_score != null)) {
  topEffectiveness = scores.slice()
    .filter(s => s.effectiveness_score != null)
    .sort((a, b) => (b.effectiveness_score || 0) - (a.effectiveness_score || 0))
    .slice(0, 2);
}
```

### Граф (graphify)

| Метрика | Значение |
|---------|----------|
| Nodes | 1363 |
| Edges | 2840 |
| Communities | 102 |
| Changed files | 88 |

---

## Code Analysis

**reagent_effectiveness_service.py:analyze_reagent_effectiveness()**
- Возвращает dict с полями: `scores`, `top_by_reaction`, `top_by_effectiveness`, `warnings`, `dp_curve`, etc.
- `top_by_reaction` — список из max 2 элементов, отсортированных по `reaction_score` desc
- `top_by_effectiveness` — аналогично по `effectiveness_score`

**chapter_render.js:buildTopCard()**
- Принимает `topEffectiveness` и `topReaction` массивы
- Строит HTML с двумя секциями
- Использует `score_to_level()` для категорий

**adaptation_report_service.py**
- Переменные `eff1_name`, `eff1_score`, `eff1_cat` для первого в топе по эффективности
- Флаг `has_new_tops = bool(top_by_effectiveness or top_by_reaction)`

---

## Files Changed

### Source code (Backend)

- `backend/services/reagent_effectiveness_service.py` — добавлены `top_by_reaction`, `top_by_effectiveness`, fallback warning
- `backend/services/adaptation_report_service.py` — новые LaTeX переменные, fallback из scores_raw

### Source code (Frontend)

- `backend/static/js/chapter_render.js` — buildTopCard(), fallback логика
- `backend/static/js/reagent_analysis.js` — fallback логика, обновлённое отображение лидеров

### Templates

- `backend/templates/latex/_attached_blocks.tex` — условный рендеринг нового/старого формата
- `backend/templates/well.html` — без изменений (использует chapter_render.js)

### Data & Results

- `graphify-out/graph.json` — обновлённый граф кодовой базы
- `graphify-out/GRAPH_REPORT.md` — отчёт по графу

---

## User Feedback & Preferences

1. **Выбор варианта C** — "с" — пользователь предпочёл раздельные топы вместо комбинированного
2. **"вот эту плитку нудно обновить"** — указал на проблему со старым форматом карточки
3. **"обнови хендоф и граф"** — запросил обновление документации и графа кода
4. **"мне нравится"** — положительная оценка предыдущих изменений (split Score → Reaction + Effectiveness)
5. **Мягкие категории** — ранее запросил изменить "Плохо" → "Требует внимания", "Посредственно" → "Умеренно"

---

## Where We're Going

1. **Тестирование** — проверить отображение на реальных данных скважин
2. **PDF генерация** — убедиться что плитка ЛИДЕРЫ корректно рендерится в PDF
3. **Старые snapshot'ы** — при необходимости пересохранить snapshot'ы чтобы включить `top_by_*`
4. **Документация** — обновить CODEMAP.md если нужно

---

## Risks & Blockers

1. **Старые snapshot'ы** — fallback работает, но лучше пересохранить для консистентности
2. **LaTeX переменные** — если `top_by_*` пуст и scores тоже пуст, плитка может показать пустые значения

---

## Open Questions

1. Нужно ли пересохранять все существующие snapshot'ы чтобы включить новые поля?
2. Стоит ли добавить миграцию для обновления snapshot'ов в БД?

---

## Quick Start for Next Session

```bash
# Key files to read first
backend/services/reagent_effectiveness_service.py  # scoring + tops
backend/static/js/chapter_render.js                # HTML rendering
backend/services/adaptation_report_service.py      # LaTeX variables

# Evidence / data files
graphify-out/graph.json                            # code graph
graphify-out/GRAPH_REPORT.md                       # graph report

# Verify current state
# Open /well/{well_id} and check "Эффективность реагентов" card
# Should show ЛИДЕРЫ with ЭФФЕКТ. and РЕАКЦИЯ sections

# Next action
# Test PDF generation to verify LaTeX conditional rendering works
```
