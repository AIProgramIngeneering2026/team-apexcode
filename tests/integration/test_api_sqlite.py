"""HTTP API поверх SQL-репозитория и SQLite, созданной миграциями."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from notify.storage.sql import SqlNotificationRepository
from tests.api.helpers import assert_error, valid_body


def post(client, key="integration-key", body=None):
    return client.post(
        "/notifications",
        json=valid_body() if body is None else body,
        headers={"Idempotency-Key": key},
    )


def test_create_worker_and_get_persists_success(client, worker):
    created = post(client)
    assert created.status_code == 201
    notification_id = created.json()["id"]
    assert client.get(f"/notifications/{notification_id}").json()["attempts"] == []

    assert worker.run_once() == 1
    result = client.get(f"/notifications/{notification_id}").json()
    assert result["status"] == "delivered"
    assert len(result["attempts"]) == 1
    assert result["attempts"][0]["outcome"] == "success"
    assert result["attempts"][0]["status_code"] == 200


def test_sender_failure_persists_three_attempts(client, worker, sender):
    sender._outcomes = (503,)
    created = post(client).json()
    assert worker.run_once() == 1
    result = client.get(f"/notifications/{created['id']}").json()
    assert result["status"] == "failed"
    assert result["failure_reason"] == "receiver_error"
    assert len(result["attempts"]) == 3


def test_idempotency_replay_conflict_and_replay_after_delivery(client, worker, sender, sql_repo):
    first = post(client, "same-key")
    replay = post(client, "same-key")
    assert first.status_code == 201 and replay.status_code == 200
    assert first.json()["id"] == replay.json()["id"]
    assert sql_repo.list(None, 200, 0)[1] == 1

    conflict = post(client, "same-key", valid_body(message="different"))
    assert_error(conflict, 409, "idempotency_key_conflict")
    assert sql_repo.list(None, 200, 0)[1] == 1

    assert worker.run_once() == 1
    after_delivery = post(client, "same-key")
    assert after_delivery.status_code == 200
    assert after_delivery.json()["status"] == "delivered"
    assert len(sender.calls) == 1


def test_parallel_idempotent_requests_create_one_row(client, sql_repo):
    def create(_):
        return post(client, "parallel-key")

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(create, range(2)))
    assert {response.status_code for response in responses} == {200, 201}
    assert len({response.json()["id"] for response in responses}) == 1
    assert sql_repo.list(None, 200, 0)[1] == 1


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status", "code"),
    [
        ("post", "/notifications", {"content": "{"}, 400, "bad_request"),
        ("post", "/notifications", {"json": valid_body()}, 400, "missing_idempotency_key"),
        ("get", "/notifications/not-a-uuid", {}, 404, "not_found"),
        (
            "post",
            "/notifications",
            {"json": valid_body(channel="fax"), "headers": {"Idempotency-Key": "bad-channel"}},
            422,
            "unknown_channel",
        ),
        (
            "post",
            "/notifications",
            {"json": valid_body(message=""), "headers": {"Idempotency-Key": "bad-params"}},
            422,
            "invalid_params",
        ),
        (
            "post",
            "/notifications",
            {"content": "x" * (64 * 1024 + 1), "headers": {"Idempotency-Key": "large"}},
            413,
            "payload_too_large",
        ),
    ],
)
def test_api_errors_have_unified_shape_and_do_not_persist(
    client, sql_repo, method, path, kwargs, status, code
):
    response = getattr(client, method)(path, **kwargs)
    assert_error(response, status, code)
    assert sql_repo.list(None, 200, 0)[1] == 0


def test_cancel_prevents_worker_delivery(client, worker, sender):
    created = post(client).json()
    cancelled = client.post(f"/notifications/{created['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert worker.run_once() == 0
    assert sender.calls == []


def test_cancel_from_sending_and_repeated_cancel_return_conflict(client, sql_repo):
    created = post(client, "cancel-sending").json()
    assert sql_repo.claim(created["id"]) is not None
    response = client.post(f"/notifications/{created['id']}/cancel")
    assert_error(response, 409, "invalid_transition")
    assert sql_repo.get(created["id"]).status.value == "sending"

    accepted = post(client, "cancel-twice").json()
    assert client.post(f"/notifications/{accepted['id']}/cancel").status_code == 200
    repeated = client.post(f"/notifications/{accepted['id']}/cancel")
    assert_error(repeated, 409, "invalid_transition")


def test_sql_listing_filters_and_paginates_newest_first(client):
    first = post(client, "page-1").json()
    second = post(
        client,
        "page-2",
        valid_body(channel="log", recipient="ops", message="hello"),
    ).json()
    page = client.get("/notifications", params={"limit": 1, "offset": 0}).json()
    assert page["total"] == 2
    assert len(page["items"]) == 1
    assert page["items"][0]["id"] == second["id"]
    filtered = client.get("/notifications", params={"status": "accepted"}).json()
    assert filtered["total"] == 2
    assert first["id"] in {item["id"] for item in filtered["items"]}


def test_health_checks_real_database(client, sql_repo, monkeypatch):
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    monkeypatch.setattr(sql_repo, "ping", lambda: False)
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 503


def test_fresh_database_is_migrated_before_app_use(tmp_path):
    from notify.api.app import create_app
    from notify.channels.log import LogChannel
    from notify.channels.registry import Registry
    from notify.storage.migrate import upgrade
    from notify.storage.sql import create_sqlite_engine

    url = f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}"
    upgrade(url)
    repo = SqlNotificationRepository(create_sqlite_engine(url))
    with TestClient(create_app(repo, Registry([LogChannel()]))) as test_client:
        created = post(test_client, "fresh-db", valid_body(channel="log"))
        assert created.status_code == 201
        assert test_client.get(f"/notifications/{created.json()['id']}").status_code == 200
    repo._engine.dispose()


def test_database_without_migrations_fails_without_creating_schema(tmp_path):
    from sqlalchemy import inspect

    from notify.api.app import create_app
    from notify.channels.log import LogChannel
    from notify.channels.registry import Registry
    from notify.storage.sql import SqlNotificationRepository, create_sqlite_engine

    engine = create_sqlite_engine(f"sqlite:///{(tmp_path / 'unmigrated.db').as_posix()}")
    repo = SqlNotificationRepository(engine)
    app = create_app(repo, Registry([LogChannel()]))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = post(test_client, "no-migration", valid_body(channel="log"))
    assert_error(response, 500, "internal_error")
    assert inspect(engine).get_table_names() == []
    engine.dispose()
