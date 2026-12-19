"""Диагностика: JSON-журнал, события Job и контекст корреляции (практика 7).

Пакет зависит только от стандартной библиотеки и не импортирует другие слои Notify
(проверяет tests/test_architecture.py), поэтому его могут использовать все слои.
"""

from notify.observability.context import bind, current_context
from notify.observability.events import log_event

__all__ = ["bind", "current_context", "log_event"]
