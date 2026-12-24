"""Mock-агент: заранее подготовленные ответы вместо LLM (практика 8, ADR-0008).

По умолчанию отвечает по таблице правил (причина отказа → совет). Для тестов принимает
сценарий: элементы выдаются по очереди — словарь (вернуть), исключение или класс
исключения (бросить), функция от контекста (вызвать); когда сценарий исчерпан, снова
работают правила по умолчанию. Реализует порт `notify.domain.advice.Advisor`.
"""

import copy
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from typing import Any

Scripted = Mapping[str, Any] | BaseException | type[BaseException] | Callable[[dict], Any]

_RULES: dict[str, tuple[str, float, str]] = {
    "timeout": (
        "check_delivery",
        0.8,
        "Ответ получателя не получен. Перед повтором стоит сверить доставку.",
    ),
    "bad_response": (
        "check_delivery",
        0.7,
        "Ответ получателя не соответствует контракту. Стоит сверить, принял ли он сообщение.",
    ),
    "interrupted": (
        "check_delivery",
        0.7,
        "Отправка была прервана. Получатель мог получить сообщение, стоит сверить доставку.",
    ),
    "rejected_by_receiver": (
        "fix_recipient",
        0.85,
        "Получатель отклонил запрос. Стоит проверить адрес и права доступа.",
    ),
    "invalid_params": (
        "fix_recipient",
        0.6,
        "Параметры отклонены при отправке. Стоит проверить адрес получателя.",
    ),
    "receiver_error": (
        "contact_receiver_owner",
        0.75,
        "Получатель отвечал ошибкой сервера на всех попытках. Стоит связаться с его владельцем.",
    ),
    "internal_error": (
        "escalate_internal",
        0.6,
        "Внутренняя ошибка при отправке. Стоит передать разработчикам Notify.",
    ),
}


def default_advice(context: Mapping[str, Any]) -> dict[str, Any]:
    """Совет по правилам для контекста из `build_context`."""
    if context.get("status") == "delivered":
        return {
            "action": "no_action",
            "reason": "Уведомление доставлено, действий не требуется.",
            "evidence": [{"field": "status", "value": "delivered"}],
            "confidence": 0.9,
        }
    failure_reason = context.get("failure_reason")
    if failure_reason is None:
        return {
            "action": "no_action",
            "reason": "Для этого состояния совета нет.",
            "evidence": [{"field": "status", "value": context.get("status")}],
            "confidence": 0.5,
        }
    action, confidence, reason = _RULES.get(
        failure_reason,
        ("escalate_internal", 0.6, "Причина отказа неизвестна. Стоит передать разработчикам."),
    )
    return {
        "action": action,
        "reason": reason,
        "evidence": [{"field": "failure_reason", "value": failure_reason}],
        "confidence": confidence,
    }


class MockAdvisor:
    name = "mock"

    def __init__(self, script: Iterable[Scripted] = ()) -> None:
        self._script: deque[Scripted] = deque(script)
        self._lock = threading.Lock()
        self.calls = 0
        self.contexts: list[dict[str, Any]] = []

    def advise(self, context: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.calls += 1
            self.contexts.append(copy.deepcopy(context))
            item = self._script.popleft() if self._script else None
        if item is None:
            return default_advice(context)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, type) and issubclass(item, BaseException):
            raise item()
        if callable(item):
            return item(context)  # type: ignore[return-value]  # вызывается вне блокировки
        return copy.deepcopy(dict(item))
