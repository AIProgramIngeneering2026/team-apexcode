"""Перенос SQLite → PostgreSQL вместе с таблицами советов (практика 8). Нужен PostgreSQL."""

import importlib.util
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from notify.domain.advice import AdviceAction, AdviceProposal, DecisionValue, Evidence
from notify.storage.sql import SqlAdviceRepository
from tests.storage.helpers import NOW, make_sql_repo, to_state

pytestmark = pytest.mark.postgres

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "migrate_sqlite_to_postgres.py"
TABLES = ("advice_decisions", "advice_proposals", "delivery_attempts", "notifications")


def load_script():
    spec = importlib.util.spec_from_file_location("migrate_sqlite_to_postgres", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def postgres_url():
    url = os.environ.get("NOTIFY_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("NOTIFY_TEST_POSTGRES_URL is not configured")
    pytest.importorskip("psycopg")
    script = load_script()
    script.upgrade_postgres(url)
    engine = create_engine(url)

    def clear():
        with engine.begin() as conn:
            for table in TABLES:
                conn.execute(text(f"DELETE FROM {table}"))

    clear()
    yield url
    clear()
    engine.dispose()


def test_migration_copies_notifications_attempts_proposals_and_decisions(tmp_path, postgres_url):
    sqlite_url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "failed")
    advice = SqlAdviceRepository(repo._engine)
    item = AdviceProposal.create(
        notification_id, AdviceAction.CHECK_DELIVERY, "r", (Evidence("status", "failed"),), 0.8,
        created_at=NOW,
    )  # fmt: skip
    advice.create(item)
    advice.decide(item.id, DecisionValue.ACCEPTED, "ок", NOW, "req-d")
    repo._engine.dispose()

    counts = load_script().migrate(sqlite_url, postgres_url)

    assert counts == {
        "notifications": 1,
        "delivery_attempts": 3,
        "advice_proposals": 1,
        "advice_decisions": 1,
    }
    engine = create_engine(postgres_url)
    restored = SqlAdviceRepository(engine).get(item.id)
    assert (restored.decision.comment, restored.proposal.action) == (
        "ок",
        AdviceAction.CHECK_DELIVERY,
    )
    engine.dispose()


def test_migration_of_database_without_advice_tables_still_works(tmp_path, postgres_url):
    from notify.storage.migrate import upgrade

    sqlite_url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    upgrade(sqlite_url, "0002")  # БД предыдущей версии: таблиц советов нет

    counts = load_script().migrate(sqlite_url, postgres_url)

    assert counts == {"notifications": 0, "delivery_attempts": 0}
