"""Реализация порта `NotificationRepository` в памяти: модульные тесты API и воркера.

Семантика обязана совпадать с SQL-реализацией (ADR-0004): те же исключения, те же условные
переходы, одни и те же контрактные тесты (tests/storage/test_repository_contract.py).
"""

# Нужен из-за метода `list`: он затеняет встроенный `list` внутри класса (как в порте).
from __future__ import annotations

from threading import RLock

from notify.domain.channel import Attempt
from notify.domain.errors import IdempotencyKeyConflict, NotificationNotFound
from notify.domain.notification import Notification, NotificationStatus
from notify.domain.repository import CreateResult


class InMemoryNotificationRepository:
    def __init__(self) -> None:
        self._lock = RLock()
        self._by_id: dict[str, Notification] = {}
        self._by_key: dict[str, tuple[str, str]] = {}
        self._attempts: dict[str, list[Attempt]] = {}

    @staticmethod
    def _copy(n: Notification) -> Notification:
        return Notification(
            id=n.id,
            channel=n.channel,
            recipient=n.recipient,
            message=n.message,
            status=n.status,
            failure_reason=n.failure_reason,
            failure_detail=n.failure_detail,
            created_at=n.created_at,
            updated_at=n.updated_at,
            request_correlation_id=n.request_correlation_id,
        )

    def create(
        self, notification: Notification, idempotency_key: str, request_hash: str
    ) -> CreateResult:
        with self._lock:
            previous = self._by_key.get(idempotency_key)
            if previous:
                if previous[1] != request_hash:
                    raise IdempotencyKeyConflict()
                return CreateResult(self._copy(self._by_id[previous[0]]), False)
            self._by_id[notification.id] = self._copy(notification)
            self._by_key[idempotency_key] = (notification.id, request_hash)
            self._attempts[notification.id] = []
            return CreateResult(self._copy(notification), True)

    def get(self, notification_id: str) -> Notification | None:
        with self._lock:
            n = self._by_id.get(notification_id)
            return self._copy(n) if n else None

    def attempts(self, notification_id: str) -> tuple[Attempt, ...]:
        with self._lock:
            return tuple(self._attempts.get(notification_id, ()))

    def list(
        self, status: NotificationStatus | None, limit: int, offset: int
    ) -> tuple[list[Notification], int]:
        with self._lock:
            values = list(self._by_id.values())
            if status is not None:
                values = [n for n in values if n.status == status]
            values.reverse()
            total = len(values)
            return [self._copy(n) for n in values[offset : offset + limit]], total

    def cancel(self, notification_id: str) -> Notification:
        with self._lock:
            n = self._by_id.get(notification_id)
            if n is None:
                raise NotificationNotFound(notification_id)
            updated = self._copy(n)
            updated.cancel()
            self._by_id[notification_id] = updated
            return self._copy(updated)

    def list_accepted(self, limit: int) -> list[Notification]:
        with self._lock:
            accepted = [
                self._copy(n)
                for n in self._by_id.values()
                if n.status == NotificationStatus.ACCEPTED
            ]
            return accepted[:limit]

    def claim(self, notification_id: str) -> Notification | None:
        with self._lock:
            n = self._by_id.get(notification_id)
            if n is None or n.status != NotificationStatus.ACCEPTED:
                return None
            claimed = self._copy(n)
            claimed.start()
            self._by_id[notification_id] = claimed
            return self._copy(claimed)

    def finish(self, notification: Notification, attempts: tuple[Attempt, ...]) -> bool:
        if notification.status not in (NotificationStatus.DELIVERED, NotificationStatus.FAILED):
            raise ValueError("finish expects a notification in delivered or failed state")
        if notification.status is NotificationStatus.DELIVERED and not (
            attempts and attempts[-1].ok
        ):
            raise ValueError("a delivered notification needs a successful last attempt")
        with self._lock:
            current = self._by_id.get(notification.id)
            if current is None or current.status != NotificationStatus.SENDING:
                return False
            self._by_id[notification.id] = self._copy(notification)
            self._attempts[notification.id] = list(
                self._attempts.get(notification.id, ())
            ) + list(attempts)
            return True

    def ping(self) -> bool:
        return True
