"""Фабрика приложения. Все зависимости внедряются снаружи (ADR-0004, п. 8)."""

from contextlib import asynccontextmanager
from typing import Protocol

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from notify.api.errors import register_error_handlers
from notify.api.middleware import BodySizeLimitMiddleware, CorrelationIdMiddleware
from notify.api.routes import build_router
from notify.channels.registry import Registry
from notify.domain.repository import NotificationRepository


class Lifecycle(Protocol):
    """Фоновый сервис с запуском и остановкой (его реализует `notify.worker.Worker`)."""

    def start(self) -> None: ...

    def stop(self) -> None: ...


def create_app(
    repo: NotificationRepository,
    registry: Registry,
    *,
    background: Lifecycle | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background is not None:
            background.start()
        try:
            yield
        finally:
            if background is not None:
                background.stop()

    app = FastAPI(title="Notify API", version="0.3.0", lifespan=lifespan)
    register_error_handlers(app)
    app.include_router(build_router(repo, registry))

    def custom_openapi():
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
        for old_path, new_path in (
            ("/notifications/{notification_id}", "/notifications/{id}"),
            (
                "/notifications/{notification_id}/cancel",
                "/notifications/{id}/cancel",
            ),
        ):
            if old_path in schema["paths"]:
                operations = schema["paths"].pop(old_path)
                for operation in operations.values():
                    for parameter in operation.get("parameters", []):
                        if parameter.get("name") == "notification_id":
                            parameter["name"] = "id"
                schema["paths"][new_path] = operations
        app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = custom_openapi

    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(CorrelationIdMiddleware)
    return app
