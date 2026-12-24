"""Сборка сервиса: SQL-репозиторий, реестр каналов, HTTP-адаптер, воркер, API.

Запуск: `uvicorn notify.main:create --factory --port 8000`. Схему БД создают миграции
(`alembic upgrade head`), приложение таблиц не создаёт. Webhook отправляет `HttpxSender`
с проверкой подтверждения получателя (`check_ack_body`); его таймауты и повторы задаются
переменными HTTP_* (см. .env.example). Советы агента (практика 8) обслуживает mock-агент:
`ADVISOR=mock` (по умолчанию) или `off` (маршруты советов не подключаются),
`ADVISOR_TIMEOUT_SECONDS` — предел ожидания ответа агента.
"""

import os

from fastapi import FastAPI


def create() -> FastAPI:
    """Собрать приложение с выбранным хранилищем, HTTPX-адаптером и фоновым воркером.

    Импорты локальные, чтобы сборка оставалась ленивой при импорте модуля.
    """
    from notify.adapters.ack import check_ack_body
    from notify.adapters.httpx_sender import HttpxSender
    from notify.adapters.mock_advisor import MockAdvisor
    from notify.api.app import create_app
    from notify.channels.log import LogChannel
    from notify.channels.registry import Registry
    from notify.channels.webhook import WebhookChannel
    from notify.domain.advice_service import AdviceService
    from notify.domain.dispatcher import Dispatcher
    from notify.observability.jsonlog import configure_logging
    from notify.storage.engine import create_engine_for_url
    from notify.storage.sql import SqlAdviceRepository, SqlNotificationRepository
    from notify.worker import Worker

    configure_logging()
    advisor_mode = os.environ.get("ADVISOR", "mock").lower()
    if advisor_mode not in ("mock", "off"):
        raise ValueError("ADVISOR must be 'mock' or 'off'")
    advisor_timeout = float(os.environ.get("ADVISOR_TIMEOUT_SECONDS", "5"))
    if advisor_timeout <= 0:
        raise ValueError("ADVISOR_TIMEOUT_SECONDS must be positive")
    url = os.environ.get("NOTIFY_DATABASE_URL", "sqlite:///notify.db")
    engine = create_engine_for_url(url)
    repo = SqlNotificationRepository(engine)
    sender = HttpxSender(
        attempt_timeout=float(os.environ.get("HTTP_ATTEMPT_TIMEOUT_SECONDS", "5")),
        max_attempts=int(os.environ.get("HTTP_MAX_ATTEMPTS", "3")),
        retry_pause=float(os.environ.get("HTTP_RETRY_PAUSE_SECONDS", "1")),
        total_deadline=float(os.environ.get("HTTP_TOTAL_DEADLINE_SECONDS", "17")),
        body_check=check_ack_body,
    )
    registry = Registry([LogChannel(), WebhookChannel(sender)])
    worker = Worker(
        repo,
        Dispatcher(registry),
        poll_interval=float(os.environ.get("WORKER_POLL_INTERVAL_SECONDS", "1")),
        concurrency=int(os.environ.get("WORKER_CONCURRENCY", "4")),
    )
    advice = None
    if advisor_mode == "mock":
        advice = AdviceService(
            repo, SqlAdviceRepository(engine), MockAdvisor(), timeout=advisor_timeout
        )
    return create_app(repo, registry, background=worker, advice=advice)