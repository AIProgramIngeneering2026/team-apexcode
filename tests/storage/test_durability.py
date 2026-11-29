"""Данные переживают «перезапуск»; запись итога атомарна (нарушение Н46)."""

import sqlite3

import pytest
from sqlalchemy.exc import SQLAlchemyError

from notify.domain.channel import Attempt
from notify.domain.failure import FailureReason
from notify.domain.notification import NotificationStatus as S
from notify.storage.sql import SqlNotificationRepository, create_sqlite_engine
from tests.storage.helpers import (
    NOW,
    failed_attempt,
    make_sql_repo,
    new_notification,
    ok_attempt,
    to_state,
)


def reopen(url: str) -> SqlNotificationRepository:
    """«Перезапуск»: новый движок и новые соединения на том же файле."""
    return SqlNotificationRepository(create_sqlite_engine(url))


def test_notification_and_attempts_survive_restart(tmp_path):
    url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.fail(FailureReason.RECEIVER_ERROR, "503 on 3 attempts")
    attempts = (failed_attempt(),) * 3
    assert repo.finish(claimed, attempts)
    before = repo.get(notification_id)
    repo._engine.dispose()

    restarted = reopen(url)
    after = restarted.get(notification_id)
    assert after is not None
    assert (after.status, after.failure_reason, after.failure_detail) == (
        S.FAILED,
        FailureReason.RECEIVER_ERROR,
        "503 on 3 attempts",
    )
    assert (after.created_at, after.updated_at) == (before.created_at, before.updated_at)
    assert restarted.attempts(notification_id) == attempts


def test_idempotency_key_survives_restart(tmp_path):
    url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "accepted", key="key-1", request_hash="hash-1")
    repo._engine.dispose()

    again = reopen(url).create(new_notification(), "key-1", "hash-1")
    assert again.created is False
    assert again.notification.id == notification_id


def test_accepted_notification_is_picked_up_after_restart(tmp_path):
    url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "accepted")
    repo._engine.dispose()
    assert [n.id for n in reopen(url).list_accepted(10)] == [notification_id]


def test_finish_rolls_back_status_when_attempt_insert_fails(tmp_path):
    url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.fail(FailureReason.RECEIVER_ERROR, "gave up")
    broken = Attempt(NOW, None, False, 503, FailureReason.RECEIVER_ERROR)  # NOT NULL нарушен
    with pytest.raises(SQLAlchemyError):
        repo.finish(claimed, (failed_attempt(), broken))

    # Ни статус, ни причина, ни уже вставленная первая попытка не сохранились.
    got = reopen(url).get(notification_id)
    assert (got.status, got.failure_reason, got.failure_detail) == (S.SENDING, None, None)
    assert reopen(url).attempts(notification_id) == ()


def test_finish_writes_status_and_attempts_together(tmp_path):
    url, repo = make_sql_repo(tmp_path)
    for index in range(3):
        notification_id = to_state(repo, "sending", key=f"key-{index}")
        claimed = repo.get(notification_id)
        claimed.deliver()
        assert repo.finish(claimed, (failed_attempt(), ok_attempt()))

    with sqlite3.connect(tmp_path / "notify.db") as conn:
        delivered_without_success = conn.execute(
            "SELECT COUNT(*) FROM notifications n WHERE n.status = 'delivered' AND NOT EXISTS "
            "(SELECT 1 FROM delivery_attempts a WHERE a.notification_id = n.id AND a.ok = 1)"
        ).fetchone()[0]
        delivered = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE status = 'delivered'"
        ).fetchone()[0]
    assert (delivered, delivered_without_success) == (3, 0)
