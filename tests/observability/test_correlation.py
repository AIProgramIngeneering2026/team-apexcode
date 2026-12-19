"""7.2: у каждого запроса свой correlation ID, события одной Job связываются по `job_id`."""

import uuid

from tests.api.helpers import post_notification
from tests.observability.conftest import build_stack
from tests.storage.helpers import make_sql_repo


def test_requests_get_distinct_correlation_ids_and_events_are_linked_by_job_id(logs):
    # Arrange
    stack = build_stack([200])

    # Act
    created = post_notification(stack.client, headers={"X-Correlation-ID": "req-create"})
    stack.worker.run_once()
    got = stack.client.get(
        f"/notifications/{created.json()['id']}", headers={"X-Correlation-ID": "req-get"}
    )

    # Assert: запросы различимы
    job_id = created.json()["id"]
    assert created.headers["X-Correlation-ID"] == "req-create"
    assert got.headers["X-Correlation-ID"] == "req-get"

    # события фонового выполнения: ID запроса создания и job_id
    for name in ("job.started", "job.finished"):
        event = logs.events(name)[0]
        assert event["job_id"] == job_id
        assert event["request_correlation_id"] == "req-create"
        assert event["correlation_id"] == "req-create"

    # запись создания: тот же ID запроса и job_id
    accepted = logs.events("job.accepted")[0]
    assert (accepted["job_id"], accepted["correlation_id"]) == (job_id, "req-create")

    # последующий запрос состояния: свой correlation ID, тот же job_id
    get_event = logs.events("http.request.completed", correlation_id="req-get")[0]
    assert get_event["job_id"] == job_id
    assert get_event["path"] == "/notifications/{id}"
    create_event = logs.events("http.request.completed", correlation_id="req-create")[0]
    assert create_event["job_id"] == job_id

    # по job_id собираются записи трёх разных контекстов
    linked = {r["correlation_id"] for r in logs.records if r.get("job_id") == job_id}
    assert linked == {"req-create", "req-get"}


def test_webhook_receives_request_correlation_id_of_the_create_request(logs):
    # Arrange
    stack = build_stack([200])

    # Act
    post_notification(stack.client, headers={"X-Correlation-ID": "req-create"})
    stack.worker.run_once()

    # Assert
    assert stack.sender.calls[0]["headers"]["X-Correlation-ID"] == "req-create"


def test_requests_without_header_get_different_generated_ids(logs):
    # Arrange
    stack = build_stack()

    # Act
    first = stack.client.get("/channels")
    second = stack.client.get("/channels")

    # Assert
    ids = {first.headers["X-Correlation-ID"], second.headers["X-Correlation-ID"]}
    assert len(ids) == 2
    assert {e["correlation_id"] for e in logs.events("http.request.completed")} == ids


def test_error_response_correlation_id_matches_log_record(logs):
    # Arrange
    stack = build_stack()

    # Act
    response = stack.client.post("/notifications", json={})  # нет Idempotency-Key

    # Assert
    cid = response.json()["error"]["correlation_id"]
    event = logs.events("http.request.completed", correlation_id=cid)[0]
    assert (event["status"], event["error_code"]) == (400, "missing_idempotency_key")


def test_correlation_survives_restart_through_database(tmp_path, logs):
    # Arrange: запрос создания обработан одним экземпляром, воркер запущен другим
    url, repo = make_sql_repo(tmp_path)
    first = build_stack(repo=repo)
    key = str(uuid.uuid4())
    created = post_notification(first.client, key=key, headers={"X-Correlation-ID": "req-db"})
    repo._engine.dispose()
    _url, repo2 = make_sql_repo(tmp_path)  # «перезапуск»: новый движок, схема уже мигрирована
    second = build_stack([200], repo=repo2)

    # Act
    second.worker.run_once()

    # Assert
    assert repo2.get(created.json()["id"]).request_correlation_id == "req-db"
    finished = logs.events("job.finished")[0]
    assert finished["request_correlation_id"] == "req-db"
    assert second.sender.calls[0]["headers"]["X-Correlation-ID"] == "req-db"
    repo2._engine.dispose()


def test_job_without_stored_correlation_id_gets_generated_one_for_processing(logs):
    # Arrange: запись, созданная до миграции 0002 (ID запроса не сохранён)
    from notify.domain.notification import Notification

    stack = build_stack([200])
    stack.repo.create(Notification.create("log", "ops", "hi"), "old-key", "h")

    # Act
    stack.worker.run_once()

    # Assert
    started = logs.events("job.started")[0]
    assert started["request_correlation_id"] and started["correlation_id"]
