# PROMPT — «Восстановление результата из снапшота вместо пересчёта» (применить к разделу X)

Готовый промпт для новой сессии. Эталон уже сделан в главе **«Адаптация» (Шаг 5)** —
повторить тот же принцип в указанном разделе.

---

## Контекст / проблема
При каждом входе в раздел мастера результат анализа пропадает (`state` живёт только в
памяти вкладки, localStorage не используется) → оператор вынужден заново запускать тяжёлый
анализ. НО снапшоты сохранённых блоков уже содержат все нужные данные в БД. Значит пересчёт
не обязателен — результат можно ВОССТАНОВИТЬ из снапшотов.

## Задача
Реализовать восстановление результата раздела из сохранённых снапшотов блоков (без вызова
тяжёлого анализа). Кнопку «Рассчитать» оставить как ЯВНОЕ обновление.

## Инварианты (НЕ сломать)
1. Путь пересчёта (`<RunAnalysis>`) НЕ трогать — только добавить отдельный путь восстановления.
2. Изоляция глав: грузить ТОЛЬКО блоки этой главы (по `kinds` + предикат фильтра главы).
3. Снапшот — источник истины; восстановление лишь наполняет in-memory `lastResult`, блоки не
   переписывает.
4. Нет подходящего снапшота → поведение как раньше (нужен расчёт). Никаких падений.
5. Парность HTML↔PDF и `renderChapter` не затрагиваются.

## Реализация (по эталону «Адаптация»)
Эталонные функции в `backend/templates/adaptation_wizard.html`:
- `wz5BuildResultFromBlocks(blocks)` — ЧИСТАЯ: из сохранённых блоков собирает `lastResult`
  (`adaptation/optimal/observation/b1/comparison/chart_data` из `adaptation_period_analysis`
  + `irv` из `reagent_irv_summary`). Возвращает `null`, если ключевого блока нет.
  Помечает результат `_restored:true`, `_restored_at`.
- `wz5RestoreResultFromSnapshot()` — async: fetch `/api/customer-daily/blocks?well_id&kinds=…`
  → фильтр главы → `wz5BuildResultFromBlocks` → `state…lastResult=r` → `<RenderResult>(r)` →
  баннер.
- `wz5ShowRestoredBanner(r)` — синяя плашка «↩️ Восстановлено из снимка … — без пересчёта.
  Для свежих данных нажмите «Рассчитать»».
- Вызов на init шага: `if (d.lastResult) <RenderResult>(d.lastResult); else <Restore>();`

Для раздела X: определить, какие kinds блоков несут результат (аналог
`adaptation_period_analysis`), какие поля снапшота нужны `<RenderResult>`, и какой предикат
изоляции главы использовать.

## Проверка (ОБЯЗАТЕЛЬНО, перед сдачей)
1. JS парсится (`new Function`/`add_script_tag` в Chromium).
2. На РЕАЛЬНОМ снапшоте из БД (`list_blocks(db, well_id)`): `BuildResultFromBlocks` →
   `{<нужные поля>}` присутствуют, `_restored:true`.
3. `renderChapter` с восстановленными блоками рисует без `pageerror`.
4. Регресс: нет блока → `null`, старое поведение; «Рассчитать» перезаписывает `lastResult`.
Тест-каркас — как в эталоне (Playwright + chapter_render.js + plotly из vendor).

## Команды
- PDF/превью локально: xelatex есть (TinyTeX). Превью-PNG: `render_chart_pngs`.
- Hard-refresh статики; uvicorn `--reload` подхватывает Python.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
