"""Сквозной тест: API + SQLite + миграции + воркер + `FakeSender`."""

from fastapi.testclient import TestClient

from notify.api.app import create_app
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.dispatcher import Dispatcher
from notify.storage.migrate import upgrade
from notify.storage.sql import SqlNotificationRepository, create_sqlite_engine
from notify.worker import Worker
from tests.api.helpers import KEY, assert_error, valid_body
from tests.storage.helpers import db_url


def _make_app(url: str):
    repo = SqlNotificationRepository(create_sqlite_engine(url))
    sender = FakeSender([200])
    registry = Registry([LogChannel(), WebhookChannel(sender)])
    app = create_app(repo, registry)
    return app, repo, registry, sender


def test_create_wait_delivered_get_attempts_and_repeat_does_not_resend(tmp_path):
    """upgrade(url) на tmp_path → SqlNotificationRepository → create_app → POST (201) →
    Worker.run_once() → GET: delivered, одна попытка → повтор POST с тем же ключом: 200, тот же id,
    `len(sender.calls) == 1`. Затем новый репозиторий на том же файле («перезапуск»): GET даёт то
    же уведомление, повтор POST с тем же ключом всё ещё 200 (ключ в БД, не в памяти)."""
    url = db_url(tmp_path)
    upgrade(url)

    app, repo, registry, sender = _make_app(url)
    client = TestClient(app)

    created = client.post(
        "/notifications", json=valid_body(), headers={"Idempotency-Key": KEY}
    )
    assert created.status_code == 201, created.text
    notification_id = created.json()["id"]

    Worker(repo, Dispatcher(registry), poll_interval=0.01).run_once()

    detail = client.get(f"/notifications/{notification_id}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["status"] == "delivered"
    assert body["failure_reason"] is None
    assert len(body["attempts"]) == 1
    assert body["attempts"][0]["outcome"] == "success"
    assert body["attempts"][0]["status_code"] == 200
    assert len(sender.calls) == 1

    repeat = client.post(
        "/notifications", json=valid_body(), headers={"Idempotency-Key": KEY}
    )
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["id"] == notification_id
    assert repeat.json()["status"] == "delivered"
    assert len(sender.calls) == 1

    # «Перезапуск»: новый движок и репозиторий на том же файле БД
    app2, repo2, registry2, sender2 = _make_app(url)
    client2 = TestClient(app2)

    persisted = client2.get(f"/notifications/{notification_id}")
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["status"] == "delivered"
    assert persisted.json()["attempts"][0]["outcome"] == "success"

    repeat_after_restart = client2.post(
        "/notifications", json=valid_body(), headers={"Idempotency-Key": KEY}
    )
    assert repeat_after_restart.status_code == 200, repeat_after_restart.text
    assert repeat_after_restart.json()["id"] == notification_id
    assert sender2.calls == []  # ключ из БД, повтор не создал Job и не отправил

    # хранилище переживает «перезапуск»: в БД ровно одно уведомление
    assert repo2.list(None, 10, 0)[1] == 1