"""Совет агента и решение оператора: модели и порты (ADR-0008, docs/tool-contract.md).

Агент (`Advisor`) только предлагает следующий шаг по завершённому уведомлению. Предложение
хранится отдельно от уведомления и не меняет его состояние, причину и попытки. Решение
оператора (принять или отклонить, с комментарием) хранится отдельно от ответа агента.
Ядро не знает ни БД, ни конкретного агента: хранилище и агент внедряются снаружи.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

from notify.domain.errors import FieldError

__all__ = [
    "ALLOWED_ACTIONS_BY_STATUS",
    "MAX_COMMENT_LENGTH",
    "MAX_EVIDENCE_ITEMS",
    "MAX_REASON_LENGTH",
    "AdviceAction",
    "AdviceDecision",
    "AdviceProposal",
    "AdviceRepository",
    "AdviceStatus",
    "AdviceView",
    "Advisor",
    "CreateAdviceResult",
    "DecideResult",
    "DecisionValue",
    "Evidence",
    "FieldError",
]

MAX_REASON_LENGTH = 500
MAX_COMMENT_LENGTH = 1000
MAX_EVIDENCE_ITEMS = 10


class AdviceAction(StrEnum):
    """Закрытый перечень рекомендаций агента."""

    CHECK_DELIVERY = "check_delivery"  # сверить доставку у получателя
    FIX_RECIPIENT = "fix_recipient"  # проверить и исправить адрес получателя
    RETRY_WITH_NEW_KEY = "retry_with_new_key"  # создать новое уведомление с новым ключом
    CONTACT_RECEIVER_OWNER = "contact_receiver_owner"  # связаться с владельцем получателя
    ESCALATE_INTERNAL = "escalate_internal"  # передать разработчикам Notify
    NO_ACTION = "no_action"  # действий не требуется


# Допустимые рекомендации по статусу анализируемого уведомления.
ALLOWED_ACTIONS_BY_STATUS: dict[str, frozenset[AdviceAction]] = {
    "delivered": frozenset({AdviceAction.NO_ACTION}),
    "failed": frozenset(AdviceAction),
}


class DecisionValue(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class AdviceStatus(StrEnum):
    """Статус предложения вычисляется из наличия решения и не хранится."""

    PENDING_DECISION = "pending_decision"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


@dataclass(frozen=True)
class Evidence:
    """Факт из переданного агенту контекста: путь поля и его значение."""

    field: str
    value: Any


@dataclass(frozen=True)
class AdviceProposal:
    id: str
    notification_id: str
    action: AdviceAction
    reason: str
    evidence: tuple[Evidence, ...]
    confidence: float
    created_at: datetime
    request_correlation_id: str | None = None

    @classmethod
    def create(
        cls,
        notification_id: str,
        action: AdviceAction,
        reason: str,
        evidence: tuple[Evidence, ...],
        confidence: float,
        request_correlation_id: str | None = None,
        created_at: datetime | None = None,
    ) -> AdviceProposal:
        return cls(
            id=str(uuid4()),
            notification_id=notification_id,
            action=action,
            reason=reason,
            evidence=evidence,
            confidence=confidence,
            created_at=created_at or datetime.now(UTC),
            request_correlation_id=request_correlation_id,
        )


@dataclass(frozen=True)
class AdviceDecision:
    decision: DecisionValue
    comment: str
    decided_at: datetime
    correlation_id: str | None = None


@dataclass(frozen=True)
class AdviceView:
    """Предложение вместе с решением оператора (если оно уже принято)."""

    proposal: AdviceProposal
    decision: AdviceDecision | None = None

    @property
    def status(self) -> AdviceStatus:
        if self.decision is None:
            return AdviceStatus.PENDING_DECISION
        return AdviceStatus(self.decision.decision.value)


@dataclass(frozen=True)
class CreateAdviceResult:
    view: AdviceView
    created: bool  # True → API отвечает 201; False → уже было → 200


@dataclass(frozen=True)
class DecideResult:
    view: AdviceView
    created: bool  # True → решение записано сейчас (201); False → повтор того же (200)


@runtime_checkable
class Advisor(Protocol):
    """Tool анализа: получает разрешённый контекст, возвращает совет в виде словаря.

    Агент не пишет в хранилище, не вызывает каналы и не меняет уведомление. Любой его
    ответ проверяется кодом (`validate_advice`) до сохранения. Исключение `AdvisorTimeout`
    агент может бросить сам; прочие исключения сервис превращает в `AdvisorUnavailable`.
    """

    name: str

    def advise(self, context: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class AdviceRepository(Protocol):
    """Порт хранилища предложений и решений (ADR-0008).

    Как и `NotificationRepository`: один метод — одна транзакция, без предварительного
    `SELECT` перед записью; победитель гонки определяется ограничением уникальности в БД.
    """

    def create(self, proposal: AdviceProposal) -> CreateAdviceResult:
        """Один `INSERT`. На уведомление не больше одного предложения: если оно уже есть,
        возвращается существующее с `created=False`."""

    def get(self, advice_id: str) -> AdviceView | None:
        """`None`, если такого `advice_id` нет (в том числе неверного формата)."""

    def get_by_notification(self, notification_id: str) -> AdviceView | None:
        """Предложение по уведомлению или `None`."""

    def decide(
        self,
        advice_id: str,
        decision: DecisionValue,
        comment: str,
        decided_at: datetime,
        correlation_id: str | None,
    ) -> DecideResult:
        """Один `INSERT` решения; первое сохранённое решение окончательно.

        Нет предложения → `AdviceNotFound`. Решение уже есть: тот же выбор и комментарий →
        `DecideResult(существующее, created=False)`, иначе `DecisionConflict`.
        """
