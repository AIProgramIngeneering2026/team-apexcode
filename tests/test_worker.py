"""Воркер: путь `list_accepted → claim → Dispatcher → finish` (ADR-0001).

Репозиторий — SQL на файле во `tmp_path`, канал — `FakeChannel` из tests/domain/fakes.py,
проход без фоновых потоков — `Worker.run_once()`. Фоновый цикл проверяют только тесты
`start`/`stop`; потоки в них синхронизируются событиями, а не паузами.
"""

import logging
import threading
import time
from datetime import timedelta

import pytest

from notify.domain.dispatcher import Dispatcher
from notify.domain.failure import FailureReason as R
from notify.domain.notification import NotificationStatus as S
from notify.worker import LOOP_THREAD_NAME, Worker
from tests.domain.fakes import FakeChannel, FakeRegistry, failed_result, ok_result
from tests.storage.helpers import NOW, make_sql_repo, new_notification, to_state

WAIT_SECONDS = 5.0


def make_worker(repo, *channels: FakeChannel, **kwargs) -> Worker:
    kwargs.setdefault("concurrency", 2)
    return Worker(repo, Dispatcher(FakeRegistry(*channels)), **kwargs)


def accepted(repo, channel: str = "fake", key: str = "key-1", created_at=None) -> str:
    notification = new_notification(channel=channel, created_at=created_at)
    return to_state(repo, "accepted", key=key, notification=notification)


def wait_until(predicate, timeout: float = WAIT_SECONDS, interval: float = 0.02) -> bool:
    """Ждёт, пока `predicate()` станет истинным; единственное место с опросом по времени."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def loop_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == LOOP_THREAD_NAME and t.is_alive()]


class Delegating:
    """Обёртка над репозиторием: всё делегирует, нужные методы подменяются в подклассах."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)


class BlockingChannel(FakeChannel):
    """Канал, который держит отправку, пока тест не разрешит (`release`)."""

    def __init__(self, name: str = "fake") -> None:
        super().__init__(name=name)
        self.started = threading.Event()
        self.release = threading.Event()

    def send(self, recipient, message, ctx):
        self.started.set()
        if not self.release.wait(timeout=WAIT_SECONDS):
            raise TimeoutError("the test did not release the channel")
        return super().send(recipient, message, ctx)


class CrashingDispatcher:
    def process(self, notification, ctx):
        raise RuntimeError("dispatcher bug")


# --- один проход: обычный путь и отказы ---


def test_run_once_with_accepted_notification_delivers_it_and_saves_attempts(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake", result=ok_result())
    notification_id = accepted(repo)

    # Act
    processed = make_worker(repo, channel).run_once()

    # Assert
    got = repo.get(notification_id)
    assert processed == 1
    assert (got.status, got.failure_reason) == (S.DELIVERED, None)
    assert repo.attempts(notification_id) == ok_result().attempts
    assert len(channel.calls) == 1
    recipient, message, ctx = channel.calls[0]
    assert (recipient, message) == ("ops-team", "hello")
    assert ctx.notification_id == notification_id and ctx.correlation_id


def test_run_once_when_channel_fails_saves_failed_with_reason_and_attempts(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    result = failed_result(R.RECEIVER_ERROR, 503, "gave up")
    notification_id = accepted(repo)

    # Act
    make_worker(repo, FakeChannel(name="fake", result=result)).run_once()

    # Assert
    got = repo.get(notification_id)
    assert (got.status, got.failure_reason, got.failure_detail) == (
        S.FAILED,
        R.RECEIVER_ERROR,
        "gave up",
    )
    assert repo.attempts(notification_id) == result.attempts


def test_run_once_when_channel_raises_fails_with_internal_error_and_processes_next(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    bad_id = accepted(repo, "bad", "key-1", NOW)
    good_id = accepted(repo, "good", "key-2", NOW + timedelta(seconds=1))
    bad = FakeChannel(name="bad", error=RuntimeError("boom"))

    # Act
    processed = make_worker(repo, bad, FakeChannel(name="good")).run_once()

    # Assert
    bad_result = repo.get(bad_id)
    assert processed == 2
    assert (bad_result.status, bad_result.failure_reason) == (S.FAILED, R.INTERNAL_ERROR)
    assert repo.get(good_id).status is S.DELIVERED


def test_run_once_when_channel_not_registered_fails_with_internal_error(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    notification_id = accepted(repo, "telegram")

    # Act
    make_worker(repo, FakeChannel(name="other")).run_once()

    # Assert
    got = repo.get(notification_id)
    assert (got.status, got.failure_reason) == (S.FAILED, R.INTERNAL_ERROR)
    assert got.failure_detail == "channel not registered"


def test_run_once_with_cancelled_notification_does_not_call_channel(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    notification_id = accepted(repo)
    repo.cancel(notification_id)

    # Act
    processed = make_worker(repo, channel).run_once()

    # Assert
    assert processed == 0
    assert channel.calls == []
    assert repo.get(notification_id).status is S.CANCELLED


def test_run_once_called_twice_calls_channel_only_once(tmp_path):
    # Arrange: Н48, повторный проход не вызывает канал для уже доставленного
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    accepted(repo)
    worker = make_worker(repo, channel)

    # Act
    passes = (worker.run_once(), worker.run_once())

    # Assert
    assert passes == (1, 0)
    assert len(channel.calls) == 1


def test_run_once_when_notification_already_claimed_skips_it(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    notification_id = accepted(repo)
    stale_queue = repo.list_accepted(10)
    assert repo.claim(notification_id) is not None  # другой воркер успел раньше

    class StaleQueue(Delegating):
        def list_accepted(self, limit):
            return stale_queue

    # Act
    processed = make_worker(StaleQueue(repo), channel).run_once()

    # Assert
    assert processed == 0
    assert channel.calls == []
    assert repo.get(notification_id).status is S.SENDING


# --- сбои хранилища и диспетчера не останавливают воркер ---


def test_run_once_when_finish_returns_false_logs_warning_and_continues(tmp_path, caplog):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    notification_id = accepted(repo)

    class FinishLost(Delegating):
        def finish(self, notification, attempts):
            return False  # например, восстановление уже перевело уведомление в failed

    # Act
    with caplog.at_level(logging.WARNING, logger="notify.worker"):
        processed = make_worker(FinishLost(repo), FakeChannel(name="fake")).run_once()

    # Assert
    assert processed == 1
    assert any(
        getattr(r, "event", None) == "job.finish_lost"
        and r.fields["job_id"] == notification_id
        and r.levelno == logging.WARNING
        for r in caplog.records
    )


def test_run_once_when_claim_fails_for_one_notification_processes_the_others(tmp_path, caplog):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    first = accepted(repo, "fake", "key-1", NOW)
    second = accepted(repo, "fake", "key-2", NOW + timedelta(seconds=1))

    class ClaimFails(Delegating):
        def claim(self, notification_id):
            if notification_id == first:
                raise RuntimeError("database is down")
            return self._inner.claim(notification_id)

    # Act
    with caplog.at_level(logging.ERROR, logger="notify.worker"):
        processed = make_worker(ClaimFails(repo), FakeChannel(name="fake")).run_once()

    # Assert
    assert processed == 1
    assert repo.get(second).status is S.DELIVERED
    assert repo.get(first).status is S.ACCEPTED  # останется в очереди до следующего прохода
    assert any(
        getattr(r, "event", None) == "worker.job_error" and r.fields["job_id"] == first
        for r in caplog.records
    )


def test_run_once_when_queue_read_fails_logs_error_and_returns_zero(tmp_path, caplog):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)

    class QueueFails(Delegating):
        def list_accepted(self, limit):
            raise RuntimeError("database is down")

    # Act
    with caplog.at_level(logging.ERROR, logger="notify.worker"):
        processed = make_worker(QueueFails(repo)).run_once()

    # Assert
    assert processed == 0
    assert caplog.records


def test_run_once_when_dispatcher_raises_leaves_notification_sending_and_logs_error(
    tmp_path, caplog
):
    # Arrange: сбой в самом Dispatcher (а не в канале) не должен ронять воркер;
    # зависшее `sending` позже переведёт в `interrupted` восстановление (практика 6)
    _url, repo = make_sql_repo(tmp_path)
    notification_id = accepted(repo)
    worker = Worker(repo, CrashingDispatcher(), concurrency=2)

    # Act
    with caplog.at_level(logging.ERROR, logger="notify.worker"):
        processed = worker.run_once()

    # Assert
    assert processed == 0
    assert repo.get(notification_id).status is S.SENDING
    assert any(
        getattr(r, "event", None) == "worker.job_error" and r.fields["job_id"] == notification_id
        for r in caplog.records
    )


# --- лимиты параллельности и размера пачки ---


def test_run_once_processes_at_most_concurrency_notifications_per_pass(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    for index in range(5):
        accepted(repo, key=f"key-{index}", created_at=NOW + timedelta(seconds=index))
    worker = make_worker(repo, FakeChannel(name="fake"), concurrency=2)

    # Act
    passes = [worker.run_once(), worker.run_once(), worker.run_once()]

    # Assert
    assert passes == [2, 2, 1]


def test_run_once_with_batch_size_one_takes_one_notification_per_pass(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    for index in range(3):
        accepted(repo, key=f"key-{index}", created_at=NOW + timedelta(seconds=index))
    worker = make_worker(repo, FakeChannel(name="fake"), concurrency=4, batch_size=1)

    # Act
    passes = [worker.run_once() for _ in range(4)]

    # Assert
    assert passes == [1, 1, 1, 0]


def test_run_once_when_all_slots_are_busy_does_not_start_another_send(tmp_path):
    # Arrange: единственный слот занят зависшей отправкой
    _url, repo = make_sql_repo(tmp_path)
    channel = BlockingChannel()
    first_id = accepted(repo, key="key-1", created_at=NOW)
    second_id = accepted(repo, key="key-2", created_at=NOW + timedelta(seconds=1))
    worker = make_worker(repo, channel, concurrency=1)
    first_pass: list[int] = []
    first = threading.Thread(target=lambda: first_pass.append(worker.run_once()))

    # Act
    first.start()
    try:
        assert channel.started.wait(timeout=WAIT_SECONDS)
        second_pass = worker.run_once()
    finally:
        channel.release.set()
        first.join(timeout=WAIT_SECONDS)

    # Assert
    assert second_pass == 0
    assert first_pass == [1]
    assert len(channel.calls) == 1
    assert repo.get(first_id).status is S.DELIVERED
    assert repo.get(second_id).status is S.ACCEPTED


# --- конструктор ---


@pytest.mark.parametrize(
    "kwargs",
    [{"poll_interval": 0}, {"poll_interval": -1}, {"concurrency": 0}, {"batch_size": 0}],
    ids=["poll-0", "poll-negative", "concurrency-0", "batch-0"],
)
def test_constructor_with_non_positive_setting_raises_value_error(kwargs):
    # Act / Assert
    with pytest.raises(ValueError):
        Worker(object(), Dispatcher(FakeRegistry()), **kwargs)


# --- фоновый цикл: start / stop ---


def test_stop_without_start_does_nothing():
    # Arrange
    worker = Worker(object(), Dispatcher(FakeRegistry()))

    # Act
    worker.stop()

    # Assert
    assert loop_threads() == []


def test_start_picks_up_notification_created_later_and_stop_ends_the_loop(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    worker = make_worker(repo, channel, poll_interval=0.01)

    # Act
    worker.start()
    worker.start()  # повторный запуск не создаёт второй цикл
    try:
        assert len(loop_threads()) == 1
        notification_id = accepted(repo)  # создано уже после старта
        delivered = wait_until(lambda: repo.get(notification_id).status is S.DELIVERED)
    finally:
        worker.stop()

    # Assert
    assert delivered
    assert loop_threads() == []
    assert len(channel.calls) == 1


def test_stop_called_twice_does_not_raise(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    worker = make_worker(repo, FakeChannel(name="fake"), poll_interval=0.01)
    worker.start()

    # Act
    worker.stop()
    worker.stop()

    # Assert
    assert loop_threads() == []


def test_start_after_stop_runs_the_loop_again(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="fake")
    worker = make_worker(repo, channel, poll_interval=0.01)
    worker.start()
    worker.stop()

    # Act
    worker.start()
    try:
        notification_id = accepted(repo)
        delivered = wait_until(lambda: repo.get(notification_id).status is S.DELIVERED)
    finally:
        worker.stop()

    # Assert
    assert delivered
    assert loop_threads() == []


def test_stop_while_send_is_in_progress_waits_for_it_to_finish(tmp_path):
    # Arrange
    _url, repo = make_sql_repo(tmp_path)
    channel = BlockingChannel()
    notification_id = accepted(repo)
    worker = make_worker(repo, channel, poll_interval=0.01)
    stopper = threading.Thread(target=worker.stop)
    worker.start()

    # Act
    try:
        assert channel.started.wait(timeout=WAIT_SECONDS)
        stopper.start()
        stopper.join(timeout=0.2)
        still_waiting = stopper.is_alive()  # stop() не вернулся: отправка ещё идёт
    finally:
        channel.release.set()
        if stopper.ident is not None:
            stopper.join(timeout=WAIT_SECONDS)
        worker.stop()

    # Assert
    assert still_waiting
    assert repo.get(notification_id).status is S.DELIVERED
    assert loop_threads() == []
