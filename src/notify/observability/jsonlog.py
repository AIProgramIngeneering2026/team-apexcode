"""JSON-формат журнала и настройка логирования из окружения.

Одна запись — один JSON-объект на строку. Обязательные поля: `ts` (UTC, ISO-8601), `level`,
`logger`, `event`. Для событий добавляются поля события и контекст корреляции.

Что формат НЕ выводит: текст и трассировку исключений (только `exc_type`).
"""

import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

from notify.observability.context import current_context

_HANDLER_MARK = "_notify_json_handler"
# Эти логгеры пишут URL получателя (httpx: «HTTP Request: POST https://...?token=...»).
_QUIET_LOGGERS = ("httpx", "httpcore")
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error")


def _record_data(record: logging.LogRecord) -> dict[str, Any]:
    created = datetime.fromtimestamp(record.created, UTC)
    data: dict[str, Any] = {
        "ts": created.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "level": record.levelname,
        "logger": record.name,
        "event": getattr(record, "event", None) or "log",
    }
    data.update(current_context())
    fields = getattr(record, "fields", None)
    if fields is None:
        data["message"] = record.getMessage()
    else:
        data.update({key: value for key, value in fields.items() if value is not None})
    if record.exc_info and record.exc_info[0] is not None and "exc_type" not in data:
        data["exc_type"] = record.exc_info[0].__name__
    return data


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(_record_data(record), ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Читаемый вид для локальной отладки (`LOG_FORMAT=text`); содержимое то же."""

    def format(self, record: logging.LogRecord) -> str:
        data = _record_data(record)
        head = f"{data.pop('ts')} {data.pop('level'):<7} {data.pop('event')}"
        data.pop("logger")
        return head + "".join(f" {key}={value}" for key, value in data.items())


def configure_logging(
    level: str | None = None, fmt: str | None = None, stream: TextIO | None = None
) -> logging.Handler:
    """Включает JSON-журнал на корневом логгере. Настройки: `LOG_LEVEL`, `LOG_FORMAT`.

    Повторный вызов заменяет прежний обработчик, а не добавляет второй. Возвращает обработчик
    (для `reset_logging` в тестах).
    """
    level_name = (level or os.environ.get("LOG_LEVEL", "INFO")).upper()
    log_format = (fmt or os.environ.get("LOG_FORMAT", "json")).lower()
    if level_name not in logging.getLevelNamesMapping():
        raise ValueError(f"unknown LOG_LEVEL: {level_name}")
    if log_format not in ("json", "text"):
        raise ValueError("LOG_FORMAT must be 'json' or 'text'")

    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(old)

    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    setattr(handler, _HANDLER_MARK, True)

    saved: list[tuple[logging.Logger, int, list[logging.Handler], bool, bool]] = []
    names = (*_QUIET_LOGGERS, *_UVICORN_LOGGERS, "uvicorn.access")
    touched = [root, *map(logging.getLogger, names)]
    for logger in touched:
        saved.append(
            (logger, logger.level, list(logger.handlers), logger.propagate, logger.disabled)
        )
    handler._saved_state = saved  # type: ignore[attr-defined]

    root.addHandler(handler)
    root.setLevel(level_name)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    # uvicorn пишет в свои обработчики: направляем его сообщения в общий JSON-поток,
    # а access-лог отключаем, потому что запросы пишет `http.request.completed`.
    for name in _UVICORN_LOGGERS:
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    return handler


def reset_logging(handler: logging.Handler) -> None:
    """Откатывает `configure_logging` (нужно тестам, чтобы не менять глобальное состояние)."""
    logging.getLogger().removeHandler(handler)
    for logger, level, handlers, propagate, disabled in getattr(handler, "_saved_state", []):
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.propagate = propagate
        logger.disabled = disabled
