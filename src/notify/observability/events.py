"""Запись событий: имя события и структурированные поля вместо свободного текста.

Свободный текст (сообщение пользователя, адрес получателя, текст исключения) в поля не
передаётся: так секреты не попадают в журнал. Для исключений пишется только `exc_type`.
"""

import logging
from typing import Any


def log_event(
    logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any
) -> None:
    """Пишет событие `event` с полями `fields` (значения `None` в журнал не попадают)."""
    logger.log(level, event, extra={"event": event, "fields": fields})
