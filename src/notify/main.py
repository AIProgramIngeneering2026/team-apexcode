"""Сборка сервиса: SQL-репозиторий, реестр каналов, воркер, API.

Запуск: `uvicorn notify.main:create --factory --port 8000`. Схему БД создают миграции
(`alembic upgrade head`), приложение таблиц не создаёт. Реальный httpx-адаптер — практика 6,
webhook отправляется через `HttpxSender` с проверкой ACK.
"""

import os

from fastapi import FastAPI


def create() -> FastAPI:
    """Собрать приложение с SQLite, HTTPX-адаптером и фоновым воркером.

    Импорты локальные, чтобы сборка оставалась ленивой при импорте модуля.
    """
    from notify.adapters.ack import check_ack_body
    from notify.adapters.httpx_sender import HttpxSender
    from notify.api.app import create_app
    from notify.channels.log import LogChannel
    from notify.channels.registry import Registry
    from notify.channels.webhook import WebhookChannel
    from notify.domain.dispatcher import Dispatcher
    from notify.storage.sql import SqlNotificationRepository, create_sqlite_engine
    from notify.worker import Worker

    url = os.environ.get("NOTIFY_DATABASE_URL", "sqlite:///notify.db")
    repo = SqlNotificationRepository(create_sqlite_engine(url))
    registry = Registry([LogChannel(), WebhookChannel(HttpxSender(body_check=check_ack_body))])
    worker = Worker(
        repo,
        Dispatcher(registry),
        poll_interval=float(os.environ.get("WORKER_POLL_INTERVAL_SECONDS", "1")),
        concurrency=int(os.environ.get("WORKER_CONCURRENCY", "4")),
    )
    return create_app(repo, registry, background=worker)
