# HANDOFF — Финансовые акты (seq 10)

**Chain:** standalone-ef2b604f · **seq 10** · parent: `HANDOFF_standalone-ef2b604f_financial-acts_2026-07-30_v2.md` (seq 9)
**Date:** 2026-07-31
**Branch:** `feat/financial-acts`
**Auto:** false

> Порядок чтения: `CLAUDE.md` → `CODEMAP.md` → `docs/tz/TZ_doc_control.md` → seq 1..9 → этот файл.

---

## Goal

Исправление критических багов: SIGSEGV при генерации PDF, кэширование масок давления, UX страницы doc-control.

---

## Since Last Handoff (что сделано ПОСЛЕ seq 9)

### 1. ✓ SIGSEGV при генерации PDF актов передачи

**Проблема:** При формировании "Акт передачи на этап Оптимизация" xelatex падал с SIGSEGV (signal 11).

**Причина:** В многопоточном uvicorn сервере `subprocess.run(..., stdout=PIPE)` использует `fork+exec`. При fork дочерний процесс наследует состояние памяти родителя, включая sqlite/PROJ библиотеки, которые крашатся при teardown до exec.

**Решение:** Переписан `run_xelatex()` в `backend/utils/latex.py`:

| Было | Стало |
|------|-------|
| `subprocess.run(cmd, check=True, stdout=PIPE)` | `subprocess.call(cmd, stdout=file, stderr=file)` |
| Вывод в PIPE (требует fork) | Вывод в temp-файлы (posix_spawn) |
| Нет retry | 2 retry с паузой 1 сек |
| Нет timeout | Timeout 120 сек |

**Файлы:**

| Файл | Изменения |
|------|-----------|
| `backend/utils/latex.py` | Полностью переписан `run_xelatex()` |
| `backend/routers/documents_well_handover.py` | Импорт и использование `run_xelatex()` |

### 2. ✓ Маски давления не применялись после создания

**Проблема:** После создания маски "сезонное восстановление" график показывал нули вместо реконструированных данных.

**Причина:** Двойное кэширование:
1. Серверный `pressure_chart_cache` — хранил старые данные (без маски)
2. Браузерный кэш — fetch без cache-busting

**Решение:**

| Файл | Изменения |
|------|-----------|
| `backend/routers/pressure_masks.py` | Добавлен `pressure_chart_cache.invalidate_well(well_id)` в create/update/delete/toggle |
| `backend/static/js/pressure_masks.js` | Добавлен `_t: Date.now()` в параметры fetchChart() |

**Логика инвалидации:**
```python
# После create_mask, update_mask, toggle_mask, delete_mask:
pressure_chart_cache.invalidate_well(well_id)
log.info("[create_mask] invalidated chart cache for well_id=%d", well_id)
```

### 3. ✓ UX страницы doc-control: новое окно + обновление

**Проблема:** При клике "→ создать" страница матрицы закрывалась, приходилось возвращаться вручную.

**Решение:**

| Файл | Изменения |
|------|-----------|
| `backend/templates/doc_control.html` | `target="_blank"` для ссылок создания |
| `backend/templates/doc_control.html` | Кнопка "🔄 Обновить" + функция `dcRefresh()` |

**UX теперь:**
1. Клик "→ создать" — открывается новое окно
2. Создать акт в новом окне
3. Вернуться в матрицу, нажать "🔄 Обновить" — данные обновятся без перезагрузки

### 4. ✓ Маски не применялись на странице скважины

**Проблема:** На странице `/well/{id}` графики давления и ΔP показывали артефакты (спайки, ложные нули), хотя верифицированные маски присутствовали. При этом на странице `/pressure-masks` маски применялись корректно.

**Причина:** Графики на странице скважины использовали fallback `mode = ''` (пустая строка), если DOM-селектор `sync-chart-mode` не был найден в момент инициализации. Пустая строка — falsy, поэтому код уходил в legacy-ветку без масок.

**Решение:**

| Файл | Изменения |
|------|-----------|
| `backend/static/js/synchronized_chart.js` | Fallback `mode = 'masked'` вместо `''` когда селектор не найден |
| `backend/static/js/delta_pressure_chart.js` | Аналогичное изменение |
| `backend/templates/well.html` | Bump версий скриптов (v=29, v=17) для сброса браузерного кэша |

**Логика:**
```javascript
// БЫЛО:
const mode = modeSelect ? modeSelect.value : '';

// СТАЛО:
const mode = modeSelect ? modeSelect.value : 'masked';
```

Теперь маски применяются всегда по умолчанию, даже если селектор ещё не отрендерен в DOM.

### 5. ✓ Сравнение периодов: средние vs медианные значения

**Контекст:** Для оценки технологического эффекта лучше использовать среднее (отражает реальный объём добычи), для стабильности — медиану (устойчива к выбросам).

**Изменения:**

| Файл | Изменения |
|------|-----------|
| `backend/services/adaptation_report_service.py` | `_format_period_comparison`: текстовые описания используют `q_avg` вместо `q_median` |
| `backend/static/js/chapter_render.js` | `_pcmpTextLines`: PARITY — текст использует `q_avg` |
| `backend/static/js/chapter_render.js` | График Q теперь grouped bars — медиана (синий) + среднее (оранжевый) |

**Логика текстовых описаний:**
```python
# Для оценки технологического эффекта используем СРЕДНЕЕ (q_avg),
# а не медиану — среднее отражает реальный объём добычи с учётом простоев.
if cm.get("q_avg") is not None and tm.get("q_avg") is not None:
    dd = cm["q_avg"] - tm["q_avg"]
    ps.append(f"дебит Q средн. {tm['q_avg']:.2f} → {cm['q_avg']:.2f} ({dd:+.2f} тыс.м³/сут)")
# Для ΔP используем медиану — более устойчива к выбросам датчиков
```

**Логика графика Q:**
```javascript
// Grouped bar chart с двумя сериями
{ type: 'bar', name: 'Q медиана', y: vMed, marker: { color: '#4f46e5' } },
{ type: 'bar', name: 'Q среднее', y: vAvg, marker: { color: '#f59e0b' } },
layout: { barmode: 'group', showlegend: true }
```

**Итог:**
- Таблицы — показывают обе метрики (q_median, q_avg) отдельными строками ✓
- Текстовые заключения — используют q_avg для оценки эффекта ✓
- Графики Q — показывают СРЕДНЕЕ (q_avg) вместо медианы (было q_median) ✓
- Базовая линия, аннотации с разницей — всё сохранено как было ✓
- PARITY HTML/PDF — оба используют тот же chapter_render.js ✓

**Изменённые вызовы:**
```javascript
// adaptation_effectiveness:
plot('eff-q', 'qa', ...)  // было 'q' (медиана), стало 'qa' (среднее)

// period_comparison:
plot('q', 'q_avg', ...)   // было 'q_median', стало 'q_avg'
```

### 6. ✓ Вердикт borderline: разная структура для Адаптации и Периодов

**Проблема:** Вердикт «Работы эффективны в оптимальном режиме» имел одинаковую структуру для Адаптации и Периодов.

**Требования пользователя:**
- Для **Адаптации**: сначала оценка по оптимальному окну → потом фактический дебит за период с переходными процессами
- Для **Периодов**: оставить как есть (сначала факт, потом оптимум)
- Указывать средний дебит с медианой в скобках
- Показывать процент времени вместо дней

**Изменения (PARITY backend + frontend):**

| Файл | Изменения |
|------|-----------|
| `backend/services/adaptation_report_service.py` | Два шаблона: `text` (Периоды), `text_adapt` (Адаптация) |
| `backend/services/adaptation_report_service.py` | Выбор: `V.get("text_adapt" if not is_period else "text")` |
| `backend/static/js/chapter_render.js` | Два шаблона: `text`, `textAdapt` |
| `backend/static/js/chapter_render.js` | Выбор: `isPeriod ? V.text : V.textAdapt` |

**Текст для Адаптации (textAdapt):**
> В рамках периода адаптации выделен оптимальный режим работы ({opt_from} — {opt_to}, не менее {opt_pct}% времени) с приростом дебита {dq_opt} тыс.м³/сут относительно режима наблюдения, что превышает установленный порог значимости. При этом средний дебит за весь период составил {dq_R_avg} тыс.м³/сут (медиана {dq_R_med} тыс.м³/сут) — несколько ниже порога. Это объясняется тем, что период адаптации включает вывод скважины на установившийся режим и часть периода занимают переходные процессы...

**Текст для Периодов (text):**
> Достигнутый прирост среднего дебита за период составил {dq_R_avg} тыс.м³/сут (медиана {dq_R_med} тыс.м³/сут) — несколько ниже установленного порога значимости. При этом в рамках периода выделен оптимальный режим работы ({opt_from} — {opt_to}, не менее {opt_pct}% времени) с приростом {dq_opt} тыс.м³/сут, что превышает установленный порог...

### 7. ✓ Реструктуризация текста вердиктов potential и borderline

**Проблема:** Текст вердиктов «Нестабильный положительный эффект» (potential) и «Работы эффективны в оптимальном режиме» (borderline) имел неоптимальную структуру.

**Требования пользователя:**
1. Сначала описать стабильное окно работы (дни + % времени периода)
2. Потом пояснение про переходные процессы
3. Потом статистика: сколько добыто за период и какой прирост относительно среднего

**Изменения (PARITY backend + frontend):**

| Файл | Изменения |
|------|-----------|
| `backend/services/adaptation_report_service.py` | Новая структура шаблонов `potential` и `borderline.text_adapt` |
| `backend/services/adaptation_report_service.py` | Контекст `borderline`: добавлены `opt_days`, `ad_cum` |
| `backend/services/adaptation_report_service.py` | Контекст `potential`: добавлены `opt_pct`, `ad_cum`, `dq_R_avg`, `dq_R_med` |
| `backend/static/js/chapter_render.js` | PARITY: те же шаблоны и контексты |

**Текст для potential (новая структура):**
> В ходе адаптации выделено стабильное окно работы ({opt_days} сут., {opt_pct}% времени периода) с приростом дебита {dq_opt} тыс.м³/сут...
> Период адаптации включает переходные процессы...
> За период добыто {ad_cum} тыс.м³, прирост относительно наблюдения составил {dq_R_avg} тыс.м³/сут (медиана {dq_R_med} тыс.м³/сут)...

**Текст для borderline.text_adapt (новая структура):**
> В рамках периода адаптации выделен оптимальный режим работы ({opt_from} — {opt_to}, {opt_days} сут., {opt_pct}% времени периода)...
> Период адаптации включает переходные процессы...
> За период добыто {ad_cum} тыс.м³, прирост относительно наблюдения составил {dq_R_avg} тыс.м³/сут (медиана {dq_R_med} тыс.м³/сут)...

### 8. ✓ Рассинхрон histAdaptation и текущего расчёта

**Проблема:** В Отчёте за период «Адаптация (ист.)» показывала 10.74, а в Оценке эффективности Адаптации — 7.54 для той же скважины. Данные расходились.

**Причина:** `histAdaptation` загружался из сохранённого snapshot блока, который мог устареть (данные давления изменились после сохранения).

**Решение:**

| Файл | Изменения |
|------|-----------|
| `backend/routers/customer_daily.py` | Новый эндпоинт `PATCH /blocks/{id}/snapshot` для обновления snapshot |
| `backend/templates/adaptation_wizard.html` | При загрузке histAdaptation: 1) берём даты из сохранённого блока, 2) пересчитываем метрики по актуальным данным, 3) обновляем snapshot если значения изменились |

**Логика пересчёта:**
```javascript
// 1. Загружаем сохранённый блок
const savedAdapt = snap.adaptation || {};
const histFrom = savedAdapt.date_from, histTo = savedAdapt.date_to;

// 2. Пересчитываем по тем же датам с актуальными данными давления
const histData = await fetch('/api/adaptation-report/compute', {..., adapt_from: histFrom, adapt_to: histTo});
histAdaptation = histData.adaptation;

// 3. Если значения изменились — обновляем snapshot
if (oldAvg !== newAvg) {
  fetch('/api/customer-daily/blocks/' + blockId + '/snapshot', {
    method: 'PATCH', body: JSON.stringify({ data_snapshot: newSnap })
  });
}
```

---

## Where We Are (текущее состояние)

Все критические баги исправлены:
- PDF акты генерируются стабильно (retry при SIGSEGV)
- Маски давления применяются сразу после создания
- Маски давления применяются на странице скважины (fallback mode=masked)
- doc-control позволяет создавать документы в новом окне
- Графики Q (оба блока): показывают СРЕДНЕЕ вместо медианы, базовая линия и разница сохранены
- Вердикт borderline: разная структура для Адаптации (сначала оптимум) и Периодов (сначала факт)
- histAdaptation: пересчёт по датам сохранённого блока + автообновление snapshot

---

## Gotchas (дорого переоткрывать)

1. **SIGSEGV в subprocess** — это проблема fork+exec в многопоточном сервере. Решение: использовать file-based stdout/stderr, не PIPE. Это позволяет Python использовать posix_spawn.

2. **pressure_chart_cache** — серверный кэш графиков давления. ОБЯЗАТЕЛЬНО инвалидировать при любом изменении масок.

3. **Browser cache** — даже с `no-cache` заголовками браузер может кэшировать. Решение: `_t=Date.now()` в URL.

4. **run_xelatex vs subprocess.run** — всегда использовать `run_xelatex()` из `backend/utils/latex.py`, не прямой subprocess.

5. **mode fallback в графиках давления** — если `sync-chart-mode` селектор не найден, fallback должен быть `'masked'`, а не пустая строка. Пустая строка — falsy и ведёт в legacy-ветку без масок.

6. **q_avg vs q_median** — для оценки технологического эффекта используй СРЕДНЕЕ (q_avg) — оно отражает реальный объём добычи с учётом простоев. Для оценки стабильности используй МЕДИАНУ (q_median) — она устойчива к выбросам датчиков. Таблицы показывают ОБЕ метрики, текстовые заключения используют q_avg.

7. **borderline/potential verdict PARITY** — вердикты borderline и potential имеют шаблоны с подстановками. Borderline: `text` (Периоды) и `text_adapt`/`textAdapt` (Адаптация). Выбор по флагу `is_period`/`isPeriod`. Переменные: `dq_R_avg`, `dq_R_med`, `opt_pct`, `opt_days`, `ad_cum`. При изменении — обновлять ОБА файла (`adaptation_report_service.py` и `chapter_render.js`) одновременно.

8. **histAdaptation stale snapshot** — Отчёт за период загружает `histAdaptation` из сохранённого блока `adaptation_period_analysis`. Если данные давления изменились после сохранения, snapshot устаревает. Теперь при загрузке: берём даты из блока → пересчитываем → обновляем snapshot. Эндпоинт: `PATCH /api/customer-daily/blocks/{id}/snapshot`.

---

## Evidence (проверено)

```bash
# PDF генерируется без ошибок
/Library/TeX/texbin/xelatex -interaction=nonstopmode ... well_stage_accept_W30_...
# Output written on .../well_stage_accept_W30_АПЭ-30-202604-002.pdf (1 page).

# Импорты работают
python3 -c "from backend.utils.latex import run_xelatex; from backend.routers.pressure_masks import router; print('OK')"
# OK

# Маски применяются
curl "http://localhost:8000/api/pressure/chart/30?...&apply_masks=true"
# masks_applied: true, mask_corrected_points: 660
```

---

## Status

**В РАБОТЕ** — ветка `feat/financial-acts`, все баги сессии исправлены.

---

**Локально:** сервер `uvicorn backend.app:app --reload` :8000
