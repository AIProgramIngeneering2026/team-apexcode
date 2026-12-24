"""Фабрика приложения. Все зависимости внедряются снаружи (ADR-0004, п. 8)."""

from contextlib import asynccontextmanager
from typing import Protocol

from fastapi import FastAPI

from notify.api.advice_routes import build_advice_router
from notify.api.errors import register_error_handlers
from notify.api.middleware import BodySizeLimitMiddleware, CorrelationIdMiddleware
from notify.api.routes import build_router
from notify.channels.registry import Registry
from notify.domain.advice_service import AdviceService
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
    advice: AdviceService | None = None,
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

    app = FastAPI(title="Notify API", version="0.5.0", lifespan=lifespan)
    register_error_handlers(app)
    app.include_router(build_router(repo, registry))
    if advice is not None:  # ADVISOR=off: маршрутов советов нет, откат без миграции (ADR-0008)
        app.include_router(build_advice_router(advice))
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(CorrelationIdMiddleware)
    return app