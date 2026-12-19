"""Контекст корреляции: ID запроса и `job_id`, доступные из любого места обработки.

`ContextVar` копируется в потоки, которые запускает Starlette для обычных эндпоинтов, но НЕ
переходит в потоки пула воркера: воркер привязывает контекст сам (`bind`) в начале обработки.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_VARS: dict[str, ContextVar[str | None]] = {
    "correlation_id": ContextVar("correlation_id", default=None),
    "job_id": ContextVar("job_id", default=None),
    "request_correlation_id": ContextVar("request_correlation_id", default=None),
}


@contextmanager
def bind(**values: str | None) -> Iterator[None]:
    """Привязывает значения к текущему контексту на время блока."""
    unknown = set(values) - set(_VARS)
    if unknown:
        raise ValueError(f"unknown context keys: {sorted(unknown)}")
    tokens = [(_VARS[key], _VARS[key].set(value)) for key, value in values.items()]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def current_context() -> dict[str, str]:
    """Непустые значения контекста; попадают в каждую запись журнала."""
    return {key: value for key, var in _VARS.items() if (value := var.get()) is not None}
