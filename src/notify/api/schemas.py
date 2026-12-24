"""Тело запроса и сериализация ответов по docs/api/openapi.yaml (схемы Notification, Attempt)."""

from typing import Any

from pydantic import BaseModel, ConfigDict

from notify.domain.advice import AdviceView
from notify.domain.channel import Attempt
from notify.domain.notification import Notification


class NotificationCreate(BaseModel):
    """Лишние поля запрещены (Н41: `status`, `id` в теле → 422), значения только строки.

    Длину и формат `recipient`/`message` проверяет `Channel.validate`, не эта модель.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    channel: str
    recipient: str
    message: str


def notification_to_dict(n: Notification) -> dict[str, Any]:
    return {
        "id": n.id,
        "channel": n.channel,
        "recipient": n.recipient,
        "message": n.message,
        "status": n.status.value,
        "failure_reason": n.failure_reason.value if n.failure_reason else None,
        "failure_detail": n.failure_detail,
        "created_at": n.created_at.isoformat(),
        "updated_at": n.updated_at.isoformat(),
    }


def attempt_to_dict(number: int, a: Attempt) -> dict[str, Any]:
    return {
        "number": number,
        "started_at": a.started_at.isoformat(),
        "duration_ms": a.duration_ms,
        "outcome": "success" if a.ok else "failure",
        "status_code": a.status_code,
        "reason": a.reason.value if a.reason else None,
    }


class AdviceDecisionRequest(BaseModel):
    """Решение оператора. Лишние поля запрещены, значения только строки.

    Допустимость значений (`accepted`/`rejected`, длина комментария) проверяет сервис.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    decision: str
    comment: str


def advice_to_dict(view: AdviceView) -> dict[str, Any]:
    proposal, decision = view.proposal, view.decision
    return {
        "id": proposal.id,
        "notification_id": proposal.notification_id,
        "action": proposal.action.value,
        "reason": proposal.reason,
        "evidence": [{"field": item.field, "value": item.value} for item in proposal.evidence],
        "confidence": proposal.confidence,
        "status": view.status.value,
        "created_at": proposal.created_at.isoformat(),
        "decision": None
        if decision is None
        else {
            "decision": decision.decision.value,
            "comment": decision.comment,
            "decided_at": decision.decided_at.isoformat(),
        },
    }
