"""Миграции: чистая БД поднимается, откат работает, схему создают только они.

Схема проверяется через stdlib `sqlite3` (PRAGMA), независимо от SQLAlchemy.
"""

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError

import notify
from notify.storage.migrate import downgrade, upgrade
from notify.storage.sql import SqlNotificationRepository, create_sqlite_engine
from tests.storage.helpers import db_url


def table_names(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {name for (name,) in rows}


def columns(path: Path, table: str) -> dict[str, tuple[str, bool]]:
    """Имя колонки → (тип, NOT NULL)."""
    with sqlite3.connect(path) as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1]: (row[2].upper(), bool(row[3])) for row in rows}


def test_upgrade_creates_tables_on_empty_database(tmp_path):
    path = tmp_path / "notify.db"
    upgrade(db_url(tmp_path))
    assert table_names(path) == {
        "alembic_version",
        "notifications",
        "delivery_attempts",
        "advice_proposals",
        "advice_decisions",
    }

    notifications = columns(path, "notifications")
    assert set(notifications) == {
        "id",
        "channel",
        "recipient",
        "message",
        "status",
        "failure_reason",
        "failure_detail",
        "idempotency_key",
        "request_hash",
        "created_at",
        "updated_at",
        "request_correlation_id",
    }
    assert notifications["idempotency_key"][1] is True  # NOT NULL
    assert notifications["failure_reason"][1] is False  # NULL допустим
    assert notifications["request_correlation_id"][1] is False  # у старых записей NULL

    attempts = columns(path, "delivery_attempts")
    assert set(attempts) == {
        "id",
        "notification_id",
        "number",
        "started_at",
        "duration_ms",
        "ok",
        "status_code",
        "reason",
    }


def test_upgrade_creates_unique_key_index_and_foreign_key(tmp_path):
    upgrade(db_url(tmp_path))
    with sqlite3.connect(tmp_path / "notify.db") as conn:
        indexes = conn.execute("PRAGMA index_list('notifications')").fetchall()
        by_columns = {}
        for index in indexes:
            name, unique = index[1], bool(index[2])
            cols = tuple(row[2] for row in conn.execute(f"PRAGMA index_info('{name}')"))
            by_columns[cols] = unique
        foreign_keys = conn.execute("PRAGMA foreign_key_list('delivery_attempts')").fetchall()

    assert by_columns[("idempotency_key",)] is True  # UNIQUE в БД, а не в коде приложения
    assert ("status", "created_at") in by_columns  # индекс очереди воркера
    assert [(row[2], row[3], row[4]) for row in foreign_keys] == [
        ("notifications", "notification_id", "id")
    ]


def test_database_rejects_duplicate_idempotency_key(tmp_path):
    upgrade(db_url(tmp_path))
    row = ("log", "r", "m", "accepted", None, None, "same-key", "h", "t", "t")
    sql = (
        "INSERT INTO notifications (id, channel, recipient, message, status, failure_reason, "
        "failure_detail, idempotency_key, request_hash, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    with sqlite3.connect(tmp_path / "notify.db") as conn:
        conn.execute(sql, ("id-1", *row))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, ("id-2", *row))


def test_downgrade_removes_tables(tmp_path):
    url = db_url(tmp_path)
    upgrade(url)
    downgrade(url)
    assert table_names(tmp_path / "notify.db") == {"alembic_version"}


def test_upgrade_is_idempotent(tmp_path):
    url = db_url(tmp_path)
    upgrade(url)
    upgrade(url)
    assert table_names(tmp_path / "notify.db") == {
        "alembic_version",
        "notifications",
        "delivery_attempts",
        "advice_proposals",
        "advice_decisions",
    }


def test_app_does_not_create_tables_by_itself(tmp_path):
    """Без миграций запрос падает, а таблицы не появляются; в коде нет создания схемы."""
    repo = SqlNotificationRepository(create_sqlite_engine(db_url(tmp_path)))
    with pytest.raises(SQLAlchemyError):
        repo.get("any-id")
    assert table_names(tmp_path / "notify.db") == set()

    sources = Path(notify.__file__).parent.rglob("*.py")
    assert [p.name for p in sources if "create_all" in p.read_text(encoding="utf-8")] == []


def test_upgrade_from_0001_keeps_old_rows_with_null_request_correlation_id(tmp_path):
    url = db_url(tmp_path)
    upgrade(url, "0001")
    with sqlite3.connect(tmp_path / "notify.db") as conn:
        conn.execute(
            "INSERT INTO notifications (id, channel, recipient, message, status, "
            "idempotency_key, request_hash, created_at, updated_at) "
            "VALUES ('old-1', 'log', 'r', 'm', 'accepted', 'k', 'h', "
            "'2026-11-24T00:00:00.000000+00:00', '2026-11-24T00:00:00.000000+00:00')"
        )
    upgrade(url)

    repo = SqlNotificationRepository(create_sqlite_engine(url))
    old = repo.get("old-1")
    assert old is not None and old.request_correlation_id is None
    repo._engine.dispose()


def test_downgrade_to_0001_removes_request_correlation_id_and_keeps_data(tmp_path):
    url = db_url(tmp_path)
    upgrade(url)
    with sqlite3.connect(tmp_path / "notify.db") as conn:
        conn.execute(
            "INSERT INTO notifications (id, channel, recipient, message, status, "
            "idempotency_key, request_hash, created_at, updated_at, request_correlation_id) "
            "VALUES ('n-1', 'log', 'r', 'm', 'accepted', 'k', 'h', 't', 't', 'req-1')"
        )
    downgrade(url, "0001")

    assert "request_correlation_id" not in columns(tmp_path / "notify.db", "notifications")
    with sqlite3.connect(tmp_path / "notify.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 1
        indexes = conn.execute("PRAGMA index_list('notifications')").fetchall()
    assert any(row[2] for row in indexes)  # UNIQUE по ключу идемпотентности сохранился
