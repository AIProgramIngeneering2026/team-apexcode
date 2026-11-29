"""Эндпоинты. Тонкий слой: валидация формы запроса, вызов порта, сериализация.

Правил переходов, SQL и отправки здесь нет: `InvalidTransition` приходит из ядра/репозитория
и превращается в 409 обработчиком из errors.py.
"""

import json

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from notify.api.errors import ApiError
from notify.api.idempotency import request_hash, validate_key
from notify.api.schemas import (
    NotificationCreate,
    attempt_to_dict,
    notification_to_dict,
)
from notify.channels.registry import Registry
from notify.domain.errors import InvalidParams, NotificationNotFound
from notify.domain.notification import Notification, NotificationStatus
from notify.domain.repository import NotificationRepository


def build_router(repo: NotificationRepository, registry: Registry) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/notifications",
        status_code=201,
        responses={200: {}, 400: {}, 409: {}, 413: {}, 422: {}, 500: {}},
    )
    async def create_notification(request: Request):
        raw = await request.body()
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise ApiError("bad_request", "Request body is not valid JSON") from None
        if not isinstance(payload, dict):
            raise ApiError("bad_request", "Request body must be a JSON object")

        key = validate_key(request.headers.get("Idempotency-Key"))
        try:
            data = NotificationCreate.model_validate(payload)
        except ValidationError as exc:
            fields = []
            for error in exc.errors():
                location = error.get("loc", ())
                field = str(location[0]) if location else "request"
                fields.append(
                    {
                        "field": field,
                        "problem": "missing, invalid, or unexpected field",
                    }
                )
            raise ApiError(
                "invalid_params",
                "Request parameters are invalid",
                {"fields": fields},
            ) from None

        channel = registry.get(data.channel)
        errors = channel.validate(data.recipient, data.message)
        if errors:
            raise InvalidParams(tuple(errors))

        notification = Notification.create(data.channel, data.recipient, data.message)
        digest = request_hash(data.channel, data.recipient, data.message)
        result = await run_in_threadpool(repo.create, notification, key, digest)
        return JSONResponse(
            notification_to_dict(result.notification),
            status_code=201 if result.created else 200,
        )

    @router.get("/notifications", responses={422: {}, 500: {}})
    def list_notifications(
        status: NotificationStatus | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        items, total = repo.list(status, limit, offset)
        return {
            "items": [notification_to_dict(notification) for notification in items],
            "total": total,
        }

    @router.get("/notifications/{id}", responses={404: {}, 500: {}})
    def get_notification(id: str):
        notification = repo.get(id)
        if notification is None:
            raise NotificationNotFound(id)
        attempts = [
            attempt_to_dict(number, attempt)
            for number, attempt in enumerate(repo.attempts(id), start=1)
        ]
        return {**notification_to_dict(notification), "attempts": attempts}

    @router.post(
        "/notifications/{id}/cancel",
        responses={404: {}, 409: {}, 500: {}},
    )
    def cancel_notification(id: str):
        return notification_to_dict(repo.cancel(id))

    @router.get("/channels")
    def list_channels():
        return {
            "channels": [
                {
                    "name": channel.name,
                    "recipient_format": channel.recipient_format,
                    "max_message_length": channel.max_message_length,
                }
                for channel in registry.list_channels()
            ]
        }

    @router.get("/health", responses={503: {}})
    def health():
        ok = repo.ping()
        return JSONResponse(
            {
                "status": "ok" if ok else "unavailable",
                "checks": {"database": "ok" if ok else "down"},
            },
            status_code=200 if ok else 503,
        )

    return router
