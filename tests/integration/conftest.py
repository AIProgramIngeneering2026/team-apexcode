"""Общие фикстуры интеграционных тестов: настоящая SQLite и HTTP API."""

import pytest
from fastapi.testclient import TestClient

from notify.api.app import create_app
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.dispatcher import Dispatcher
from notify.worker import Worker
from tests.storage.helpers import make_sql_repo


@pytest.fixture
def sender():
    return FakeSender([200])


@pytest.fixture
def sql_repo(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    yield repo
    repo._engine.dispose()


@pytest.fixture
def registry(sender):
    return Registry([LogChannel(), WebhookChannel(sender)])


@pytest.fixture
def client(sql_repo, registry):
    return TestClient(create_app(sql_repo, registry), raise_server_exceptions=False)


@pytest.fixture
def worker(sql_repo, registry):
    return Worker(sql_repo, Dispatcher(registry), poll_interval=0.01)
