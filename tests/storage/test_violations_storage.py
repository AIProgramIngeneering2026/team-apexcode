"""Наш API против нарушений: хранилище (Н46–Н49). Имена тестов идут в отчёт p4.md."""

import sqlite3

import pytest
from sqlalchemy.exc import SQLAlchemyError

from notify.domain.channel import Attempt
from notify.domain.dispatcher import Dispatcher
from notify.domain.errors import IdempotencyKeyConflict
from notify.domain.failure import FailureReason
from notify.domain.notification import NotificationStatus as S
from notify.worker import Worker
from tests.domain.fakes import FakeChannel, FakeRegistry
from tests.storage.helpers import (
    NOW,
    failed_attempt,
    make_sql_repo,
    new_notification,
    ok_attempt,
    run_together,
    to_state,
)


def test_n46_delivered_always_has_successful_attempt(tmp_path):
    """Н46 Оплата без денег: `delivered` без успешной попытки не записывается ни при каких
    сбоях; после падения вставки попыток статус остаётся `sending`."""
    url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.deliver()

    with pytest.raises(ValueError):  # хранилище не принимает «доставлено» без успешной попытки
        repo.finish(claimed, ())
    broken = Attempt(NOW, None, True, 200, None)  # NOT NULL нарушен при вставке
    with pytest.raises(SQLAlchemyError):
        repo.finish(claimed, (broken,))
    assert repo.get(notification_id).status is S.SENDING

    assert repo.finish(claimed, (ok_attempt(),)) is True
    with sqlite3.connect(tmp_path / "notify.db") as conn:
        bad_rows = conn.execute(
            "SELECT COUNT(*) FROM notifications n WHERE n.status = 'delivered' AND NOT EXISTS "
            "(SELECT 1 FROM delivery_attempts a WHERE a.notification_id = n.id AND a.ok = 1)"
        ).fetchone()[0]
    assert bad_rows == 0


def test_n47_parallel_identical_creates_make_one_notification(tmp_path):
    """Н47 Двойной клик: N потоков, один ключ и хэш → одна запись, один `created=True`."""
    _url, repo = make_sql_repo(tmp_path)
    results = run_together(12, lambda _: repo.create(new_notification(), "double-click", "h"))
    assert [result.created for result in results].count(True) == 1
    assert len({result.notification.id for result in results}) == 1
    assert repo.list(None, 50, 0)[1] == 1


def test_n48_double_claim_gives_one_owner(tmp_path):
    """Н48 Двойное списание (1/3): два `claim` одного id → один получает, второй `None`."""
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "accepted")
    results = run_together(2, lambda _: repo.claim(notification_id))
    assert sorted(result is None for result in results) == [False, True]


def test_n48_worker_run_once_twice_calls_channel_once(tmp_path):
    """Н48 (2/3): `Worker.run_once()` дважды подряд → канал вызван один раз."""
    _url, repo = make_sql_repo(tmp_path)
    channel = FakeChannel(name="log")
    worker = Worker(repo, Dispatcher(FakeRegistry(channel)), concurrency=2)
    notification_id = to_state(repo, "accepted")

    assert worker.run_once() == 1
    assert worker.run_once() == 0
    assert len(channel.calls) == 1
    assert repo.get(notification_id).status is S.DELIVERED


def test_n48_second_finish_returns_false_and_keeps_attempts(tmp_path):
    """Н48 (3/3): повторный `finish` → `False`, число попыток не выросло."""
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.fail(FailureReason.RECEIVER_ERROR, "gave up")
    assert repo.finish(claimed, (failed_attempt(),) * 3) is True
    assert repo.finish(claimed, (failed_attempt(),) * 3) is False
    assert len(repo.attempts(notification_id)) == 3


@pytest.mark.parametrize("state", ["accepted", "delivered", "cancelled"])
def test_n49_same_key_other_hash_conflicts_in_any_state(tmp_path, state):
    """Н49 Старый ключ, новое тело: конфликт независимо от состояния, данные не изменены."""
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, state, key="old-key", request_hash="old-hash")
    before = repo.get(notification_id)
    other = new_notification(message="another order")

    with pytest.raises(IdempotencyKeyConflict):
        repo.create(other, "old-key", "new-hash")

    assert repo.get(other.id) is None
    after = repo.get(notification_id)
    assert (after.status, after.message, after.updated_at) == (
        before.status,
        before.message,
        before.updated_at,
    )
    assert repo.list(None, 50, 0)[1] == 1
