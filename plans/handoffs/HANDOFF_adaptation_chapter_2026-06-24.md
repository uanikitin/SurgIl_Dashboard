# HANDOFF — Глава «Адаптация»: редизайн + парность HTML↔PDF (2026-06-24)

Скв. для проверки: **№128 = well_id 17**. Период адаптации 2026-02-17…27, наблюдение 2026-02-02…17.
Связанные доки: `plans/REQUIREMENTS_adaptation_2026-06-23.md` (все требования со статусом),
`plans/AUDIT_adaptation_chapter_2026-06-23.md` (3 рендера), `plans/SPEC_adaptation_chapter_redesign_2026-06-23.md`.
Память: `project_adaptation_effectiveness_block`.

## ГЛАВНЫЕ ПРАВИЛА (НЕ нарушать)
1. **Deliverable = редактируемый `.tex` + PDF** из LaTeX-генератора (инженер правит .tex в TeXStudio). НЕ HTML→PDF. (пользователь подтвердил вариант A 2026-06-24).
2. **Один источник — снапшот блока.** HTML рисует `chapter_render.js::renderChapter`; `.tex` (`adaptation_report.tex`) ОБЯЗАН по содержанию совпадать с HTML (парность). Графики в PDF = PNG тех же Plotly (`plotly_png_service.render_chart_pngs` снимает каждый `.js-plotly-plot` по id; в .tex — `\includegraphics{\VAR{plotly_charts['<id>']}}`).
3. Снапшот иммутабелен. Пользователь пересоздаёт блоки в мастере (Шаг 5) — текущие ID плавают (последние видели 567–573). Часть фиксов проявляется только на пересозданных блоках.
4. Изоляция глав: рендер фильтрует блоки строго по `params.chapter=='adaptation'` (в plotly_png_service шаблонах: `return CH ? (ch===CH) : true;`).
5. Сервер для проверки: `uvicorn backend.app:app --reload --reload-dir backend --reload-exclude '*.tex' --reload-exclude '*.html'` (Playwright в .venv иначе зацикливает reload). Запущен в фоне.

## АРХИТЕКТУРА (важно понять)
ТРИ поверхности рендера были рассинхронны; сведены к ОДНОМУ движку `renderChapter`:
- **Окно «Полный анализ» (Шаг 5)** — `adaptation_wizard.html::wz5RenderResult` теперь строит блоки из живых данных `r` и зовёт `renderChapter` (= отчёт). Интерактив (выбор R★, кнопки прикрепления) — отдельно.
- **Превью главы / отчёт** — `chapter_render.js::renderChapter`.
- **PDF (deliverable)** — `adaptation_report.tex` через xelatex (`preview_pdf_post`→`_build_pdf_response`). Кнопка возвращена на LaTeX-путь.
- `plotly_png_service.render_chapter_pdf()` (HTML→PDF, headless Chromium) СУЩЕСТВУЕТ как быстрый парность-preview, но НЕ деливерабл.

## СДЕЛАНО (всё в HTML/chapter_render.js + частично в .tex)
Блок «Полный анализ» (adaptation_period_analysis): 1.2 переходный текст ✅, 1.3 посуточный график простоя ✅(HTML+.tex), 1.4 стат-таблица ✅(HTML+.tex), 1.5 убран «Автоматическое описание» ✅, 1.6 события+плитки ✅(HTML+.tex), 1.7 убран встроенный сегментный анализ ✅, 1.8 тренд+метрики ✅(HTML+.tex), 1.9 методика R★ + отметка окна на графике Q ✅(HTML+.tex).
Реагенты (reagent_irv_summary): 2.1 заголовок «Анализ эффективности реагентов» ✅, 2.3 убрано «Описание словами» ✅, 2.4 описание метода ✅(HTML), 2.5 «Детализация по ИРВ»+тумблер ✅, 2.6 шрифты Score ✅, 2.7 таблица периодичности + детальный список ✅(HTML), 2.8 ступенчатая диаграмма интервалов (stair, цвет по реагенту) ✅(HTML), описания всех графиков ✅(HTML).
Сравнение: 3.1/3.2 богатая таблица B1/B2/R/R★ + дельты (ΔR vs B2, ΔR vs B1, ΔR★ vs B2), одна на A4 ✅(HTML+.tex).
3.3 НОВЫЙ блок `adaptation_effectiveness` ✅(HTML): 3 ОТДЕЛЬНЫХ графика (Дебит Q / Перепад ΔP / Нерабочее время) — столбики B1/B2/R/R★ (разные размерности) + дельты отдельно vs B2 и vs B1 + вердикт (пороги EFF_DQ_GOOD=3/EFF_DQ_MIN=1) + ручные «Рекомендации». Зарегистрирован: chapter_render.js (dispatch/_buildAdaptationEffectivenessHtml/_renderEffectivenessChart/PART_LABELS/badge), wizard (ADAPT_UNIQUE_KINDS/ADAPT_PART_LABELS/wz5AttachBlock/live-eff/кнопка «📊 Прикрепить Оценку эффективности»), customer_daily VALID_BLOCK_KINDS, plotly_png ADAPTATION_KINDS.

## ОСТАЛОСЬ — ПАРНОСТЬ .tex (главная незавершёнка)
В `.tex` мирроринг отстаёт от HTML. Нужно догнать `adaptation_report.tex` под HTML:

### Задача 9 — реагенты в .tex (kind reagent_irv_summary, секция ~2249+)
- Описание метода ПЕРЕД таблицей «Шкала эффективности» (2.4) — статический текст (см. chapter_render.js `_buildReagentIrvSummaryHtml`, блок перед scores table).
- Таблица «Анализ периодичности вбросов» (2.7): Среднее/Медиана/Мин/Макс/σ/CV интервалов + вывод «режим регулярный/нерегулярный» + детальный список интервалов (№, от/до вброса, реагент→реагент, интервал).
  - НУЖЕН расчёт в Python-форматтере `adaptation_report_service.py::_format_adaptation_block` (ветка reagent_irv_summary ~5874): посчитать интервалы из `snap.irv_results[].event_time` (отсортировать), отдать `ab.periodicity={mean,median,min,max,sd,cv,regime,rows:[{n,t0,t1,reagent_pair,h_fmt}]}`. Логику зеркалить из chapter_render.js (chip-строка + таблица).
- Ступенчатая диаграмма интервалов (2.8): `\includegraphics{\VAR{plotly_charts['irv-' ~ ab.block_id ~ '-intervals']}}` + подпись. (PNG снимается автоматически — контейнер `irv-{id}-intervals` рисуется renderChapter).
- Описания под графиками (круговая/Score/интервалы) — статический текст подписей (как в HTML).

### Задача 10 — блок adaptation_effectiveness в .tex
- УБРАТЬ секцию «Выводы (оценка эффективности)» из period-блока (.tex ~2130–2163) — она переезжает.
- ДОБАВИТЬ в цикл блоков (рядом с optimal_window/reagent ветками, ~2168/2211/2249) ветку `\BLOCK{ if ab.kind == 'adaptation_effectiveness' }`:
  - 3 фигуры в ряд: `plotly_charts['adapt-{id}-eff-q']`, `-eff-dp`, `-eff-down` (используй minipage 0.32 каждая).
  - Дельты: две группы «Относительно наблюдения (B2)» и «Относительно заказчика (B1)».
  - Вердикт (Заключение) + Рекомендации (params.recommendation).
- НУЖНА обработка kind=='adaptation_effectiveness' в форматтере `_format_adaptation_block`: читать snap {adaptation, optimal, observation, b1} + params.recommendation; посчитать дельты vs B2 и vs B1 + вердикт (логика _effectiveness уже есть — переиспользовать), отдать ab.eff_lines_b2/eff_lines_b1/effectiveness_verdict/effectiveness_recommendations/has_effectiveness.
- render_chart_pngs снимет eff-q/dp/down автоматически (контейнеры рисует _renderEffectivenessChart при renderChapter в headless).

### Прочее по желанию пользователя (НЕ начато)
- E: «общий тренд за весь период, разделить максимум 2–3 участка, описать поведение» — лёгкая сегментация в period-блоке (НЕ детальный segment_analysis, он отдельным блоком «далее»). Метод сегментации согласовать.

## КАК ПРОВЕРЯТЬ
1. py_compile изменённых .py.
2. Сервер уже с --reload-dir backend (см. правила). Дождаться /login=200.
3. `curl -s -o /tmp/w.pdf -w "%{http_code}" -X POST http://127.0.0.1:8000/api/adaptation-report/preview-pdf -H 'Content-Type: application/json' -d '{"well_id":17,"obs_from":"2026-02-02T00:00:00","obs_to":"2026-02-17T00:00:00","adapt_from":"2026-02-17T00:00:00","adapt_to":"2026-02-27T00:00:00","only_chapter":"adaptation","optimal_mode":"auto","optimal_window_days":3}'` → HTTP 200, открыть PDF через Read tool, сверить с HTML.
4. Существующие блоки иммутабельны → пользователь пересоздаёт в мастере (особенно для блока эффективности — кнопка «📊 Прикрепить Оценку эффективности»). Для теста можно вручную пропатчить снапшот блока (см. примеры в истории) — НО реальные данные подтянутся только при пересоздании.
5. Бэкап .tex перед правками; LaTeX падуч на спецсимволы (%, $, _, &, unicode ²³Δ ок через fontspec).

## РИСКИ / ГОТЧИ
- **git репозиторий ПОВРЕЖДЁН** (missing blob/tree, см. `git fsck`). Любой checkout/stash/reset опасен. Бэкап рабочего дерева: `…/SurgIl_Dashboard_WIP_backup_20260623_100322`. Закоммитить/лечить git ОТДЕЛЬНО, осторожно.
- Установлены LaTeX-пакеты в TinyTeX: `tcolorbox enumitem` (+environ, trimspaces) — без них xelatex падал.
- Дубли .tex: `adaptation_report.tex.new`, `.tex.bak_2026-06-21`, `.backup_before_chapter_render/` — удалить после стабилизации.
- НЕ переоткрывать решённое: графики PDF = Plotly-PNG (НЕ matplotlib); deliverable = editable .tex (НЕ HTML→PDF как финал).
