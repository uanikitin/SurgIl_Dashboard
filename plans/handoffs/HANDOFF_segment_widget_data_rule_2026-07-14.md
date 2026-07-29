# HANDOFF: Данные сегментного анализа — корень и решение (2026-07-14, переписан)

> **История:** первая версия этого хендофа (и запись в HANDOFF.md от 2026-07-11)
> описывала КОСТЫЛЬ — досчёт давлений из `chart_data` в слое сохранения/рендера.
> Костыль маскировал симптом и **не** чинил корень → проблема повторялась. Ниже —
> настоящий корень и решение. **Досчёты запрещены** (снапшот=полные данные анализа,
> рендер/сохранение только подставляют).

## Симптом
Таблица сегментов («Характеристики режимов…») показывает «—» в колонках Раб%, P_уст,
P_шл, ΔP — при этом на экране popup «Полный анализ» данные видны.

## КОРЕНЬ (настоящий)
Метрики сегмента (давления/простой) считает АНАЛИЗ и кладёт в сегмент. Но не все
эндпоинты, порождающие сегменты, это делали:

| Эндпоинт | Считал secondary_means (P/простой)? | до фикса |
|----------|-------------------------------------|----------|
| `/api/segment-demo/analyze` | да (`secondary_columns` + маппинг) | ✅ |
| page-render `/segment-analysis` | да | ✅ |
| `/api/segment-demo/manual-cp` (сдвиг перелома) | **НЕТ** — `compute_segments` только по дебиту | ❌ |
| `/api/segment-demo/recalc-segment` (пересчёт сегмента) | **НЕТ** — только первичный ряд | ❌ |

→ Как только оператор в popup правит сегмент (перелом/пересчёт), сегмент возвращается
**без** давлений. Дальше он сохраняется в снапшот неполным → «—» в таблице.
Именно поэтому нетронутые блоки полные, а отредактированные — пустые.

## РЕШЕНИЕ (в источнике, без досчётов)
Единая точка обогащения — `_enrich_segment_dict(d, primary_series)`
([backend/routers/segment_demo.py](../../backend/routers/segment_demo.py)):
маппит `secondary_means → mean_p_wellhead/mean_p_flowline/mean_dp/working_pct/mean_shutdown`.

Подключена во ВСЕХ 4 эндпоинтах, порождающих сегменты:
- `/analyze`, page-render — использовали свои копии, теперь общий хелпер;
- **`manual-cp`** — в `compute_segments` передаются вторичные ряды (`_SECONDARY_COLS`) →
  `secondary_means` → `_enrich_segment_dict`;
- **`recalc-segment`** — `secondary_means` досчитывается по диапазону сегмента в анализе
  → `_enrich_segment_dict`.

Итог: любой сегмент из любого эндпоинта — ПОЛНЫЙ (top-level `mean_p_*`). Снапшот полный.

## Слои — правило
1. **Анализ** (`segment_demo.py`, все 4 эндпоинта) — считает метрики один раз, кладёт в
   сегмент через `_enrich_segment_dict`.
2. **Сохранение** (`segment_blocks_widget._normalizeSegments`,
   `observation_segment_widget._buildSnapshot`) — только **копирует** `seg.mean_p_*`. Без досчётов.
3. **Экран/рендер** (`segment_result.html` таблица, `_renderSegmentsTable`,
   `chapter_render._buildSegmentBlockHtml`, PDF `_format_segment_analysis_for_observation`) —
   только **читают** `seg.mean_p_*`. Без досчётов, без `?? secondary_means`, без
   `?? chart_data`.

## Снятые костыли (2026-07-14, фаза 2)
- `observation_segment_widget._buildSnapshot` — убран meanInRange из chart_data + workingPct из downtime.
- `observation_segment_widget._renderSegmentsTable` — убраны meanInRange и secondary-fallback.
- `observation_segment_widget._displaySavedBlock` — убран миграционный досчёт (`calcMean`, `needsResave`).
- `segment_result.html` — убран display-fallback `?? secondary_means` + inline-досчёт workingPct;
  убран merge-по-num из `originalSegments` в `loadEditsFromStorage`.
- `segment_blocks_widget._normalizeSegments` — читает `seg.mean_p_*` напрямую (мой временный
  досчёт откачен).
- `chapter_render.js` / `adaptation_report_service.py` — render-time досчёты откачены ранее.

## Замороженные блоки
Снапшот frozen: старые/отредактированные-до-фикса блоки (напр. 985 «Май») сохранены
неполными → **пересоздать** (переанализ). Правка источника действует на НОВЫЕ сегменты.

## Известное (отдельно, pre-existing)
`working_pct` в `_enrich_segment_dict` считается по формуле `(1440−downtime)/1440`
(суточная), данные почасовые → ~100% почти всегда. Было и раньше в `/analyze`.
Исправлять формулу — отдельно (одно место — хелпер).

## Проверка
- Источник: in-process вызов `api_manual_changepoint`/`api_recalc_segment` (скв.21, Май) →
  сегменты содержат `mean_p_wellhead/mean_p_flowline/mean_dp/working_pct`. ✅
- Синтаксис: `node --check` (3 js) + `py_compile` (segment_demo). ✅
- ⚠️ Браузерный smoke-test popup (analyze → правка перелома/пересчёт → save → таблица
  полная) — выполнить на живом сервере (uvicorn `--reload` или рестарт).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
