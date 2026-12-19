"""SQL-реализация порта `NotificationRepository` (SQLAlchemy, синхронная). ADR-0004.

Устройство:

- один метод — одна транзакция (`with engine.begin() as conn:`), сессию наружу не отдаём;
- запросы — параметризованный `text()`: один и тот же SQL работает на SQLite и PostgreSQL;
- `cancel`, `claim`, `finish` — «прочитать, применить команду `Notification`, записать условно»:
  правила переходов остаются в ядре, а `UPDATE ... WHERE id = ? AND status = <прочитанный>`
  с проверкой `rowcount` делает переход атомарным (проигравший гонку получает отказ);
- схему создают только миграции (`migrations/`), код приложения таблиц не создаёт;
- время хранится в UTC; на SQLite это ISO-8601 строка фиксированной ширины (порядок строк
  совпадает с порядком времени), на PostgreSQL драйвер вернёт `datetime`.
"""

# Нужен из-за метода `list`: он затеняет встроенный `list` внутри класса (как в порте).
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from notify.domain.channel import Attempt
from notify.domain.errors import IdempotencyKeyConflict, InvalidTransition, NotificationNotFound
from notify.domain.failure import FailureReason
from notify.domain.notification import Notification, NotificationStatus
from notify.domain.repository import CreateResult

_S = NotificationStatus

_COLUMNS = (
    "id, channel, recipient, message, status, failure_reason, failure_detail, "
    "created_at, updated_at, request_correlation_id"
)

_INSERT_NOTIFICATION = text(
    "INSERT INTO notifications (id, channel, recipient, message, status, failure_reason, "
    "failure_detail, idempotency_key, request_hash, created_at, updated_at, "
    "request_correlation_id) "
    "VALUES (:id, :channel, :recipient, :message, :status, :failure_reason, "
    ":failure_detail, :idempotency_key, :request_hash, :created_at, :updated_at, "
    ":request_correlation_id)"
)

_INSERT_ATTEMPT = text(
    "INSERT INTO delivery_attempts (notification_id, number, started_at, duration_ms, ok, "
    "status_code, reason) "
    "VALUES (:notification_id, :number, :started_at, :duration_ms, :ok, :status_code, :reason)"
)

_COMPARE_AND_SET = text(
    "UPDATE notifications SET status = :status, failure_reason = :failure_reason, "
    "failure_detail = :failure_detail, updated_at = :updated_at "
    "WHERE id = :id AND status = :expected"
)


def create_sqlite_engine(url: str) -> Engine:
    """Движок для SQLite с настройками из ADR-0004, п. 6.

    Соединения доступны из любых потоков (воркер и эндпоинты), внешние ключи включены,
    при занятой БД ждём до 5 с вместо немедленного `database is locked`, журнал — WAL.
    """
    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    return engine


def _iso(value: datetime) -> str:
    """UTC, всегда с микросекундами: строки одной ширины сортируются как время."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _to_notification(row: Mapping[str, Any]) -> Notification:
    """Восстановление записи полным конструктором: проверки состояния не обходятся."""
    reason = row["failure_reason"]
    return Notification(
        id=row["id"],
        channel=row["channel"],
        recipient=row["recipient"],
        message=row["message"],
        status=_S(row["status"]),
        failure_reason=FailureReason(reason) if reason else None,
        failure_detail=row["failure_detail"],
        created_at=_utc(row["created_at"]),
        updated_at=_utc(row["updated_at"]),
        request_correlation_id=row["request_correlation_id"],
    )


def _load(conn: Connection, notification_id: str) -> Notification | None:
    row = (
        conn.execute(
            text(f"SELECT {_COLUMNS} FROM notifications WHERE id = :id"), {"id": notification_id}
        )
        .mappings()
        .first()
    )
    return None if row is None else _to_notification(row)


def _compare_and_set(conn: Connection, notification: Notification, expected: _S) -> bool:
    """Записывает уже применённый командой итог, только если в БД всё ещё `expected`."""
    reason = notification.failure_reason
    result = conn.execute(
        _COMPARE_AND_SET,
        {
            "id": notification.id,
            "expected": expected.value,
            "status": notification.status.value,
            "failure_reason": reason.value if reason else None,
            "failure_detail": notification.failure_detail,
            "updated_at": _iso(notification.updated_at),
        },
    )
    return result.rowcount == 1


class SqlNotificationRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create(
        self, notification: Notification, idempotency_key: str, request_hash: str
    ) -> CreateResult:
        if notification.status is not _S.ACCEPTED:
            raise ValueError("only an accepted notification can be created")
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    _INSERT_NOTIFICATION,
                    {
                        "id": notification.id,
                        "channel": notification.channel,
                        "recipient": notification.recipient,
                        "message": notification.message,
                        "status": notification.status.value,
                        "failure_reason": None,
                        "failure_detail": None,
                        "idempotency_key": idempotency_key,
                        "request_hash": request_hash,
                        "created_at": _iso(notification.created_at),
                        "updated_at": _iso(notification.updated_at),
                        "request_correlation_id": notification.request_correlation_id,
                    },
                )
            return CreateResult(notification, created=True)
        except IntegrityError as error:
            violation = error

        # Нарушение уникальности: транзакция уже откачена, читаем в новой (ADR-0002, п. 5).
        with self._engine.begin() as conn:
            row = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS}, request_hash FROM notifications "
                        "WHERE idempotency_key = :key"
                    ),
                    {"key": idempotency_key},
                )
                .mappings()
                .first()
            )
        if row is None:
            raise violation  # нарушен не ключ (например, повтор `id`): это не идемпотентный повтор
        if row["request_hash"] != request_hash:
            raise IdempotencyKeyConflict()
        return CreateResult(_to_notification(row), created=False)

    def get(self, notification_id: str) -> Notification | None:
        with self._engine.begin() as conn:
            return _load(conn, notification_id)

    def attempts(self, notification_id: str) -> tuple[Attempt, ...]:
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT started_at, duration_ms, ok, status_code, reason "
                        "FROM delivery_attempts WHERE notification_id = :id ORDER BY number"
                    ),
                    {"id": notification_id},
                )
                .mappings()
                .all()
            )
        return tuple(
            Attempt(
                started_at=_utc(row["started_at"]),
                duration_ms=row["duration_ms"],
                ok=bool(row["ok"]),
                status_code=row["status_code"],
                reason=FailureReason(row["reason"]) if row["reason"] else None,
            )
            for row in rows
        )

    def list(
        self, status: NotificationStatus | None, limit: int, offset: int
    ) -> tuple[list[Notification], int]:
        where = "WHERE status = :status" if status is not None else ""
        filter_params: dict[str, Any] = {} if status is None else {"status": status.value}
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM notifications {where} "
                        "ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset"
                    ),
                    {**filter_params, "limit": limit, "offset": offset},
                )
                .mappings()
                .all()
            )
            total = conn.execute(
                text(f"SELECT COUNT(*) FROM notifications {where}"), filter_params
            ).scalar_one()
        return [_to_notification(row) for row in rows], int(total)

    def cancel(self, notification_id: str) -> Notification:
        with self._engine.begin() as conn:
            notification = _load(conn, notification_id)
            if notification is None:
                raise NotificationNotFound(notification_id)
            expected = notification.status
            notification.cancel()  # недопустимый переход: InvalidTransition из ядра, запись цела
            if _compare_and_set(conn, notification, expected):
                return notification

        # Между чтением и записью состояние изменилось (воркер захватил уведомление): перечитать.
        with self._engine.begin() as conn:
            current = _load(conn, notification_id)
        if current is None:
            raise NotificationNotFound(notification_id)
        current.check_transition(_S.CANCELLED)  # из текущего состояния отмены нет
        raise InvalidTransition(current.status.value, _S.CANCELLED.value, notification_id)

    def list_accepted(self, limit: int) -> list[Notification]:
        with self._engine.begin() as conn:
            rows = (
                conn.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM notifications WHERE status = :status "
                        "ORDER BY created_at ASC, id ASC LIMIT :limit"
                    ),
                    {"status": _S.ACCEPTED.value, "limit": limit},
                )
                .mappings()
                .all()
            )
        return [_to_notification(row) for row in rows]

    def claim(self, notification_id: str) -> Notification | None:
        with self._engine.begin() as conn:
            notification = _load(conn, notification_id)
            if notification is None or not notification.can_move_to(_S.SENDING):
                return None
            expected = notification.status
            notification.start()
            if _compare_and_set(conn, notification, expected):
                return notification
        return None  # другой воркер или отмена успели раньше

    def finish(self, notification: Notification, attempts: tuple[Attempt, ...]) -> bool:
        if notification.status not in (_S.DELIVERED, _S.FAILED):
            raise ValueError("finish expects a notification in delivered or failed state")
        if notification.status is _S.DELIVERED and not (attempts and attempts[-1].ok):
            raise ValueError("a delivered notification needs a successful last attempt")
        with self._engine.begin() as conn:
            if not _compare_and_set(conn, notification, _S.SENDING):
                return False  # уже не `sending` (например, interrupted): ничего не записано
            if attempts:
                conn.execute(
                    _INSERT_ATTEMPT,
                    [
                        {
                            "notification_id": notification.id,
                            "number": number,
                            "started_at": _iso(attempt.started_at),
                            "duration_ms": attempt.duration_ms,
                            "ok": attempt.ok,
                            "status_code": attempt.status_code,
                            "reason": attempt.reason.value if attempt.reason else None,
                        }
                        for number, attempt in enumerate(attempts, start=1)
                    ],
                )
        return True

    def ping(self) -> bool:
        try:
            with self._engine.begin() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return False
        return True
