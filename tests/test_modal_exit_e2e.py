"""E2E-тест выхода из fullscreen-модалки анализа (РЕАЛЬНЫЙ браузер, Playwright).

Грузит ЖИВЫЕ static-файлы сервера (chapter_analysis_modal.js + chapter_tiles.css),
открывает модалку и проверяет, что она:
  • видна после открытия,
  • СКРЫТА после закрытия через ✕, кнопку «Закрыть» и ESC.

Это ловит баг, из-за которого `.amodal{display:flex}` перекрывал
`dialog:not([open]){display:none}` и модалка оставалась видимой после close()
(«выход не работает»).

Запуск:
    .venv/bin/uvicorn backend.app:app --port 8000   # сервер
    .venv/bin/pytest tests/test_modal_exit_e2e.py -v
"""
import os
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")

sync_api = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402


def _open_page(pw):
    browser = pw.chromium.launch()
    page = browser.new_page()
    # Заходим на любую same-origin страницу сервера, чтобы относительные
    # /static/... ресурсы грузились без CORS.
    resp = page.goto(BASE_URL + "/", wait_until="domcontentloaded")
    if resp is None:
        browser.close()
        pytest.skip(f"Сервер {BASE_URL} недоступен")
    page.add_style_tag(url="/static/css/chapter_tiles.css")
    page.add_script_tag(url="/static/js/chapter_analysis_modal.js")
    # Дождаться, что API модалки загрузилось
    page.wait_for_function("() => typeof window.openAnalysisModal === 'function'")
    return browser, page


def _open_modal(page):
    page.evaluate(
        "() => window.openAnalysisModal({"
        " title: 'TEST', kindBadgeHtml: '<span>b</span>',"
        " bodyHtml: '<div id=\"e2e-marker\">HELLO</div>' })"
    )


def _modal_visible(page):
    return page.evaluate(
        "() => { const d = document.querySelector('dialog.amodal');"
        " if (!d) return false;"
        " const cs = getComputedStyle(d);"
        " return d.hasAttribute('open') && cs.display !== 'none'; }"
    )


@pytest.fixture(scope="module")
def pw():
    try:
        with sync_playwright() as p:
            yield p
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Playwright недоступен: {e}")


def test_modal_opens_then_closes_via_x(pw):
    browser, page = _open_page(pw)
    try:
        _open_modal(page)
        assert _modal_visible(page), "после open модалка должна быть видна"
        assert page.locator("#e2e-marker").is_visible(), "контент тела должен быть виден"
        page.click("#amodal-close")  # ✕
        page.wait_for_timeout(200)
        assert not _modal_visible(page), "после ✕ модалка должна быть СКРЫТА (display:none)"
    finally:
        browser.close()


def test_modal_closes_via_footer_button(pw):
    browser, page = _open_page(pw)
    try:
        _open_modal(page)
        assert _modal_visible(page)
        page.click("#amodal-close-btn")  # «Закрыть»
        page.wait_for_timeout(200)
        assert not _modal_visible(page), "после «Закрыть» модалка должна быть скрыта"
    finally:
        browser.close()


def test_modal_closes_via_escape(pw):
    browser, page = _open_page(pw)
    try:
        _open_modal(page)
        assert _modal_visible(page)
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        assert not _modal_visible(page), "после ESC модалка должна быть скрыта"
    finally:
        browser.close()


def test_onclose_cleanup_runs_on_escape(pw):
    """ESC тоже должен запускать onClose (возврат секций в стэш)."""
    browser, page = _open_page(pw)
    try:
        page.evaluate(
            "() => { window.__closed = false;"
            " window.openAnalysisModal({ title:'T', bodyHtml:'<div>x</div>',"
            " onClose: () => { window.__closed = true; } }); }"
        )
        assert _modal_visible(page)
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        assert page.evaluate("() => window.__closed") is True, \
            "onClose должен вызываться при ESC (cleanup секций)"
    finally:
        browser.close()
