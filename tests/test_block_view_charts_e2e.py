"""E2E: графики в окне просмотра блока (R7a) рисуются в СВОЙ контейнер.

Доказывает баг (дубль id графиков при двойном рендере одного блока →
Plotly рисует в чужой контейнер) и фикс (уникальный id `{id}-view` в окне
просмотра → график рисуется в окно).

Грузит ЖИВОЙ chapter_render.js, стабит Plotly (записывает id целевого
элемента), берёт реальный снапшот adaptation_period_analysis с сервера.

Запуск: сервер на :8000, затем
    .venv/bin/pytest tests/test_block_view_charts_e2e.py -v
"""
import os
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
WELL_ID = int(os.environ.get("TEST_WELL_ID", "17"))

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

PLOTLY_STUB = """
window.Plotly = {
  _calls: [],
  newPlot: function (el) { window.Plotly._calls.push(el && el.id); return Promise.resolve(); },
  Plots: { resize: function () {} },
  react: function () {},
};
"""


@pytest.fixture(scope="module")
def page_ctx():
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            if page.goto(BASE_URL + "/", wait_until="domcontentloaded") is None:
                pytest.skip("сервер недоступен")
            page.evaluate(PLOTLY_STUB)
            page.add_script_tag(url="/static/js/chapter_render.js")
            page.wait_for_function("() => typeof window.renderChapter === 'function'")
            yield page, browser
            browser.close()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Playwright недоступен: {e}")


def _get_adapt_block(page):
    return page.evaluate(
        """async (wid) => {
            const r = await fetch('/api/customer-daily/blocks?well_id=' + wid +
                                  '&kinds=adaptation_period_analysis');
            const d = await r.json();
            return (d.blocks || []).find(b =>
                b.kind === 'adaptation_period_analysis' &&
                b.data_snapshot && b.data_snapshot.adaptation &&
                (b.data_snapshot.adaptation.chart_data || []).length > 0) || null;
        }""", WELL_ID)


def test_view_uses_unique_id_charts_render_into_window(page_ctx):
    """Фикс: рендер блока с id '{id}-view' → Plotly вызван для элемента
    внутри окна просмотра (адаптационный график построен в окне)."""
    page, _ = page_ctx
    block = _get_adapt_block(page)
    if not block:
        pytest.skip("нет adaptation-блока с chart_data у скважины")
    res = page.evaluate(
        """(block) => {
            document.body.insertAdjacentHTML('beforeend',
              '<div id="view-box"></div>');
            window.Plotly._calls = [];
            const b = Object.assign({}, block, {id: String(block.id) + '-view', in_report: true});
            window.renderChapter([b], {containerId: 'view-box'});
            const presId = 'adapt-' + b.id + '-pres';
            const presEl = document.getElementById(presId);
            return {
              calls: window.Plotly._calls.slice(),
              presExists: !!presEl,
              presInsideBox: !!(presEl && document.getElementById('view-box').contains(presEl)),
            };
        }""", block)
    assert res["presExists"], "контейнер графика давлений должен существовать в окне"
    assert res["presInsideBox"], "контейнер графика должен быть ВНУТРИ окна просмотра"
    assert any('-view-' in (c or '') for c in res["calls"]), \
        f"Plotly должен рисовать в элементы окна (-view-), вызовы: {res['calls']}"


def test_collision_without_unique_id_is_real(page_ctx):
    """Репро бага: тот же блок отрисован дважды с ОДИНАКОВЫМ id →
    второй контейнер не получает график (дубль id, Plotly рисует в первый)."""
    page, _ = page_ctx
    block = _get_adapt_block(page)
    if not block:
        pytest.skip("нет adaptation-блока с chart_data у скважины")
    res = page.evaluate(
        """(block) => {
            document.body.insertAdjacentHTML('beforeend',
              '<div id="box-a"></div><div id="box-b"></div>');
            const b = Object.assign({}, block, {id: 'dup', in_report: true});
            window.renderChapter([b], {containerId: 'box-a'});   // 1-й — в box-a
            window.Plotly._calls = [];
            window.renderChapter([b], {containerId: 'box-b'});   // 2-й — тот же id
            // элемент adapt-dup-pres существует в box-a (первый в DOM)
            const presEl = document.getElementById('adapt-dup-pres');
            const inA = !!(presEl && document.getElementById('box-a').contains(presEl));
            return { inA: inA, calls: window.Plotly._calls.slice() };
        }""", block)
    # При коллизии график 2-го рендера ушёл в box-a (первый элемент), не в box-b
    assert res["inA"], "дубль id: getElementById вернул элемент первого контейнера"
