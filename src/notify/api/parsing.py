"""Общий разбор тела запроса: JSON-объект и ошибки валидации в формате API."""

import json
from typing import Any

from fastapi import Request
from pydantic import ValidationError

from notify.api.errors import ApiError


async def read_json_object(request: Request) -> dict[str, Any]:
    """Тело запроса как JSON-объект; иначе `400 bad_request`."""
    raw = await request.body()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError("bad_request", "Request body is not valid JSON") from None
    if not isinstance(payload, dict):
        raise ApiError("bad_request", "Request body must be a JSON object")
    return payload


def payload_error(exc: ValidationError) -> ApiError:
    """`422 invalid_params` с именами полей; значения из запроса в ответ не попадают."""
    fields = []
    for error in exc.errors():
        location = error.get("loc", ())
        field = str(location[0]) if location else "request"
        fields.append({"field": field, "problem": "missing, invalid, or unexpected field"})
    return ApiError("invalid_params", "Request parameters are invalid", {"fields": fields})
