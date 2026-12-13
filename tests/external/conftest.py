import pytest
from fastapi.testclient import TestClient

from notify.adapters.ack import check_ack_body
from notify.adapters.httpx_sender import HttpxSender
from notify.api.app import create_app
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.dispatcher import Dispatcher
from notify.worker import Worker
from tests.external.fake_receiver import FakeReceiver
from tests.storage.helpers import make_sql_repo


@pytest.fixture
def receiver():
    item = FakeReceiver().start()
    yield item
    item.stop()


@pytest.fixture
def sender():
    item = HttpxSender(
        attempt_timeout=0.3,
        total_deadline=1.2,
        max_attempts=3,
        retry_pause=0,
        body_check=check_ack_body,
    )
    yield item
    item.close()


@pytest.fixture
def sql_repo(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    yield repo
    repo._engine.dispose()


@pytest.fixture
def registry(sender):
    return Registry([LogChannel(), WebhookChannel(sender)])


@pytest.fixture
def worker(sql_repo, registry):
    return Worker(sql_repo, Dispatcher(registry), poll_interval=0.01)


@pytest.fixture
def client(sql_repo, registry):
    return TestClient(create_app(sql_repo, registry), raise_server_exceptions=False)
