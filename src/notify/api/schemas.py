"""Тело запроса и сериализация ответов по docs/api/openapi.yaml (схемы Notification, Attempt)."""

from typing import Any

from pydantic import BaseModel, ConfigDict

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
