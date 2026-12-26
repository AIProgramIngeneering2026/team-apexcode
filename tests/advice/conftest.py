"""Advice test stacks backed by memory or migrated SQLite."""
from datetime import UTC, datetime, timedelta
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.storage.helpers import make_sql_repo

from notify.adapters.mock_advisor import MockAdvisor
from notify.api.app import create_app
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.advice_service import AdviceService
from notify.domain.dispatcher import Dispatcher
from notify.domain.failure import FailureReason
from notify.storage.memory import InMemoryAdviceRepository, InMemoryNotificationRepository
from notify.storage.sql import SqlAdviceRepository
from notify.worker import Worker


class ManagedClock:
    def __init__(self):
        self.value = datetime(2026, 12, 26, tzinfo=UTC)
        self.lock = Lock()

    def __call__(self):
        with self.lock:
            return self.value

    def advance(self, seconds=1):
        with self.lock:
            self.value += timedelta(seconds=seconds)


@pytest.fixture(params=["memory", "sql"])
def stack(request, tmp_path):
    kind = request.param
    engine = None
    if kind == "memory":
        repo = InMemoryNotificationRepository()
        advice_repo = InMemoryAdviceRepository()
    else:
        _url, repo = make_sql_repo(tmp_path)
        engine = repo._engine
        advice_repo = SqlAdviceRepository(engine)
    sender = FakeSender([200])
    registry = Registry([LogChannel(), WebhookChannel(sender)])
    advisor = MockAdvisor()
    clock = ManagedClock()
    service = AdviceService(repo, advice_repo, advisor, timeout=0.05, clock=clock)
    worker = Worker(repo, Dispatcher(registry), poll_interval=0.01)
    client = TestClient(create_app(repo, registry, advice=service), raise_server_exceptions=False)
    result = SimpleNamespace(kind=kind, repo=repo, advice_repo=advice_repo, sender=sender,
                             registry=registry, advisor=advisor, advice=service,
                             clock=clock, worker=worker, client=client, engine=engine)
    yield result
    service.close()
    if engine is not None:
        engine.dispose()


def finish_job(stack, outcome="delivered", message="test"):
    if outcome == "delivered":
        stack.sender = FakeSender([200])
    elif outcome == "failed":
        stack.sender = FakeSender([503])
    elif outcome == "timeout":
        stack.sender = FakeSender([FailureReason.TIMEOUT])
    stack.registry = Registry([LogChannel(), WebhookChannel(stack.sender)])
    stack.worker = Worker(stack.repo, Dispatcher(stack.registry), poll_interval=0.01)
    response = stack.client.post("/notifications", json={"channel": "webhook",
        "recipient": "https://example.org/hook", "message": message},
        headers={"Idempotency-Key": f"advice-{outcome}-{uuid4()}"})
    assert response.status_code == 201, response.text
    notification_id = response.json()["id"]
    stack.worker.run_once()
    expected = "delivered" if outcome == "delivered" else "failed"
    assert stack.client.get(f"/notifications/{notification_id}").json()["status"] == expected
    return notification_id
