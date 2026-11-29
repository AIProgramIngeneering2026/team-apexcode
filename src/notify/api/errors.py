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
from notify.domain.errors import (NotifyError, UnknownChannel, InvalidParams, InvalidTransition,
    NotificationNotFound, IdempotencyKeyConflict)

logger = logging.getLogger(__name__)
STATUS_BY_CODE = {"bad_request":400,"missing_idempotency_key":400,"not_found":404,
 "method_not_allowed":405,"idempotency_key_conflict":409,"invalid_transition":409,
 "payload_too_large":413,"unknown_channel":422,"invalid_params":422,"internal_error":500}


class ApiError(Exception):
    """Ошибка уровня API (формат запроса, заголовки). Ошибки ядра переводит handler ниже."""

    def __init__(
        self, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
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


def register_error_handlers(app: FastAPI) -> None:
    def response(request: Request, code: str, message: str, details: dict[str, Any] | None = None, status: int | None = None):
        cid = getattr(request.state, "correlation_id", "")
        return JSONResponse(error_body(code,message,details or {},cid), status_code=status or STATUS_BY_CODE[code],
                            headers={"X-Correlation-ID":cid} if cid else None)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return response(request, exc.code, exc.message, exc.details, exc.status)

    @app.exception_handler(NotifyError)
    async def domain_error(request: Request, exc: NotifyError):
        if isinstance(exc, UnknownChannel):
            details={"channel":exc.channel,"available":list(exc.available)}
        elif isinstance(exc, InvalidParams):
            details={"fields":[{"field":f.field,"problem":f.problem} for f in exc.fields]}
        elif isinstance(exc, InvalidTransition):
            details={"notification_id":exc.notification_id,"current_status":exc.current_status,"requested_status":exc.requested_status}
        elif isinstance(exc, NotificationNotFound):
            details={"notification_id":exc.notification_id}
        elif isinstance(exc, IdempotencyKeyConflict):
            details={"header":"Idempotency-Key"}
        else:
            details={}
        return response(request, exc.code, str(exc), details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        fields=[]
        for err in exc.errors():
            loc=err.get("loc",())
            field=str(loc[-1]) if loc else "request"
            fields.append({"field":field,"problem":"invalid or missing value"})
        return response(request,"invalid_params","Request parameters are invalid",{"fields":fields})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return response(request,"not_found","Resource not found",{})
        if exc.status_code == 405:
            return response(request,"method_not_allowed","Method not allowed",{},405)
        return response(request,"bad_request" if exc.status_code < 500 else "internal_error",
                        "Request failed" if exc.status_code < 500 else "Internal server error",{},exc.status_code)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        logger.error("unhandled API exception: %s", type(exc).__name__)
        cid=getattr(request.state,"correlation_id","")
        body=error_body("internal_error","Internal server error",{},cid)
        return JSONResponse(body,status_code=500,headers={"X-Correlation-ID":cid} if cid else None)
