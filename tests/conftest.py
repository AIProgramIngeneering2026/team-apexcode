"""Общие фикстуры: изоляция логирования и перехват JSON-журнала (практика 7)."""

import io
import json
import logging

import pytest

from notify.observability.jsonlog import configure_logging, reset_logging

_WATCHED = ("", "httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access")


@pytest.fixture(autouse=True)
def _isolate_logging():
    """`notify.main.create()` настраивает логирование глобально: после теста возвращаем всё."""
    saved = []
    for name in _WATCHED:
        logger = logging.getLogger(name)
        state = (logger, logger.level, list(logger.handlers), logger.propagate, logger.disabled)
        saved.append(state)
    yield
    for logger, level, handlers, propagate, disabled in saved:
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.propagate = propagate
        logger.disabled = disabled


class LogCapture:
    """Всё, что приложение записало в JSON-журнал за тест."""

    def __init__(self, stream: io.StringIO) -> None:
        self._stream = stream

    @property
    def text(self) -> str:
        return self._stream.getvalue()

    @property
    def lines(self) -> list[str]:
        return [line for line in self.text.splitlines() if line.strip()]

    @property
    def records(self) -> list[dict]:
        """Каждая строка журнала обязана быть JSON-объектом, иначе тест падает."""
        return [json.loads(line) for line in self.lines]

    def events(self, name: str | None = None, **match) -> list[dict]:
        return [
            rec
            for rec in self.records
            if (name is None or rec["event"] == name)
            and all(rec.get(key) == value for key, value in match.items())
        ]


@pytest.fixture
def logs():
    """Настоящий `configure_logging` (JSON, INFO) с записью в память, как в рабочем запуске."""
    stream = io.StringIO()
    handler = configure_logging(level="INFO", fmt="json", stream=stream)
    yield LogCapture(stream)
    reset_logging(handler)
