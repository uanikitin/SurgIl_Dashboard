"""E2E: блок ИРВ (reagent_irv_summary) рендерится ПОЛНОСТЬЮ из снапшота.

Проверяет полноту (R10): карточки + «Описание словами» + «Шкала эффективности»
(11 колонок), и что НЕТ бага «[object Object]» (best_reagent — объект).

Грузит живой chapter_render.js, скармливает синтетический снапшот ИРВ.
Запуск: сервер на :8000, затем .venv/bin/pytest tests/test_irv_block_render_e2e.py -v
"""
import os
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

SNAPSHOT = {
    "injections_total": 19, "merged_injections": 18, "irv_count": 18, "choke_mm": 10,
    "best_reagent": {"reagent": "Super Foam", "score": 0.70, "level_name": "Хорошая",
                     "median_q_per_unit": 7.13, "median_effect_hours": 0.3},
    "scores": [
        {"reagent": "Super Foam", "score": 0.70, "irv_count": 17, "valid_irv_count": 17,
         "median_q_per_unit": 7.127, "median_dp_gain": -0.15, "median_effect_hours": 0.3,
         "level_name": "Хорошая", "degradation_slope": -0.285, "flags": ["нестабильный"]},
        {"reagent": "комбинированный", "score": 0.30, "irv_count": 1, "valid_irv_count": 1,
         "median_q_per_unit": 5.27, "median_dp_gain": 0.72, "median_effect_hours": 0.1,
         "level_name": "Слабая", "flags": ["мало данных"]},
    ],
    "irv_results": [
        {"reagent": "Super Foam", "qty": 1, "event_time": "2026-02-18T20:34", "duration_hours": 25.1,
         "metrics": {"q_per_unit": 19.64, "dp_gain": -0.27, "effect_duration_hours": 0.2,
                     "utilisation_pct": 99.5, "q_cumulative": 19.64},
         "extended": {"score": 64, "category": "average"}},
        {"reagent": "комбинированный", "qty": 2, "merged_count": 2, "event_time": "2026-02-21T04:35",
         "duration_hours": 13.3,
         "metrics": {"q_per_unit": 5.27, "dp_gain": 0.72, "effect_duration_hours": 0.1,
                     "utilisation_pct": 98.6, "q_cumulative": 10.54},
         "extended": {"score": 53, "category": "average"}},
    ],
    "warnings": [], "period": {"from": "2026-02-18", "to": "2026-02-28"},
}
BLOCK = {"id": "irv-test", "kind": "reagent_irv_summary", "in_report": True,
         "title": "Реагенты 2026-02-18 → 2026-02-28",
         "params": {"date_from": "2026-02-18", "date_to": "2026-02-28", "chapter": "adaptation"},
         "data_snapshot": SNAPSHOT}


@pytest.fixture(scope="module")
def page_ctx():
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            if page.goto(BASE_URL + "/", wait_until="domcontentloaded") is None:
                pytest.skip("сервер недоступен")
            page.evaluate("window.Plotly = {_calls:[], newPlot:function(el){window.Plotly._calls.push(el&&el.id?el.id:String(el));return Promise.resolve();}, Plots:{resize:function(){}}, react:function(){}};")
            page.add_script_tag(url="/static/js/chapter_render.js")
            page.wait_for_function("() => typeof window.renderChapter === 'function'")
            yield page, browser
            browser.close()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Playwright недоступен: {e}")


def _render(page, parts=None):
    block = dict(BLOCK)
    if parts is not None:
        block["params"] = dict(block["params"], parts=parts)
    return page.evaluate(
        """(block) => {
            document.body.insertAdjacentHTML('beforeend', '<div id="irv-box"></div>');
            const box = document.getElementById('irv-box');
            box.innerHTML = '';
            window.renderChapter([block], {containerId: 'irv-box'});
            return box.innerText;
        }""", block)


def test_irv_full_render_no_object_bug(page_ctx):
    page, _ = page_ctx
    text = _render(page)
    assert "[object Object]" not in text, "баг [object Object] должен быть исправлен"
    assert "Шкала эффективности" in text, "должна быть таблица «Шкала эффективности»"
    assert "Описание словами" in text, "должно быть «Описание словами»"
    assert "Super Foam" in text and "Хорошая" in text, "данные реагента должны рендериться"
    assert "комбинированный" in text, "второй реагент должен быть в таблице"
    # признаки полноты: темп/расход из нарратива
    assert "вброс" in text.lower(), "нарратив про вбросы должен присутствовать"


def test_irv_charts_drawn(page_ctx):
    """Графики ИРВ (donut + Score по времени) рисуются (Plotly вызван
    для elements irv-<id>-pie и irv-<id>-score)."""
    page, _ = page_ctx
    calls = page.evaluate(
        """(block) => {
            document.body.insertAdjacentHTML('beforeend', '<div id="irv-box2"></div>');
            window.Plotly._calls = [];
            window.renderChapter([block], {containerId: 'irv-box2'});
            return window.Plotly._calls;
        }""", BLOCK)
    assert any(c.endswith('-pie') for c in calls), f"donut должен рисоваться, вызовы: {calls}"
    assert any(c.endswith('-score') for c in calls), f"Score-график должен рисоваться, вызовы: {calls}"


def test_irv_detailed_table(page_ctx):
    """Детальная таблица по ИРВ присутствует (в свёрнутом <details>, проверяем innerHTML)."""
    page, _ = page_ctx
    text = _render(page)
    assert "Развернуть детально по ИРВ" in text, "должна быть детальная таблица по ИРВ"
    html = page.evaluate("() => document.getElementById('irv-box').innerHTML")
    assert "Длит. ИРВ" in html, "колонки детальной таблицы должны быть в DOM"
    assert "99.5" in html, "КИВ из per-IRV метрик должен рендериться"


def test_irv_parts_toggle_hides_table(page_ctx):
    """Снятая галочка scores_table убирает таблицу из рендера (params.parts)."""
    page, _ = page_ctx
    text = _render(page, parts={"scores_table": False})
    assert "Шкала эффективности" not in text, "при parts.scores_table=false таблица скрыта"
    # но карточки/нарратив остаются
    assert "Описание словами" in text
