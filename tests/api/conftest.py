"""Фикстуры тестов API: репозиторий в памяти, `FakeSender`, приложение без воркера."""

import pytest
from fastapi.testclient import TestClient

from notify.adapters.mock_advisor import MockAdvisor
from notify.api.app import create_app
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.advice_service import AdviceService
from notify.storage.memory import InMemoryAdviceRepository, InMemoryNotificationRepository


@pytest.fixture
def repo():
    return InMemoryNotificationRepository()


@pytest.fixture
def sender():
    return FakeSender([200])


@pytest.fixture
def registry(sender):
    return Registry([LogChannel(), WebhookChannel(sender)])


@pytest.fixture
def advisor():
    return MockAdvisor()


@pytest.fixture
def advice_repo():
    return InMemoryAdviceRepository()


@pytest.fixture
def advice_service(repo, advice_repo, advisor):
    return AdviceService(repo, advice_repo, advisor, timeout=2.0)


@pytest.fixture
def client(repo, registry, advice_service):
    """`raise_server_exceptions=False`: иначе тест 500 получит исключение вместо ответа."""
    app = create_app(repo, registry, advice=advice_service)
    return TestClient(app, raise_server_exceptions=False)
