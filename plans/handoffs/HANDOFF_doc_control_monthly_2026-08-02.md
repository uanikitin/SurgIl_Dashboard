# HANDOFF: Помесячный контроль документов в doc-control

**Дата:** 2026-08-02
**Статус:** Завершено

## Что сделано

### 1. Модель и миграция
- **`backend/models/monthly_report_status.py`** — модель для хранения статуса отчётов (готов/утверждён)
- **`alembic/versions/mrs001_add_monthly_report_status.py`** — миграция для таблицы `monthly_report_status`
  - Поля: `well_id`, `stage`, `year`, `month`, `report_ready`, `report_approved`
  - Уникальный индекс: `(well_id, stage, year, month)`

### 2. Backend API (doc_control_service.py)

**Новые функции:**
- `get_monthly_doc_status(db)` — получить статусы по всем скважинам
- `update_monthly_report_status(db, well_id, stage, year, month, ...)` — обновить статус

**Изменения в `compute_full_checklist`:**
- `_build_stage_months()` — формирует помесячные данные для оптимизации:
  - `report_ready`, `report_approved` — галочки из БД
  - `has_act`, `act_doc_number`, `act_days`, `act_amount` — данные акта
  - `has_invoice`, `invoice_doc_number` — данные счёт-фактуры

- Адаптация: добавлены поля `end_year`, `end_month`, `report_ready`, `report_approved`

- Проверка отчёта адаптации: добавлен фильтр `.filter(PeriodReport.title.ilike("%адаптац%"))`

### 3. Frontend (doc_control.html)

**Логика разделения:**
- **Адаптация** — один блок с галочками (скважино-операция)
- **Оптимизация** — помесячные блоки с Отчёт/Акт/СФ

**Функции:**
- `dcRenderAdaptationReport(wellId, adaptation)` — блок отчёта адаптации с чекбоксами
- `dcRenderMonthsBlocks(wellId, stage, months)` — помесячные блоки для оптимизации
- `dcSetAdaptationReport(wellId, year, month, field, value)` — сохранение статуса адаптации
- `dcSetMonthlyReport(wellId, stage, year, month, field, value)` — сохранение статуса по месяцам

**UX:**
- Зелёный фон блока когда `report_ready=true`
- Динамическое обновление цвета при клике на чекбокс
- Акт показывает дни и сумму: `✓ ACT-26-06 29 дн. · 43 693 333 сум`

### 4. API endpoints (doc_control.py)

- `GET /api/doc-control/monthly-status` — получить статусы
- `POST /api/doc-control/monthly-status/{well_id}` — обновить статус

## Структура данных

### Адаптация (adaptation)
```json
{
  "period": "05.05.2026 — 14.05.2026",
  "completed": true,
  "docs": [...],
  "end_year": 2026,
  "end_month": 5,
  "report_ready": true,
  "report_approved": false
}
```

### Оптимизация (optimization.months)
```json
{
  "year": 2026,
  "month": 6,
  "label": "06.2026",
  "report_ready": false,
  "report_approved": false,
  "has_act": true,
  "act_doc_number": "ACT-26-06",
  "act_days": 29,
  "act_amount": 43693333,
  "has_invoice": true,
  "invoice_doc_number": "SF-001"
}
```

## Файлы изменены

- `backend/models/monthly_report_status.py` (создан)
- `backend/models/__init__.py` (импорт)
- `alembic/versions/mrs001_add_monthly_report_status.py` (создан)
- `backend/services/doc_control_service.py` (расширен)
- `backend/routers/doc_control.py` (2 новых endpoint)
- `backend/templates/doc_control.html` (UI логика)

## Зависимости

- Миграция `mrs001` зависит от `eff001`
- Требуется выполнить `alembic upgrade head`

---

## Обновление 2026-08-03

### 5. Исправление логики финансовых актов (financial_acts.py)

**Баг:** скважины с адаптацией и решением `mode="4.3.2"` (Неэффективна) попадали в список «продолжить» вместо «прекратить».

**Исправление:**
```python
# оптимизация: продолжить (по умолч.) / прекратить (stop_<well> отмечен)
stop_opt = [w for w in opt_wells if form.get(f"stop_{w}") is not None]
# адаптация: mode="4.3.2" (Неэффективна) → тоже прекратить
stop_adapt = [w for w in adapt_wells if decisions.get(w, {}).get("mode") == "4.3.2"]
excluded = stop_opt + stop_adapt
```

### 6. UX: сохранение выбранного документа (financial_acts.py + html)

**Проблема:** после пересборки/создания документа в preview показывался первый документ списка, а не редактируемый.

**Решение:** параметр `selected` в URL для сохранения выбора.

**Изменения в `_redirect`:**
```python
def _redirect(msg: str, msg_type: str = "success", selected: int | None = None):
    url = f"/documents/financial-acts?msg={quote(msg)}&msg_type={msg_type}"
    if selected:
        url += f"&selected={selected}"
    return RedirectResponse(url=url, status_code=303)
```

**Эндпоинты с `selected`:**
- Создание акта: `selected=doc.id`
- Создание СФ: `selected=inv.id`
- Изменение статуса: `selected=doc_id`
- Пересборка: `selected=doc2.id`

**JavaScript в шаблоне:**
```javascript
var selectedId = {{ selected|default('null') }};
var target = selectedId ? document.querySelector('.fa-actrow[data-id="'+selectedId+'"]') : null;
if(!target) target = document.querySelector('.fa-actrow');
if(target){ faPreview(target.dataset.id, target.dataset.num, target.dataset.type); }
```
