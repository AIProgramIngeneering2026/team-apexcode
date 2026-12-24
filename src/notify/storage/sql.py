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

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from notify.domain.advice import (
    AdviceAction,
    AdviceDecision,
    AdviceProposal,
    AdviceView,
    CreateAdviceResult,
    DecideResult,
    DecisionValue,
    Evidence,
)
from notify.domain.channel import Attempt
from notify.domain.errors import (
    AdviceNotFound,
    DecisionConflict,
    IdempotencyKeyConflict,
    InvalidTransition,
    NotificationNotFound,
)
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


# --- Практика 8: предложения агента и решения оператора (ADR-0008) ---

_INSERT_ADVICE = text(
    "INSERT INTO advice_proposals (id, notification_id, action, reason, evidence, confidence, "
    "created_at, request_correlation_id) "
    "VALUES (:id, :notification_id, :action, :reason, :evidence, :confidence, "
    ":created_at, :request_correlation_id)"
)

_INSERT_DECISION = text(
    "INSERT INTO advice_decisions (advice_id, decision, comment, decided_at, "
    "decision_correlation_id) "
    "VALUES (:advice_id, :decision, :comment, :decided_at, :decision_correlation_id)"
)

_SELECT_ADVICE = (
    "SELECT p.id, p.notification_id, p.action, p.reason, p.evidence, p.confidence, "
    "p.created_at, p.request_correlation_id, d.decision, d.comment, d.decided_at, "
    "d.decision_correlation_id "
    "FROM advice_proposals p LEFT JOIN advice_decisions d ON d.advice_id = p.id "
)


def _to_advice_view(row: Mapping[str, Any]) -> AdviceView:
    proposal = AdviceProposal(
        id=row["id"],
        notification_id=row["notification_id"],
        action=AdviceAction(row["action"]),
        reason=row["reason"],
        evidence=tuple(
            Evidence(item["field"], item["value"]) for item in json.loads(row["evidence"])
        ),
        confidence=float(row["confidence"]),
        created_at=_utc(row["created_at"]),
        request_correlation_id=row["request_correlation_id"],
    )
    decision = None
    if row["decision"] is not None:
        decision = AdviceDecision(
            decision=DecisionValue(row["decision"]),
            comment=row["comment"],
            decided_at=_utc(row["decided_at"]),
            correlation_id=row["decision_correlation_id"],
        )
    return AdviceView(proposal, decision)


class SqlAdviceRepository:
    """SQL-реализация порта `AdviceRepository`: тот же стиль, что у `SqlNotificationRepository`."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _load(self, where: str, params: dict[str, Any]) -> AdviceView | None:
        with self._engine.begin() as conn:
            row = conn.execute(text(_SELECT_ADVICE + where), params).mappings().first()
        return None if row is None else _to_advice_view(row)

    def create(self, proposal: AdviceProposal) -> CreateAdviceResult:
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    _INSERT_ADVICE,
                    {
                        "id": proposal.id,
                        "notification_id": proposal.notification_id,
                        "action": proposal.action.value,
                        "reason": proposal.reason,
                        "evidence": json.dumps(
                            [{"field": e.field, "value": e.value} for e in proposal.evidence],
                            ensure_ascii=False,
                        ),
                        "confidence": proposal.confidence,
                        "created_at": _iso(proposal.created_at),
                        "request_correlation_id": proposal.request_correlation_id,
                    },
                )
            return CreateAdviceResult(AdviceView(proposal), created=True)
        except IntegrityError as error:
            violation = error

        # Нарушена уникальность (предложение на уведомление уже есть): транзакция откачена,
        # читаем победителя в новой (в PostgreSQL иначе нельзя).
        existing = self.get_by_notification(proposal.notification_id)
        if existing is None:
            raise violation  # нарушено другое ограничение (например, нет такого уведомления)
        return CreateAdviceResult(existing, created=False)

    def get(self, advice_id: str) -> AdviceView | None:
        return self._load("WHERE p.id = :id", {"id": advice_id})

    def get_by_notification(self, notification_id: str) -> AdviceView | None:
        return self._load("WHERE p.notification_id = :id", {"id": notification_id})

    def decide(
        self,
        advice_id: str,
        decision: DecisionValue,
        comment: str,
        decided_at: datetime,
        correlation_id: str | None,
    ) -> DecideResult:
        violation: IntegrityError | None = None
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    _INSERT_DECISION,
                    {
                        "advice_id": advice_id,
                        "decision": decision.value,
                        "comment": comment,
                        "decided_at": _iso(decided_at),
                        "decision_correlation_id": correlation_id,
                    },
                )
        except IntegrityError as error:
            violation = error

        view = self.get(advice_id)
        if view is None:
            raise AdviceNotFound(advice_id=advice_id)
        if violation is None:
            return DecideResult(view, created=True)
        current = view.decision
        if current is None:
            raise violation  # нарушено другое ограничение, а не уникальность решения
        if current.decision == decision and current.comment == comment:
            return DecideResult(view, created=False)
        raise DecisionConflict(advice_id, view.proposal.notification_id)
