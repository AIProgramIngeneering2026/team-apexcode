"""Миграция 0003 на БД с завершёнными Job предыдущей версии (практика 8, п. 8.4)."""

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import inspect

from notify.adapters.mock_advisor import MockAdvisor
from notify.api.app import create_app
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.domain.advice_service import AdviceService
from notify.storage.migrate import downgrade, upgrade
from notify.storage.sql import SqlAdviceRepository, SqlNotificationRepository, create_sqlite_engine
from tests.storage.helpers import db_url

FAILED_ID = "11111111-1111-4111-8111-111111111111"
DELIVERED_ID = "22222222-2222-4222-8222-222222222222"
TS = "2026-12-20T10:00:00.000000+00:00"
NEW_TABLES = {"advice_proposals", "advice_decisions"}


def seed_previous_version(path: Path) -> None:
    """Завершённые Job схемы 0002 (то, что было в БД до обновления)."""
    with sqlite3.connect(path) as conn:
        insert = (
            "INSERT INTO notifications (id, channel, recipient, message, status, failure_reason, "
            "failure_detail, idempotency_key, request_hash, created_at, updated_at, "
            "request_correlation_id) VALUES (?, 'webhook', ?, 'hello', ?, ?, ?, ?, 'h', ?, ?, 'r')"
        )
        conn.execute(
            insert,
            (FAILED_ID, "https://example.org/hook?token=SECRET", "failed", "timeout",
             "No response within 5 s on 3 attempts", "k-1", TS, TS),
        )  # fmt: skip
        conn.execute(insert, (DELIVERED_ID, "https://example.org/ok", "delivered", None, None,
                              "k-2", TS, TS))  # fmt: skip
        attempt = (
            "INSERT INTO delivery_attempts (notification_id, number, started_at, duration_ms, "
            "ok, status_code, reason) VALUES (?, ?, ?, ?, ?, ?, ?)"
        )
        for number in (1, 2, 3):
            conn.execute(attempt, (FAILED_ID, number, TS, 5000, 0, None, "timeout"))
        conn.execute(attempt, (DELIVERED_ID, 1, TS, 12, 1, 200, None))


def dump(path: Path) -> dict[str, list]:
    with sqlite3.connect(path) as conn:
        return {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in ("notifications", "delivery_attempts")
        }


def start(url: str):
    """Приложение с советами поверх файла БД (как после запуска сервиса)."""
    engine = create_sqlite_engine(url)
    repo = SqlNotificationRepository(engine)
    advice = AdviceService(repo, SqlAdviceRepository(engine), MockAdvisor(), timeout=2.0)
    app = create_app(repo, Registry([LogChannel()]), advice=advice)
    return TestClient(app, raise_server_exceptions=False), engine


def old_client_view(client) -> dict:
    """Всё, что читает клиент предыдущей версии."""
    return {
        "failed": client.get(f"/notifications/{FAILED_ID}").json(),
        "delivered": client.get(f"/notifications/{DELIVERED_ID}").json(),
        "list": client.get("/notifications").json(),
    }


def test_old_client_result_is_same_after_migration_advice_decision_and_restart(tmp_path):
    # Arrange: БД предыдущей версии с завершёнными Job и ответ старого клиента до обновления
    url, path = db_url(tmp_path), tmp_path / "notify.db"
    upgrade(url, "0002")
    seed_previous_version(path)
    rows_before = dump(path)
    client, engine = start(url)
    before = old_client_view(client)
    engine.dispose()
    assert before["failed"]["status"] == "failed"
    assert len(before["failed"]["attempts"]) == 3

    # Act 1: миграция на новую схему
    upgrade(url)
    client, engine = start(url)

    # Assert 1: старый клиент читает прежний результат, рекомендации у задания ещё нет
    assert old_client_view(client) == before
    missing = client.get(f"/notifications/{FAILED_ID}/advice")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "advice_not_found")

    # Act 2: получить предложение и записать решение
    advice = client.post(f"/notifications/{FAILED_ID}/advice")
    decision = client.post(
        f"/advice/{advice.json()['id']}/decision",
        json={"decision": "accepted", "comment": "Сверю с журналом провайдера"},
    )
    assert (advice.status_code, advice.json()["action"]) == (201, "check_delivery")
    assert decision.status_code == 201
    engine.dispose()

    # Act 3: перезапуск (новый движок, репозитории и приложение на том же файле)
    client, engine = start(url)
    restored = client.get(f"/notifications/{FAILED_ID}/advice")

    # Assert 2: видны и предложение, и решение; результат для старого клиента прежний
    body = restored.json()
    assert restored.status_code == 200
    assert body["id"] == advice.json()["id"]
    assert body["evidence"] == [{"field": "failure_reason", "value": "timeout"}]
    assert body["status"] == "accepted"
    assert body["decision"]["comment"] == "Сверю с журналом провайдера"
    assert body["decision"]["decided_at"] == decision.json()["decision"]["decided_at"]
    assert old_client_view(client) == before
    assert dump(path) == rows_before  # исходные строки не тронуты ни анализом, ни решением
    engine.dispose()


def test_upgrade_to_head_adds_advice_tables_with_constraints(tmp_path):
    upgrade(db_url(tmp_path))
    engine = create_sqlite_engine(db_url(tmp_path))
    inspector = inspect(engine)

    assert NEW_TABLES <= set(inspector.get_table_names())
    constraints = inspector.get_unique_constraints("advice_proposals")
    unique = {item["name"]: item["column_names"] for item in constraints}
    assert unique == {"uq_advice_notification": ["notification_id"]}
    primary_key = inspector.get_pk_constraint("advice_decisions")
    assert primary_key["constrained_columns"] == ["advice_id"]
    foreign = {
        (fk["referred_table"], tuple(fk["constrained_columns"]))
        for table in NEW_TABLES
        for fk in inspector.get_foreign_keys(table)
    }
    assert foreign == {
        ("notifications", ("notification_id",)),
        ("advice_proposals", ("advice_id",)),
    }
    engine.dispose()


def test_downgrade_to_0002_removes_only_advice_tables_and_keeps_data(tmp_path):
    url, path = db_url(tmp_path), tmp_path / "notify.db"
    upgrade(url, "0002")
    seed_previous_version(path)
    rows_before = dump(path)
    upgrade(url)

    downgrade(url, "0002")

    with sqlite3.connect(path) as conn:
        tables = {
            name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert not NEW_TABLES & tables
    assert {"notifications", "delivery_attempts"} <= tables
    assert dump(path) == rows_before


def test_upgrade_twice_keeps_advice_tables(tmp_path):
    url = db_url(tmp_path)

    upgrade(url)
    upgrade(url)

    with sqlite3.connect(tmp_path / "notify.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM advice_proposals").fetchone()[0] == 0
