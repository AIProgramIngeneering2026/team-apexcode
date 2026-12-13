"""`notify.main.create` собирает webhook на HttpxSender с настройками из окружения."""

import pytest

from notify.adapters.ack import check_ack_body
from notify.adapters.httpx_sender import HttpxSender

HTTP_VARS = (
    "HTTP_ATTEMPT_TIMEOUT_SECONDS",
    "HTTP_MAX_ATTEMPTS",
    "HTTP_RETRY_PAUSE_SECONDS",
    "HTTP_TOTAL_DEADLINE_SECONDS",
)


@pytest.fixture
def captured(tmp_path, monkeypatch):
    """Подменяет HttpxSender шпионом, который запоминает аргументы конструктора."""
    monkeypatch.setenv("NOTIFY_DATABASE_URL", f"sqlite:///{(tmp_path / 'main.db').as_posix()}")
    for name in HTTP_VARS:
        monkeypatch.delenv(name, raising=False)
    seen: dict = {}

    class Spy(HttpxSender):
        def __init__(self, **kwargs):
            seen.update(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr("notify.adapters.httpx_sender.HttpxSender", Spy)
    return seen


def test_create_without_http_settings_uses_contract_defaults(captured):
    # Arrange
    from notify.main import create

    # Act
    create()

    # Assert
    assert captured.pop("body_check") is check_ack_body
    assert captured == {
        "attempt_timeout": 5.0,
        "max_attempts": 3,
        "retry_pause": 1.0,
        "total_deadline": 17.0,
    }


def test_create_reads_http_settings_from_environment(captured, monkeypatch):
    # Arrange
    monkeypatch.setenv("HTTP_ATTEMPT_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("HTTP_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("HTTP_RETRY_PAUSE_SECONDS", "0.5")
    monkeypatch.setenv("HTTP_TOTAL_DEADLINE_SECONDS", "6")
    from notify.main import create

    # Act
    create()

    # Assert
    assert captured.pop("body_check") is check_ack_body
    assert captured == {
        "attempt_timeout": 2.5,
        "max_attempts": 2,
        "retry_pause": 0.5,
        "total_deadline": 6.0,
    }


def test_create_with_invalid_http_setting_fails_at_startup(captured, monkeypatch):
    # Arrange: неверная настройка должна ронять запуск, а не первую отправку
    monkeypatch.setenv("HTTP_MAX_ATTEMPTS", "0")
    from notify.main import create

    # Act / Assert
    with pytest.raises(ValueError):
        create()