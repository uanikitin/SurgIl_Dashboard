"""
Unit-тесты для _step_staleness_alert (P0).

БД и сеть не нужны: мокаем SessionLocal и _send_telegram_message.

Патчи:
  - "backend.db.SessionLocal" — lazy import внутри функции.
  - "backend.documents.services.notification_service._send_telegram_message"
  - "backend.settings.settings"
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import backend.services.pressure_pipeline as _pipeline_mod


def _fake_session(max_ts: datetime | None) -> MagicMock:
    """Mock SessionLocal, возвращает max_ts из pressure_latest."""
    fake_db = MagicMock()
    fake_db.execute.return_value.fetchone.return_value = (max_ts,)
    return MagicMock(return_value=fake_db)


def _fake_settings(stale_min: int = 90, cooldown_min: int = 180) -> MagicMock:
    s = MagicMock()
    s.PRESSURE_STALE_ALERT_MIN = stale_min
    s.PRESSURE_STALE_COOLDOWN_MIN = cooldown_min
    s.TELEGRAM_BOT_TOKEN = "fake-token"
    s.TELEGRAM_DEFAULT_CHAT_ID = "123456"
    return s


_SEND_PATH = (
    "backend.documents.services.notification_service._send_telegram_message"
)


# ---------------------------------------------------------------------------
# Тест (a): старые данные (5 ч) + пустой state → алерт отправлен 1 раз,
#            state-файл записан
# ---------------------------------------------------------------------------

def test_stale_data_sends_alert(tmp_path: Path):
    """Старые данные + пустой state → алерт отправляется ровно 1 раз."""
    _pipeline_mod._STALENESS_STATE_FILE = tmp_path / "staleness_alert.state"

    now_utc = datetime.now(timezone.utc)
    old_ts = now_utc - timedelta(hours=5)  # 300 мин >> порог 90 мин

    with (
        patch("backend.db.SessionLocal", _fake_session(old_ts)),
        patch("backend.settings.settings", _fake_settings()),
        patch(_SEND_PATH) as mock_send,
    ):
        result = _pipeline_mod._step_staleness_alert()

    assert result.get("alert_sent") is True, (
        f"ожидали alert_sent=True, получили: {result}"
    )
    assert mock_send.call_count == 1, (
        f"ожидали ровно 1 вызов send, получили {mock_send.call_count}"
    )

    state_file = _pipeline_mod._STALENESS_STATE_FILE
    assert state_file.exists(), "state-файл не создан после алерта"
    written = datetime.fromisoformat(state_file.read_text().strip())
    delta = abs(
        (now_utc.replace(tzinfo=None) - written.replace(tzinfo=None))
        .total_seconds()
    )
    assert delta < 5, f"state-файл содержит неожиданное время (delta={delta:.1f}с)"


# ---------------------------------------------------------------------------
# Тест (b): свежие данные (1 мин назад) → алерт НЕ отправлен
# ---------------------------------------------------------------------------

def test_fresh_data_no_alert(tmp_path: Path):
    """Свежие данные (1 мин) → send не вызывается."""
    _pipeline_mod._STALENESS_STATE_FILE = tmp_path / "staleness_alert.state"

    now_utc = datetime.now(timezone.utc)
    fresh_ts = now_utc - timedelta(minutes=1)

    with (
        patch("backend.db.SessionLocal", _fake_session(fresh_ts)),
        patch("backend.settings.settings", _fake_settings()),
        patch(_SEND_PATH) as mock_send,
    ):
        result = _pipeline_mod._step_staleness_alert()

    assert result.get("alert_sent") is False, (
        f"ожидали alert_sent=False (данные свежие), получили: {result}"
    )
    assert mock_send.call_count == 0, (
        f"send не должен вызываться для свежих данных, "
        f"вызван {mock_send.call_count} раз"
    )


# ---------------------------------------------------------------------------
# Тест (c): старые данные, но кулдаун ещё не истёк → алерт НЕ отправлен
# ---------------------------------------------------------------------------

def test_stale_data_within_cooldown_no_alert(tmp_path: Path):
    """Старые данные + недавний алерт (30 мин < кулдаун 180 мин) → не слать."""
    _pipeline_mod._STALENESS_STATE_FILE = tmp_path / "staleness_alert.state"

    now_utc = datetime.now(timezone.utc)
    old_ts = now_utc - timedelta(hours=5)  # 300 мин >> порог 90 мин

    # State: последний алерт 30 мин назад (< 180 мин кулдаун)
    state_file = _pipeline_mod._STALENESS_STATE_FILE
    recent_alert_ts = now_utc - timedelta(minutes=30)
    state_file.write_text(recent_alert_ts.isoformat())

    with (
        patch("backend.db.SessionLocal", _fake_session(old_ts)),
        patch("backend.settings.settings", _fake_settings()),
        patch(_SEND_PATH) as mock_send,
    ):
        result = _pipeline_mod._step_staleness_alert()

    assert result.get("alert_sent") is False, (
        f"ожидали alert_sent=False (кулдаун), получили: {result}"
    )
    assert "cooldown_remaining_min" in result, (
        f"ожидали поле cooldown_remaining_min, получили: {result}"
    )
    remaining = result["cooldown_remaining_min"]
    # Оставшийся кулдаун ≈ 150 мин (180 - 30)
    assert 140 < remaining <= 150, (
        f"cooldown_remaining_min вне диапазона 140–150: {remaining}"
    )
    assert mock_send.call_count == 0, (
        f"send не должен вызываться в кулдауне, "
        f"вызван {mock_send.call_count} раз"
    )
