"""Сборка сервиса: SQL-репозиторий, реестр каналов, HTTP-адаптер, воркер, API.

Запуск: `uvicorn notify.main:create --factory --port 8000`. Схему БД создают миграции
(`alembic upgrade head`), приложение таблиц не создаёт. Webhook отправляет `HttpxSender`
с проверкой подтверждения получателя (`check_ack_body`); его таймауты и повторы задаются
переменными HTTP_* (см. .env.example).
"""

import os

from fastapi import FastAPI


def create() -> FastAPI:
    """Собрать приложение с выбранным хранилищем, HTTPX-адаптером и фоновым воркером.

    Импорты локальные, чтобы сборка оставалась ленивой при импорте модуля.
    """
    from notify.adapters.ack import check_ack_body
    from notify.adapters.httpx_sender import HttpxSender
    from notify.api.app import create_app
    from notify.channels.log import LogChannel
    from notify.channels.registry import Registry
    from notify.channels.webhook import WebhookChannel
    from notify.domain.dispatcher import Dispatcher
    from notify.observability.jsonlog import configure_logging
    from notify.storage.engine import create_engine_for_url
    from notify.storage.sql import SqlNotificationRepository
    from notify.worker import Worker

    configure_logging()
    url = os.environ.get("NOTIFY_DATABASE_URL", "sqlite:///notify.db")
    repo = SqlNotificationRepository(create_engine_for_url(url))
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
    return create_app(repo, registry, background=worker)