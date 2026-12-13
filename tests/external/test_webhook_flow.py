"""Сквозные проверки API → SQLite → Worker → HTTP-адаптер → результат."""

import json
import time
import uuid

import pytest

pytestmark = pytest.mark.external


def create(client, receiver):
    response = client.post(
        "/notifications",
        json={"channel": "webhook", "recipient": receiver.url, "message": "hello"},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def detail(client, notification_id):
    response = client.get(f"/notifications/{notification_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_success_delivers_and_receiver_sees_contract(client, receiver, worker):
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "delivered"
    assert result["failure_reason"] is None
    assert len(result["attempts"]) == 1
    request = receiver.requests[0]
    assert request["method"] == "POST"
    assert request["headers"]["Content-Type"] == "application/json"
    assert request["headers"]["X-Notification-Id"] == notification_id
    assert json.loads(request["body"]) == {"notification_id": notification_id, "message": "hello"}


def test_wrong_ack_headers_fail_bad_response(client, receiver, worker, registry):
    for _ in range(3):
        receiver.enqueue(headers={"X-Notification-Id": "someone-else"})
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "bad_response"


def test_200_with_accepted_false_fails_bad_response(client, receiver, worker):
    for _ in range(3):
        receiver.enqueue(body=json.dumps({"accepted": False}))
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "bad_response"
    assert result["attempts"][-1]["outcome"] == "failure"


def test_timeout_fails_within_deadline(client, receiver, worker):
    for _ in range(3):
        receiver.enqueue(delay=0.5)
    notification_id = create(client, receiver)
    started = time.monotonic()
    worker.run_once()
    elapsed = time.monotonic() - started
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "timeout"
    assert elapsed < 2.0


def test_503_then_200_delivers_two_attempts_but_one_unique_message(client, receiver, worker):
    receiver.enqueue(status=503)
    receiver.enqueue(status=200)
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "delivered"
    assert len(result["attempts"]) == 2
    assert len(receiver.requests) == 2
    assert len(receiver.unique_notification_ids) == 1
    assert receiver.duplicate_requests == 1
    assert len(receiver.accepted_messages) == 1


def test_404_is_not_retried(client, receiver, worker):
    receiver.enqueue(status=404)
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "rejected_by_receiver"
    assert len(result["attempts"]) == 1
    assert len(receiver.requests) == 1


@pytest.mark.parametrize("scenario", ["disconnect", "garbage"])
def test_transport_corruption_is_bad_response(client, receiver, worker, scenario):
    for _ in range(3):
        receiver.enqueue(**{scenario: True})
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "bad_response"
    assert len(result["attempts"]) == 3


def test_302_is_rejected_without_retry(client, receiver, worker):
    receiver.enqueue(status=302)
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "rejected_by_receiver"
    assert len(result["attempts"]) == 1


def test_response_larger_than_64_kib_is_bad_response(client, receiver, worker):
    for _ in range(3):
        receiver.enqueue(body=b"x" * 65537)
    notification_id = create(client, receiver)
    worker.run_once()
    result = detail(client, notification_id)
    assert result["status"] == "failed"
    assert result["failure_reason"] == "bad_response"
    assert len(result["attempts"]) == 3
