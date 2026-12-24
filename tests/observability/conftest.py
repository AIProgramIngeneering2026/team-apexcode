"""Сборка приложения для тестов журнала: репозиторий, воркер и `FakeSender` в одном месте."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from notify.adapters.mock_advisor import MockAdvisor
from notify.api.app import create_app
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.advice_service import AdviceService
from notify.domain.dispatcher import Dispatcher
from notify.storage.memory import InMemoryAdviceRepository, InMemoryNotificationRepository
from notify.worker import Worker


def build_stack(outcomes=(200,), repo=None, extra_channels=()):
    repo = repo or InMemoryNotificationRepository()
    sender = FakeSender(list(outcomes))
    registry = Registry([LogChannel(), WebhookChannel(sender), *extra_channels])
    advisor = MockAdvisor()
    advice = AdviceService(repo, InMemoryAdviceRepository(), advisor, timeout=2.0)
    client = TestClient(create_app(repo, registry, advice=advice), raise_server_exceptions=False)
    worker = Worker(repo, Dispatcher(registry), poll_interval=0.01)
    return SimpleNamespace(
        repo=repo,
        sender=sender,
        registry=registry,
        client=client,
        worker=worker,
        advisor=advisor,
        advice=advice,
    )


@pytest.fixture
def stack():
    return build_stack()
