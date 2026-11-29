"""Обычный путь через API (S1, S3, S4): создать → получить состояние → получить результат."""

import uuid

from tests.api.helpers import KEY, assert_error, post_notification, valid_body


def test_create_returns_201_with_accepted_notification(client):
    """201, id (UUID), status=accepted, failure_reason=null, заголовок X-Correlation-ID."""
    response = post_notification(client)
    assert response.status_code == 201, response.text
    body = response.json()
    uuid.UUID(body["id"])  # формат UUID
    assert body["status"] == "accepted"
    assert body["failure_reason"] is None
    assert body["failure_detail"] is None
    assert body["channel"] == "webhook"
    assert body["recipient"] == "https://example.org/hook"
    assert body["message"] == "Готово"
    assert response.headers["X-Correlation-ID"]


def test_get_returns_notification_with_empty_attempts(client):
    created = post_notification(client).json()
    response = client.get(f"/notifications/{created['id']}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == created["id"]
    assert body["status"] == "accepted"
    assert body["attempts"] == []


def test_full_path_create_process_get_result(client, repo, registry):
    """создать → Worker.run_once() → GET: delivered и одна успешная попытка."""
    from notify.domain.dispatcher import Dispatcher
    from notify.worker import Worker

    created = post_notification(client).json()
    worker = Worker(repo, Dispatcher(registry), poll_interval=0.01)
    assert worker.run_once() == 1

    response = client.get(f"/notifications/{created['id']}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "delivered"
    assert body["failure_reason"] is None
    assert len(body["attempts"]) == 1
    attempt = body["attempts"][0]
    assert attempt["number"] == 1
    assert attempt["outcome"] == "success"
    assert attempt["status_code"] == 200
    assert attempt["reason"] is None


def test_get_failed_shows_reason_and_attempts(client, repo, registry, sender):
    """FakeSender([503]) → failed/receiver_error, три попытки, без тела ответа."""
    from notify.domain.dispatcher import Dispatcher
    from notify.worker import Worker

    sender._outcomes = (503,)
    created = post_notification(client).json()
    Worker(repo, Dispatcher(registry), poll_interval=0.01).run_once()

    body = client.get(f"/notifications/{created['id']}").json()
    assert body["status"] == "failed"
    assert body["failure_reason"] == "receiver_error"
    assert len(body["attempts"]) == 3
    for attempt in body["attempts"]:
        assert attempt["outcome"] == "failure"
        assert attempt["status_code"] == 503
        assert attempt["reason"] == "receiver_error"


def test_list_filters_by_status_and_returns_total(client):
    for _ in range(2):
        post_notification(client, key=f"k-{uuid.uuid4()}")
    body = client.get("/notifications").json()
    assert body["total"] == 2
    assert len(body["items"]) == 2

    filtered = client.get("/notifications", params={"status": "accepted"}).json()
    assert filtered["total"] == 2
    assert all(item["status"] == "accepted" for item in filtered["items"])

    empty = client.get("/notifications", params={"status": "delivered"}).json()
    assert empty["total"] == 0
    assert empty["items"] == []


def test_list_default_limit_is_50_and_newest_first(client):
    for index in range(55):
        post_notification(client, key=f"k-{index}")
    body = client.get("/notifications").json()
    assert body["total"] == 55
    assert len(body["items"]) == 50
    created = [item["created_at"] for item in body["items"]]
    assert created == sorted(created, reverse=True)


def test_cancel_accepted_returns_200_and_channel_is_not_called(client, sender):
    from notify.domain.dispatcher import Dispatcher
    from notify.worker import Worker

    created = post_notification(client).json()
    response = client.post(f"/notifications/{created['id']}/cancel")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert sender.calls == []


def test_channels_lists_registered_channels(client):
    response = client.get("/channels")
    assert response.status_code == 200
    channels = {item["name"]: item for item in response.json()["channels"]}
    assert set(channels) == {"log", "webhook"}
    for item in channels.values():
        assert isinstance(item["recipient_format"], str) and item["recipient_format"]
        assert item["max_message_length"] == 4096


def test_health_ok_and_unavailable(client, repo, monkeypatch):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok"}}

    monkeypatch.setattr(repo, "ping", lambda: False)
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "checks": {"database": "down"}}