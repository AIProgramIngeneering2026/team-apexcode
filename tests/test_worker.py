"""Воркер: путь `list_accepted → claim → Dispatcher → finish` (ADR-0001).

Репозиторий — SQL на файле во `tmp_path`, канал — `FakeChannel` из tests/domain/fakes.py,
проход без фоновых потоков — `Worker.run_once()`.
"""

import logging
import threading
import time
from datetime import timedelta

from notify.domain.dispatcher import Dispatcher
from notify.domain.failure import FailureReason as R
from notify.domain.notification import NotificationStatus as S
from notify.worker import LOOP_THREAD_NAME, Worker
from tests.domain.fakes import FakeChannel, FakeRegistry, failed_result, ok_result
from tests.storage.helpers import NOW, make_sql_repo, new_notification, to_state


def make_worker(repo, *channels: FakeChannel, **kwargs) -> Worker:
    kwargs.setdefault("concurrency", 2)
    return Worker(repo, Dispatcher(FakeRegistry(*channels)), **kwargs)


def accepted(repo, channel: str = "fake", key: str = "key-1", created_at=None) -> str:
    notification = new_notification(channel=channel, created_at=created_at)
    return to_state(repo, "accepted", key=key, notification=notification)


class Delegating:
    """Обёртка над репозиторием: всё делегирует, нужные методы подменяются в подклассах."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)


def loop_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == LOOP_THREAD_NAME and t.is_alive()]


def test_run_once_delivers_accepted_and_saves_attempts(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake", result=ok_result())
    notification_id = accepted(repo)

    assert make_worker(repo, channel).run_once() == 1

    got = repo.get(notification_id)
    assert (got.status, got.failure_reason) == (S.DELIVERED, None)
    assert repo.attempts(notification_id) == ok_result().attempts
    assert len(channel.calls) == 1
    recipient, message, ctx = channel.calls[0]
    assert (recipient, message) == ("ops-team", "hello")
    assert ctx.notification_id == notification_id and ctx.correlation_id


def test_run_once_failure_result_becomes_failed_with_reason_and_attempts(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    result = failed_result(R.RECEIVER_ERROR, 503, "gave up")
    notification_id = accepted(repo)

    make_worker(repo, FakeChannel(name="fake", result=result)).run_once()

    got = repo.get(notification_id)
    assert (got.status, got.failure_reason, got.failure_detail) == (
        S.FAILED,
        R.RECEIVER_ERROR,
        "gave up",
    )
    assert repo.attempts(notification_id) == result.attempts


def test_run_once_channel_exception_becomes_internal_error_and_next_is_processed(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    bad_id = accepted(repo, "bad", "key-1", NOW)
    good_id = accepted(repo, "good", "key-2", NOW + timedelta(seconds=1))
    bad = FakeChannel(name="bad", error=RuntimeError("boom"))

    assert make_worker(repo, bad, FakeChannel(name="good")).run_once() == 2

    bad_result = repo.get(bad_id)
    assert (bad_result.status, bad_result.failure_reason) == (S.FAILED, R.INTERNAL_ERROR)
    assert repo.get(good_id).status is S.DELIVERED


def test_run_once_channel_missing_from_registry_fails_with_internal_error(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    notification_id = accepted(repo, "telegram")

    make_worker(repo, FakeChannel(name="other")).run_once()

    got = repo.get(notification_id)
    assert (got.status, got.failure_reason) == (S.FAILED, R.INTERNAL_ERROR)
    assert got.failure_detail == "channel not registered"


def test_run_once_does_not_send_cancelled_notification(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    notification_id = accepted(repo)
    repo.cancel(notification_id)

    assert make_worker(repo, channel).run_once() == 0

    assert channel.calls == []
    assert repo.get(notification_id).status is S.CANCELLED


def test_run_once_twice_does_not_send_again(tmp_path):
    """Н48: повторный проход не вызывает канал для уже доставленного."""
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    accepted(repo)
    worker = make_worker(repo, channel)

    assert (worker.run_once(), worker.run_once()) == (1, 0)
    assert len(channel.calls) == 1


def test_run_once_skips_notification_claimed_by_someone_else(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    notification_id = accepted(repo)
    stale_queue = repo.list_accepted(10)
    assert repo.claim(notification_id) is not None  # другой воркер успел раньше

    class StaleQueue(Delegating):
        def list_accepted(self, limit):
            return stale_queue

    assert make_worker(StaleQueue(repo), channel).run_once() == 0
    assert channel.calls == []
    assert repo.get(notification_id).status is S.SENDING


def test_finish_false_is_logged_and_worker_continues(tmp_path, caplog):
    _url, repo = make_sql_repo(tmp_path)
    notification_id = accepted(repo)

    class FinishLost(Delegating):
        def finish(self, notification, attempts):
            return False  # например, восстановление уже перевело уведомление в failed

    with caplog.at_level(logging.WARNING, logger="notify.worker"):
        processed = make_worker(FinishLost(repo), FakeChannel(name="fake")).run_once()

    assert processed == 1
    assert any(
        notification_id in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records
    )


def test_repository_error_does_not_stop_worker(tmp_path, caplog):
    _url, repo = make_sql_repo(tmp_path)
    first = accepted(repo, "fake", "key-1", NOW)
    second = accepted(repo, "fake", "key-2", NOW + timedelta(seconds=1))

    class ClaimFails(Delegating):
        def claim(self, notification_id):
            if notification_id == first:
                raise RuntimeError("database is down")
            return self._inner.claim(notification_id)

    with caplog.at_level(logging.ERROR, logger="notify.worker"):
        processed = make_worker(ClaimFails(repo), FakeChannel(name="fake")).run_once()

    assert processed == 1
    assert repo.get(second).status is S.DELIVERED
    assert repo.get(first).status is S.ACCEPTED  # останется в очереди до следующего прохода
    assert any(first in r.getMessage() for r in caplog.records)


def test_queue_read_error_is_logged_and_does_not_raise(tmp_path, caplog):
    _url, repo = make_sql_repo(tmp_path)

    class QueueFails(Delegating):
        def list_accepted(self, limit):
            raise RuntimeError("database is down")

    with caplog.at_level(logging.ERROR, logger="notify.worker"):
        assert make_worker(QueueFails(repo)).run_once() == 0
    assert caplog.records


def test_in_flight_limit_is_respected(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    for index in range(5):
        accepted(repo, key=f"key-{index}", created_at=NOW + timedelta(seconds=index))
    worker = make_worker(repo, FakeChannel(name="fake"), concurrency=2)

    assert worker.run_once() == 2  # за один проход не больше `concurrency`
    assert worker.run_once() == 2
    assert worker.run_once() == 1


def test_start_picks_up_new_notification_and_stop_ends_the_loop(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    worker = make_worker(repo, channel, poll_interval=0.01)

    worker.start()
    worker.start()  # повторный запуск не создаёт второй цикл
    try:
        assert len(loop_threads()) == 1
        notification_id = accepted(repo)  # создано уже после старта
        deadline = time.monotonic() + 5
        while repo.get(notification_id).status is not S.DELIVERED and time.monotonic() < deadline:
            time.sleep(0.02)
        assert repo.get(notification_id).status is S.DELIVERED
    finally:
        worker.stop()

    assert loop_threads() == []
    assert len(channel.calls) == 1
