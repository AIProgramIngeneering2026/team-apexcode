"""Общие помощники тестов хранилища."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from uuid import uuid4

from notify.domain.channel import Attempt
from notify.domain.failure import FailureReason
from notify.domain.notification import Notification
from notify.domain.repository import NotificationRepository
from notify.storage.migrate import upgrade
from notify.storage.sql import SqlNotificationRepository, create_sqlite_engine

NOW = datetime(2026, 11, 24, tzinfo=UTC)
STATES = ("accepted", "sending", "delivered", "failed", "cancelled")


def new_notification(
    channel: str = "log",
    recipient: str = "ops-team",
    message: str = "hello",
    created_at: datetime | None = None,
) -> Notification:
    """Новое уведомление; `created_at` задаётся явно, когда важен порядок в списках."""
    if created_at is None:
        return Notification.create(channel, recipient, message)
    return Notification(
        id=str(uuid4()),
        channel=channel,
        recipient=recipient,
        message=message,
        created_at=created_at,
    )


def ok_attempt(code: int | None = 200) -> Attempt:
    return Attempt(NOW, 5, True, code, None)


def failed_attempt(
    reason: FailureReason = FailureReason.RECEIVER_ERROR, code: int | None = 503
) -> Attempt:
    return Attempt(NOW, 5, False, code, reason)


def to_state(
    repo: NotificationRepository,
    state: str,
    key: str = "key-1",
    request_hash: str = "hash-1",
    notification: Notification | None = None,
) -> str:
    """Создаёт уведомление и законными операциями репозитория приводит его в `state`.

    Возвращает id.
    """
    created = repo.create(notification or new_notification(), key, request_hash).notification
    if state == "accepted":
        return created.id
    if state == "cancelled":
        repo.cancel(created.id)
        return created.id
    claimed = repo.claim(created.id)
    assert claimed is not None
    if state == "delivered":
        claimed.deliver()
        assert repo.finish(claimed, (ok_attempt(),))
    elif state == "failed":
        claimed.fail(FailureReason.RECEIVER_ERROR, "503 on 3 attempts")
        assert repo.finish(claimed, (failed_attempt(),) * 3)
    else:
        assert state == "sending"
    return created.id


def db_url(tmp_path) -> str:
    return f"sqlite:///{(tmp_path / 'notify.db').as_posix()}"


def make_sql_repo(tmp_path) -> tuple[str, SqlNotificationRepository]:
    """Новая БД в файле: схема создаётся миграциями. Возвращает URL и репозиторий."""
    url = db_url(tmp_path)
    upgrade(url)
    return url, SqlNotificationRepository(create_sqlite_engine(url))


def run_together(count: int, operation):
    """Запускает `operation(index)` в `count` потоках одновременно, возвращает результаты."""
    barrier = Barrier(count)

    def task(index: int):
        barrier.wait()
        return operation(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(task, index) for index in range(count)]
        return [future.result() for future in futures]
