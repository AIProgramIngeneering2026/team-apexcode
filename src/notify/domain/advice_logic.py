"""Контекст для агента и проверка его ответа (ADR-0008, docs/tool-contract.md).

Контекст строится по списку разрешённых полей. В него не попадают `recipient` (в URL бывает
токен), `message`, id, ключи и ID корреляции. Ответ агента принимается, только если он
в точности соответствует схеме, действие допустимо для статуса, а каждый факт совпадает
с переданным контекстом. При нарушении бросается `AdvisorInvalidResponse(violation)`.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from notify.domain.advice import (
    ALLOWED_ACTIONS_BY_STATUS,
    MAX_EVIDENCE_ITEMS,
    MAX_REASON_LENGTH,
    AdviceAction,
    Evidence,
)
from notify.domain.channel import Attempt
from notify.domain.errors import AdvisorInvalidResponse
from notify.domain.notification import Notification

ADVICE_KEYS = frozenset({"action", "reason", "evidence", "confidence"})


@dataclass(frozen=True)
class ValidatedAdvice:
    action: AdviceAction
    reason: str
    evidence: tuple[Evidence, ...]
    confidence: float


def build_context(notification: Notification, attempts: Sequence[Attempt]) -> dict[str, Any]:
    """Разрешённые агенту поля завершённого уведомления (и только они)."""
    reason = notification.failure_reason
    return {
        "channel": notification.channel,
        "status": notification.status.value,
        "failure_reason": reason.value if reason else None,
        "failure_detail": notification.failure_detail,
        "attempts_count": len(attempts),
        "attempts": [
            {
                "number": number,
                "outcome": "success" if attempt.ok else "failure",
                "status_code": attempt.status_code,
                "reason": attempt.reason.value if attempt.reason else None,
                "duration_ms": attempt.duration_ms,
            }
            for number, attempt in enumerate(attempts, start=1)
        ],
    }


def flatten_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """Скалярные значения по путям: `failure_reason`, `attempts.0.status_code`, ..."""
    flat: dict[str, Any] = {}

    def walk(prefix: str, node: Any) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                walk(f"{prefix}.{key}" if prefix else str(key), value)
        elif isinstance(node, list | tuple):
            for index, value in enumerate(node):
                walk(f"{prefix}.{index}", value)
        else:
            flat[prefix] = node

    walk("", context)
    return flat


def _same(left: Any, right: Any) -> bool:
    """Равенство с учётом типа: `True` и `1` — разные значения."""
    return type(left) is type(right) and left == right


def _fail(violation: str) -> AdvisorInvalidResponse:
    return AdvisorInvalidResponse(violation)


def validate_advice(raw: Any, context: Mapping[str, Any], status: str) -> ValidatedAdvice:
    """Проверяет ответ агента. Возвращает проверенный совет или бросает `AdvisorInvalidResponse`."""
    if not isinstance(raw, Mapping):
        raise _fail("not_an_object")
    if set(raw) - ADVICE_KEYS:
        raise _fail("forbidden_field")  # например, `decision`, `status`, `comment`
    if ADVICE_KEYS - set(raw):
        raise _fail("missing_field")

    action = _validate_action(raw["action"], status)
    reason = _validate_reason(raw["reason"])
    evidence = _validate_evidence(raw["evidence"], context)
    confidence = _validate_confidence(raw["confidence"])
    return ValidatedAdvice(action, reason, evidence, confidence)


def _validate_action(value: Any, status: str) -> AdviceAction:
    if not isinstance(value, str) or value not in {item.value for item in AdviceAction}:
        raise _fail("unknown_action")
    action = AdviceAction(value)
    if action not in ALLOWED_ACTIONS_BY_STATUS.get(status, frozenset()):
        raise _fail("action_not_allowed_for_status")
    return action


def _validate_reason(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail("empty_reason")
    reason = value.strip()
    if len(reason) > MAX_REASON_LENGTH:
        raise _fail("reason_too_long")
    return reason


def _validate_evidence(value: Any, context: Mapping[str, Any]) -> tuple[Evidence, ...]:
    if not isinstance(value, list | tuple) or not 1 <= len(value) <= MAX_EVIDENCE_ITEMS:
        raise _fail("bad_evidence")
    flat = flatten_context(context)
    items: list[Evidence] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"field", "value"}:
            raise _fail("bad_evidence")
        field = item["field"]
        if not isinstance(field, str):
            raise _fail("bad_evidence")
        if field not in flat or not _same(flat[field], item["value"]):
            raise _fail("evidence_mismatch")
        items.append(Evidence(field, item["value"]))
    return tuple(items)


def _validate_confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _fail("bad_confidence")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise _fail("bad_confidence")
    return number
