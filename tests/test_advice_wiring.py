"""Сборка `notify.main.create` с советами: переключатель ADVISOR и его настройки."""

import pytest
from fastapi.testclient import TestClient

ADVICE_PATHS = {"/notifications/{id}/advice", "/advice/{advice_id}/decision"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from notify.storage.migrate import upgrade

    url = f"sqlite:///{(tmp_path / 'wiring.db').as_posix()}"
    upgrade(url)
    monkeypatch.setenv("NOTIFY_DATABASE_URL", url)
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "30")
    monkeypatch.delenv("ADVISOR", raising=False)
    monkeypatch.delenv("ADVISOR_TIMEOUT_SECONDS", raising=False)
    return monkeypatch


def paths(app) -> set[str]:
    return set(app.openapi()["paths"])


def test_create_by_default_mounts_advice_routes_with_mock_advisor(env):
    from notify.main import create

    with TestClient(create()) as client:
        assert ADVICE_PATHS <= paths(client.app)


def test_create_with_advisor_off_does_not_mount_advice_routes(env):
    env.setenv("ADVISOR", "off")
    from notify.main import create

    with TestClient(create()) as client:
        assert not ADVICE_PATHS & paths(client.app)
        assert client.post("/notifications/x/advice").json()["error"]["code"] == "not_found"
        assert client.get("/health/live").status_code == 200


def test_create_with_unknown_advisor_fails_at_startup(env):
    env.setenv("ADVISOR", "gpt")
    from notify.main import create

    with pytest.raises(ValueError, match="ADVISOR"):
        create()


@pytest.mark.parametrize("value", ["0", "-1"])
def test_create_with_non_positive_advisor_timeout_fails_at_startup(env, value):
    env.setenv("ADVISOR_TIMEOUT_SECONDS", value)
    from notify.main import create

    with pytest.raises(ValueError, match="ADVISOR_TIMEOUT_SECONDS"):
        create()


def test_create_with_mock_advisor_gives_advice_end_to_end(env):
    import os

    from notify.domain.failure import FailureReason
    from notify.domain.notification import Notification
    from notify.main import create
    from notify.storage.engine import create_engine_for_url
    from notify.storage.sql import SqlNotificationRepository

    store = SqlNotificationRepository(create_engine_for_url(os.environ["NOTIFY_DATABASE_URL"]))
    notification = Notification.create("log", "ops", "hi")
    store.create(notification, "k", "h")
    claimed = store.claim(notification.id)
    claimed.fail(FailureReason.TIMEOUT, "late")
    assert store.finish(claimed, ())

    with TestClient(create()) as client:
        response = client.post(f"/notifications/{notification.id}/advice")

    assert response.status_code == 201
    assert response.json()["action"] == "check_delivery"
