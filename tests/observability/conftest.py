"""Сборка приложения для тестов журнала: репозиторий, воркер и `FakeSender` в одном месте."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from notify.api.app import create_app
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.dispatcher import Dispatcher
from notify.storage.memory import InMemoryNotificationRepository
from notify.worker import Worker


def build_stack(outcomes=(200,), repo=None, extra_channels=()):
    repo = repo or InMemoryNotificationRepository()
    sender = FakeSender(list(outcomes))
    registry = Registry([LogChannel(), WebhookChannel(sender), *extra_channels])
    client = TestClient(create_app(repo, registry), raise_server_exceptions=False)
    worker = Worker(repo, Dispatcher(registry), poll_interval=0.01)
    return SimpleNamespace(
        repo=repo, sender=sender, registry=registry, client=client, worker=worker
    )


@pytest.fixture
def stack():
    return build_stack()
