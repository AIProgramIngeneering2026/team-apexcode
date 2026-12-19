"""7.1: события начала и завершения Job, включая предусмотренный отказ."""

import re

from tests.api.helpers import post_notification
from tests.observability.conftest import build_stack

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def run_job(stack):
    created = post_notification(stack.client).json()
    assert stack.worker.run_once() == 1
    return created["id"]


def test_successful_job_writes_accepted_started_and_finished_events(logs):
    # Arrange
    stack = build_stack([200])

    # Act
    job_id = run_job(stack)

    # Assert
    names = [r["event"] for r in logs.records if r.get("job_id") == job_id]
    assert [n for n in names if n.startswith("job.")] == [
        "job.accepted",
        "job.started",
        "job.finished",
    ]
    finished = logs.events("job.finished")[0]
    assert finished["outcome"] == "delivered"
    assert finished["from_status"] == "sending" and finished["to_status"] == "delivered"
    assert finished["attempts"] == 1
    assert "error_code" not in finished
    assert finished["level"] == "INFO"


def test_failed_job_writes_finished_event_with_error_code(logs):
    # Arrange
    stack = build_stack([503])

    # Act
    job_id = run_job(stack)

    # Assert
    finished = logs.events("job.finished", job_id=job_id)[0]
    assert finished["outcome"] == "failed"
    assert finished["error_code"] == "receiver_error"
    assert finished["attempts"] == 3
    assert finished["level"] == "WARNING"


def test_every_job_event_has_time_level_job_id_operation_and_outcome(logs):
    # Arrange
    stack = build_stack([404])

    # Act
    job_id = run_job(stack)

    # Assert
    job_events = [r for r in logs.records if r["event"].startswith("job.")]
    assert {r["event"] for r in job_events} == {"job.accepted", "job.started", "job.finished"}
    for record in job_events:
        assert ISO_UTC.match(record["ts"]), record
        assert record["level"] in {"INFO", "WARNING"}
        assert record["job_id"] == job_id
        assert record["operation"] in {"create_job", "send_job"}
        assert record["outcome"]
    assert logs.events("job.finished")[0]["error_code"] == "rejected_by_receiver"


def test_cancel_writes_cancelled_event_and_no_send_events(logs):
    # Arrange
    stack = build_stack()
    job_id = post_notification(stack.client).json()["id"]

    # Act
    response = stack.client.post(f"/notifications/{job_id}/cancel")
    stack.worker.run_once()

    # Assert
    assert response.status_code == 200
    cancelled = logs.events("job.cancelled")[0]
    assert (cancelled["job_id"], cancelled["to_status"]) == (job_id, "cancelled")
    assert logs.events("job.started") == []


def test_idempotent_repeat_writes_replayed_event_with_same_job_id(logs):
    # Arrange
    stack = build_stack()
    first = post_notification(stack.client).json()

    # Act
    post_notification(stack.client)

    # Assert
    replayed = logs.events("job.replayed")[0]
    assert replayed["job_id"] == first["id"]
    assert len(logs.events("job.accepted")) == 1


def test_channel_crash_is_logged_as_event_with_exception_type_only(logs):
    # Arrange
    from tests.domain.fakes import FakeChannel

    boom = FakeChannel(name="boom", error=RuntimeError("secret-looking text"))
    stack = build_stack(extra_channels=[boom])
    body = {"channel": "boom", "recipient": "x", "message": "hi"}
    job_id = post_notification(stack.client, body).json()["id"]

    # Act
    stack.worker.run_once()

    # Assert
    crashed = logs.events("dispatch.channel_raised")[0]
    assert (crashed["job_id"], crashed["exc_type"], crashed["error_code"]) == (
        job_id,
        "RuntimeError",
        "internal_error",
    )
    assert logs.events("job.finished")[0]["error_code"] == "internal_error"
    assert "secret-looking" not in logs.text


def test_http_request_completed_event_has_status_duration_and_error_code(logs):
    # Arrange
    stack = build_stack()

    # Act
    stack.client.get("/notifications/not-a-uuid")

    # Assert
    event = logs.events("http.request.completed")[0]
    assert (event["method"], event["status"], event["error_code"]) == ("GET", 404, "not_found")
    assert event["path"] == "/notifications/{id}"  # шаблон, а не фактическое значение
    assert event["duration_ms"] >= 0 and event["level"] == "WARNING"
