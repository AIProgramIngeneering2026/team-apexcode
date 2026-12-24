"""PostgreSQL implementation for repository contract tests (opt-in via environment)."""

import os

import pytest
from sqlalchemy import text

from notify.storage.engine import create_engine_for_url
from notify.storage.migrate import upgrade
from notify.storage.sql import SqlAdviceRepository, SqlNotificationRepository

NAME = "postgres"


def make(_tmp_path):
    url = os.environ.get("NOTIFY_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("NOTIFY_TEST_POSTGRES_URL is not configured")
    pytest.importorskip("psycopg")
    upgrade(url)
    engine = create_engine_for_url(url)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM advice_decisions"))
        conn.execute(text("DELETE FROM advice_proposals"))
        conn.execute(text("DELETE FROM delivery_attempts"))
        conn.execute(text("DELETE FROM notifications"))
    return SqlNotificationRepository(engine)


def make_advice(tmp_path):
    repo = make(tmp_path)
    return repo, SqlAdviceRepository(repo._engine)
