"""SQL-специфика советов: ограничения БД, а не кода приложения (ADR-0008, миграция 0003)."""

import sqlite3

import pytest
from sqlalchemy.exc import IntegrityError

from notify.domain.advice import AdviceAction, AdviceProposal, DecisionValue, Evidence
from notify.storage.sql import SqlAdviceRepository
from tests.storage.helpers import NOW, make_sql_repo, to_state

ROW = (
    "a-1", "{n}", "check_delivery", "reason", "[]", 0.5, "2026-12-21T12:00:00.000000+00:00", None,
)  # fmt: skip
INSERT = (
    "INSERT INTO advice_proposals (id, notification_id, action, reason, evidence, confidence, "
    "created_at, request_correlation_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def connect(tmp_path):
    conn = sqlite3.connect(tmp_path / "notify.db")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def test_create_for_missing_notification_raises_integrity_error(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    advice = SqlAdviceRepository(repo._engine)
    ghost = AdviceProposal.create(
        "no-such-notification", AdviceAction.NO_ACTION, "r", (Evidence("status", "x"),), 0.5,
        created_at=NOW,
    )  # fmt: skip

    with pytest.raises(IntegrityError):
        advice.create(ghost)


def test_database_rejects_second_proposal_for_notification(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "failed")
    row = (ROW[0], notification_id, *ROW[2:])
    with connect(tmp_path) as conn:
        conn.execute(INSERT, row)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(INSERT, ("a-2", *row[1:]))


@pytest.mark.parametrize("confidence", [-0.01, 1.01])
def test_database_rejects_confidence_outside_range(tmp_path, confidence):
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "failed")
    row = (ROW[0], notification_id, *ROW[2:5], confidence, *ROW[6:])
    with connect(tmp_path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(INSERT, row)


def test_database_rejects_unknown_decision_value_and_second_decision(tmp_path):
    _url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "failed")
    insert = (
        "INSERT INTO advice_decisions (advice_id, decision, comment, decided_at) "
        "VALUES (?, ?, ?, ?)"
    )
    with connect(tmp_path) as conn:
        conn.execute(INSERT, (ROW[0], notification_id, *ROW[2:]))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("a-1", "maybe", "c", "t"))
        conn.execute(insert, ("a-1", "accepted", "c", "t"))
        with pytest.raises(sqlite3.IntegrityError):  # первое решение окончательно
            conn.execute(insert, ("a-1", "rejected", "c2", "t"))


def test_decision_survives_new_engine_on_same_file(tmp_path):
    url, repo = make_sql_repo(tmp_path)
    notification_id = to_state(repo, "failed")
    advice = SqlAdviceRepository(repo._engine)
    item = AdviceProposal.create(
        notification_id, AdviceAction.CHECK_DELIVERY, "r", (Evidence("status", "failed"),), 0.7,
        created_at=NOW,
    )  # fmt: skip
    advice.create(item)
    advice.decide(item.id, DecisionValue.ACCEPTED, "ок", NOW, "req-d")
    repo._engine.dispose()

    from notify.storage.sql import create_sqlite_engine

    restarted = SqlAdviceRepository(create_sqlite_engine(url))
    view = restarted.get_by_notification(notification_id)

    assert (view.proposal.id, view.decision.comment) == (item.id, "ок")
    restarted._engine.dispose()
