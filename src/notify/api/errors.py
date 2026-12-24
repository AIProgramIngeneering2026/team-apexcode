"""Единый формат ошибок: `{"error": {"code", "message", "details", "correlation_id"}}`.

Правила (практика 4, п. 3; docs/api/openapi.yaml):
- статус по смыслу, `200` с ошибкой внутри нет нигде;
- в ответе нет трасс, путей к файлам, SQL и значений из запроса (Н-«скрытое»: токен в `recipient`
  не должен вернуться эхом, в том числе в ошибках валидации FastAPI/Pydantic);
- `details` всегда объект.
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

from notify.domain.errors import (
    AdviceNotFound,
    AdvisorInvalidResponse,
    DecisionConflict,
    IdempotencyKeyConflict,
    InvalidParams,
    InvalidTransition,
    NotificationNotAnalyzable,
    NotificationNotFinished,
    NotificationNotFound,
    NotifyError,
    UnknownChannel,
)
from notify.observability import log_event

logger = logging.getLogger(__name__)

STATUS_BY_CODE = {
    "bad_request": 400,
    "missing_idempotency_key": 400,
    "not_found": 404,
    "advice_not_found": 404,
    "method_not_allowed": 405,
    "idempotency_key_conflict": 409,
    "invalid_transition": 409,
    "notification_not_finished": 409,
    "notification_not_analyzable": 409,
    "decision_conflict": 409,
    "payload_too_large": 413,
    "unknown_channel": 422,
    "invalid_params": 422,
    "internal_error": 500,
    "advisor_unavailable": 502,
    "advisor_invalid_response": 502,
    "advisor_timeout": 504,
}


class ApiError(Exception):
    """Ошибка уровня API (формат запроса, заголовки). Ошибки ядра переводит handler ниже."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.code = code
        self.status = STATUS_BY_CODE[code]
        self.message = message
        self.details = details or {}
        super().__init__(message)


def error_body(
    code: str, message: str, details: dict[str, Any], correlation_id: str
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "correlation_id": correlation_id,
        }
    }


def _correlation_headers(correlation_id: str) -> dict[str, str] | None:
    return {"X-Correlation-ID": correlation_id} if correlation_id else None


def _domain_details(exc: NotifyError) -> dict[str, Any]:
    """Контекст ошибки ядра для поля `details`; значений из запроса здесь нет."""
    if isinstance(exc, UnknownChannel):
        return {"channel": exc.channel, "available": list(exc.available)}
    if isinstance(exc, InvalidParams):
        return {"fields": [{"field": f.field, "problem": f.problem} for f in exc.fields]}
    if isinstance(exc, InvalidTransition):
        return {
            "notification_id": exc.notification_id,
            "current_status": exc.current_status,
            "requested_status": exc.requested_status,
        }
    if isinstance(exc, NotificationNotFound):
        return {"notification_id": exc.notification_id}
    if isinstance(exc, IdempotencyKeyConflict):
        return {"header": "Idempotency-Key"}
    if isinstance(exc, NotificationNotFinished | NotificationNotAnalyzable):
        return {"notification_id": exc.notification_id, "current_status": exc.current_status}
    if isinstance(exc, AdviceNotFound):
        return {"notification_id": exc.notification_id} if exc.notification_id else {}
    if isinstance(exc, DecisionConflict):
        return {"advice_id": exc.advice_id}
    if isinstance(exc, AdvisorInvalidResponse):
        return {"violation": exc.violation}  # код из закрытого списка, текст агента не возвращается
    return {}


def register_error_handlers(app: FastAPI) -> None:
    def response(
        request: Request,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        status: int | None = None,
    ) -> JSONResponse:
        correlation_id = getattr(request.state, "correlation_id", "")
        request.state.error_code = code
        return JSONResponse(
            error_body(code, message, details or {}, correlation_id),
            status_code=status or STATUS_BY_CODE[code],
            headers=_correlation_headers(correlation_id),
        )

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return response(request, exc.code, exc.message, exc.details, exc.status)

    @app.exception_handler(NotifyError)
    async def domain_error(request: Request, exc: NotifyError):
        return response(request, exc.code, str(exc), _domain_details(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        fields = []
        for err in exc.errors():
            location = err.get("loc", ())
            field = str(location[-1]) if location else "request"
            fields.append({"field": field, "problem": "invalid or missing value"})
        return response(
            request, "invalid_params", "Request parameters are invalid", {"fields": fields}
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return response(request, "not_found", "Resource not found", {})
        if exc.status_code == 405:
            return response(request, "method_not_allowed", "Method not allowed", {}, 405)
        if exc.status_code < 500:
            return response(request, "bad_request", "Request failed", {}, exc.status_code)
        return response(
            request, "internal_error", "Internal server error", {}, exc.status_code
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        request.state.error_code = "internal_error"
        log_event(
            logger,
            "http.unhandled_exception",
            logging.ERROR,
            operation="http_request",
            outcome="error",
            error_code="internal_error",
            exc_type=type(exc).__name__,  # текст исключения может содержать секреты
        )
        correlation_id = getattr(request.state, "correlation_id", "")
        body = error_body("internal_error", "Internal server error", {}, correlation_id)
        return JSONResponse(
            body, status_code=500, headers=_correlation_headers(correlation_id)
        )
