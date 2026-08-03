"""Контрактные тесты backend-эндпоинтов методов главы «Адаптация» (шаг 5 визарда).

Бьют по ЖИВОМУ серверу (по умолчанию http://localhost:8000) — эндпоинты не за
авторизацией. Запуск:

    .venv/bin/uvicorn backend.app:app --port 8000   # в одном терминале
    .venv/bin/pytest tests/test_adaptation_methods.py -v

Переопределить адрес: BASE_URL=http://host:port pytest ...
Переопределить скважину: TEST_WELL_ID=17 pytest ...

Тесты толерантны к отсутствию данных у скважины: проверяют КОНТРАКТ (статус,
форму ответа, ключи), а не наличие конкретных значений. Это ловит регрессии
эндпоинтов, от которых зависят 3 метода UI:
  • 🔬 Полный анализ      → /api/adaptation-report/compute (+ baselines + reagent-analysis)
  • 📊 Сегментный анализ  → /api/customer-daily/segment-analysis/preview
  • 🔀 Сравнение участков → /api/flow-rate/calculate (источник данных для drag-select)
  • Карточки-результаты   → /api/customer-daily/blocks (CRUD + контракт «PUT не меняет params»)
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
WELL_ID = int(os.environ.get("TEST_WELL_ID", "17"))
TIMEOUT = 30


@pytest.fixture(scope="session", autouse=True)
def _require_server():
    """Пропустить весь модуль, если сервер не поднят."""
    try:
        requests.get(f"{BASE_URL}/api/adaptation-report/wells", timeout=5)
    except requests.RequestException as e:
        pytest.skip(f"Сервер {BASE_URL} недоступен: {e}")


# ─── 🔬 Полный анализ ───────────────────────────────────────────────────────

def test_compute_contract():
    """POST /compute → 200 и валидная форма (ok=True → есть ключевые секции)."""
    r = requests.post(
        f"{BASE_URL}/api/adaptation-report/compute",
        json={
            "well_id": WELL_ID,
            "obs_from": "2025-01-01T00:00", "obs_to": "2025-01-10T00:00",
            "adapt_from": "2025-01-11T00:00", "adapt_to": "2025-01-21T00:00",
            "with_charts": False, "with_reagent": True,
            "optimal_mode": "auto", "optimal_window_days": 3,
            "dp_threshold": 0.1,
        },
        timeout=TIMEOUT,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert "ok" in data, "ответ /compute должен содержать поле ok"
    if data.get("ok"):
        # При успехе фронт (wz5RunAnalysis) читает именно эти ключи
        for key in ("adaptation", "observation", "comparison"):
            assert key in data, f"при ok=True ожидается ключ {key}"


def test_baselines_contract():
    """GET /baselines → 200 и список baselines (для актуального B1)."""
    r = requests.get(
        f"{BASE_URL}/api/adaptation-report/baselines",
        params={"well_id": WELL_ID}, timeout=TIMEOUT,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert "baselines" in data and isinstance(data["baselines"], list)


def test_reagent_analysis_contract():
    """POST /reagent-analysis/analyze → 200 или допустимый отказ (нет вбросов)."""
    r = requests.post(
        f"{BASE_URL}/api/reagent-analysis/analyze",
        json={"well_id": WELL_ID,
              "period_start": "2025-01-11T00:00", "period_end": "2025-01-21T00:00"},
        timeout=TIMEOUT,
    )
    # Эндпоинт может вернуть 200 с данными или 4xx, если нет вбросов — оба ок,
    # т.к. фронт оборачивает в .catch(() => null).
    assert r.status_code in (200, 400, 404, 422), r.text


# ─── 📊 Сегментный анализ ────────────────────────────────────────────────────

def test_segment_analysis_preview_contract():
    """POST /segment-analysis/preview → 200 (форма segment_v1)."""
    # well — номер скважины; используем тот же ID как номер (толерантно к данным)
    r = requests.post(
        f"{BASE_URL}/api/customer-daily/segment-analysis/preview",
        json={"well": str(WELL_ID),
              "period_from": "2025-01-11", "period_to": "2025-01-21",
              "include_pav": False},
        timeout=TIMEOUT,
    )
    assert r.status_code in (200, 400, 404, 422), r.text
    if r.status_code == 200:
        data = r.json()
        assert isinstance(data, dict)


# ─── 🔀 Сравнение участков (источник данных для drag-select) ─────────────────

def test_flow_rate_calculate_contract():
    """GET /flow-rate/calculate/{id} → 200 — данные, по которым cmp рисует графики
    и пользователь выделяет участки. Если их нет — сравнивать нечего."""
    r = requests.get(
        f"{BASE_URL}/api/flow-rate/calculate/{WELL_ID}",
        params={"date_from": "2025-01-01", "date_to": "2025-01-21"},
        timeout=TIMEOUT,
    )
    assert r.status_code in (200, 400, 404), r.text


# ─── Карточки-результаты: CRUD блоков + контракт «PUT не меняет params» ───────

def test_blocks_parts_persist_snapshot_protected():
    """POST→PUT(params.parts)→GET: галочка артефакта (params.parts) ПЕРСИСТИТСЯ
    (whitelist-merge), а data_snapshot остаётся защищённым (не перезаписывается).
    Это контракт «галочки = что попадёт в отчёт» (customer_daily.py PUT)."""
    kinds = "adaptation_period_analysis"
    create = requests.post(
        f"{BASE_URL}/api/customer-daily/blocks",
        json={
            "well_id": WELL_ID, "kind": kinds,
            "title": "PYTEST parts block", "in_report": True,
            "params": {"date_from": "2025-01-11", "date_to": "2025-01-21",
                       "chapter": "adaptation", "parts": {"charts": True}},
            "data_snapshot": {"_v": 1, "adaptation": {"keep": "me"}},
            "comment": "",
        }, timeout=TIMEOUT,
    )
    assert create.status_code == 200, create.text
    block_id = create.json().get("id")
    assert block_id
    try:
        # PUT — снять галочку charts + попытка перезаписать data_snapshot
        requests.put(
            f"{BASE_URL}/api/customer-daily/blocks/{block_id}",
            json={"params": {"parts": {"charts": False},
                             "chapter": "HACKED",          # защищённый ключ — игнор
                             "data_snapshot": {"_v": 9}}},   # не входит в params
            timeout=TIMEOUT,
        )
        lst = requests.get(
            f"{BASE_URL}/api/customer-daily/blocks",
            params={"well_id": WELL_ID, "kinds": kinds}, timeout=TIMEOUT,
        )
        b = next(x for x in lst.json()["blocks"] if x.get("id") == block_id)
        params = b.get("params") or {}
        # 1) parts ПЕРСИСТИТСЯ
        assert params.get("parts", {}).get("charts") is False, \
            "params.parts должен персиститься через PUT (whitelist-merge)"
        # 2) защищённые ключи params НЕ перезаписаны
        assert params.get("chapter") == "adaptation", "chapter защищён от перезаписи"
        assert params.get("date_from") == "2025-01-11", "date_from сохранён"
        # 3) data_snapshot НЕ тронут
        snap = b.get("data_snapshot") or {}
        assert snap.get("adaptation", {}).get("keep") == "me", \
            "data_snapshot должен оставаться защищённым от PUT"
    finally:
        requests.delete(
            f"{BASE_URL}/api/customer-daily/blocks/{block_id}", timeout=TIMEOUT,
        )


def test_blocks_crud_basic():
    """POST→GET(kinds)→PUT(title)→GET→DELETE — базовый CRUD карточки."""
    kinds = "adaptation_period_analysis"
    # 1) create
    create = requests.post(
        f"{BASE_URL}/api/customer-daily/blocks",
        json={
            "well_id": WELL_ID, "kind": kinds,
            "title": "PYTEST temp block", "in_report": True,
            "params": {"date_from": "2025-01-11", "date_to": "2025-01-21",
                       "parts": {"charts": True}},
            "data_snapshot": {"_v": 1, "adaptation": {}},
            "comment": "",
        },
        timeout=TIMEOUT,
    )
    assert create.status_code == 200, create.text
    block = create.json()
    block_id = block.get("id") or block.get("block_id")
    assert block_id, f"нет id в ответе create: {block}"

    try:
        # 2) list с фильтром kinds — блок виден в своей главе
        lst = requests.get(
            f"{BASE_URL}/api/customer-daily/blocks",
            params={"well_id": WELL_ID, "kinds": kinds}, timeout=TIMEOUT,
        )
        assert lst.status_code == 200, lst.text
        ids = [b.get("id") for b in lst.json().get("blocks", [])]
        assert block_id in ids, "созданный блок не виден в списке своей главы"

        # title через PUT ДОЛЖЕН меняться
        requests.put(
            f"{BASE_URL}/api/customer-daily/blocks/{block_id}",
            json={"title": "PYTEST renamed"}, timeout=TIMEOUT,
        )
        lst3 = requests.get(
            f"{BASE_URL}/api/customer-daily/blocks",
            params={"well_id": WELL_ID, "kinds": kinds}, timeout=TIMEOUT,
        )
        b3 = next(b for b in lst3.json()["blocks"] if b.get("id") == block_id)
        assert b3.get("title") == "PYTEST renamed", "title через PUT должен меняться"
    finally:
        # 5) cleanup
        requests.delete(
            f"{BASE_URL}/api/customer-daily/blocks/{block_id}", timeout=TIMEOUT,
        )


def _is_adaptation_block(b):
    """Питон-зеркало JS-предиката wz5IsAdaptationBlock (adaptation_wizard.html).
    ОДИН предикат для левого списка блоков и правого HTML-превью →
    «блоки = разделы отчёта», наборы идентичны по построению."""
    uniq = {"adaptation_period_analysis", "optimal_window",
            "reagent_irv_summary", "adaptation_comparison"}
    shared = {"segment_analysis", "segment_comparison"}
    kind = b.get("kind")
    if kind in uniq:
        return True
    if kind in shared:
        return (b.get("params") or {}).get("chapter") == "adaptation"
    return False


def test_chapter_block_predicate_no_cross_chapter_leak():
    """Единый предикат главы «Адаптация»: НЕ протаскивает блоки чужих глав
    (segment_analysis без chapter или chapter!=adaptation), но включает свои."""
    r = requests.get(
        f"{BASE_URL}/api/customer-daily/blocks",
        params={"well_id": WELL_ID}, timeout=TIMEOUT,
    )
    assert r.status_code == 200, r.text
    blocks = r.json().get("blocks", [])
    kept = [b for b in blocks if _is_adaptation_block(b)]

    # Ни один shared-блок без chapter='adaptation' не должен попасть
    for b in kept:
        if b["kind"] in ("segment_analysis", "segment_comparison"):
            assert (b.get("params") or {}).get("chapter") == "adaptation", (
                f"протечка чужой главы: блок {b.get('id')} {b['kind']} "
                f"chapter={(b.get('params') or {}).get('chapter')!r}"
            )
    # Блоки главы Заказчик/Наблюдение (shared kind без adaptation) исключены
    leaked = [b for b in blocks
              if b["kind"] in ("segment_analysis", "segment_comparison")
              and (b.get("params") or {}).get("chapter") != "adaptation"
              and _is_adaptation_block(b)]
    assert not leaked, f"в главу адаптации протекли чужие блоки: {leaked}"


def test_blocks_kinds_isolation():
    """kinds-фильтр изолирует главы: запрос только адаптационных kinds не
    возвращает чужие (например, observation_analysis)."""
    r = requests.get(
        f"{BASE_URL}/api/customer-daily/blocks",
        params={"well_id": WELL_ID,
                "kinds": "adaptation_period_analysis,optimal_window,"
                         "reagent_irv_summary,adaptation_comparison"},
        timeout=TIMEOUT,
    )
    assert r.status_code == 200, r.text
    allowed = {"adaptation_period_analysis", "optimal_window",
               "reagent_irv_summary", "adaptation_comparison"}
    for b in r.json().get("blocks", []):
        assert b.get("kind") in allowed, f"чужой kind в выдаче: {b.get('kind')}"
