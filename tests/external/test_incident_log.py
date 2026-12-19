"""7.6: разбор отказа внешней зависимости по журналу (docs/incident-analysis.md).

Запуск с выводом безопасного фрагмента журнала:
    pytest tests/external/test_incident_log.py --no-cov -s
"""

import json
import uuid

import pytest

from notify.domain.notification import NotificationStatus

pytestmark = pytest.mark.external

REQUEST_ID = "req-incident-create"
GET_ID = "req-incident-get"
TOKEN = "SECRET-INCIDENT-TOKEN"


def reproduce(client, receiver, worker):
    """Создать Job на медленный получатель, обработать её воркером и запросить состояние."""
    for _ in range(3):
        receiver.enqueue(delay=0.6)  # дольше таймаута попытки (0,3 с в фикстуре `sender`)
    created = client.post(
        "/notifications",
        json={
            "channel": "webhook",
            "recipient": f"{receiver.url}?token={TOKEN}",
            "message": "hello",
        },
        headers={"Idempotency-Key": str(uuid.uuid4()), "X-Correlation-ID": REQUEST_ID},
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    worker.run_once()
    state = client.get(f"/notifications/{job_id}", headers={"X-Correlation-ID": GET_ID})
    assert state.status_code == 200, state.text
    return job_id, state.json()


def one_job_fragment(logs, job_id):
    """Записи одной Job: по `job_id` и по ID обоих HTTP-запросов, в порядке записи."""
    return [
        rec
        for rec in logs.records
        if rec.get("job_id") == job_id or rec.get("correlation_id") in (REQUEST_ID, GET_ID)
    ]


def test_timeout_of_receiver_is_visible_in_log_of_one_job(client, receiver, worker, logs, capsys):
    # Act
    job_id, state = reproduce(client, receiver, worker)
    fragment = one_job_fragment(logs, job_id)

    # Assert: исход Job и его причина подтверждены журналом
    assert state["status"] == NotificationStatus.FAILED
    assert state["failure_reason"] == "timeout"
    names = [rec["event"] for rec in fragment]
    assert names == [
        "job.accepted",
        "http.request.completed",  # POST /notifications
        "job.started",
        "job.finished",
        "http.request.completed",  # GET /notifications/{id}
    ]
    finished = logs.events("job.finished")[0]
    assert (finished["outcome"], finished["error_code"], finished["attempts"]) == (
        "failed",
        "timeout",
        3,
    )
    assert finished["request_correlation_id"] == REQUEST_ID

    # безопасность: ни токена из адреса, ни текста сообщения в журнале нет
    assert "SECRET" not in logs.text and "hello" not in logs.text

    with capsys.disabled():
        print("\n--- безопасный фрагмент журнала одной Job ---")
        for rec in fragment:
            print(json.dumps(rec, ensure_ascii=False))


def test_timeout_does_not_prove_that_the_receiver_did_not_process_the_message(
    client, receiver, worker, logs
):
    # Act
    job_id, state = reproduce(client, receiver, worker)

    # Assert: журнал Notify говорит «таймаут, 3 попытки, failed» ...
    assert state["status"] == NotificationStatus.FAILED
    assert state["failure_reason"] == "timeout"
    # ... но получатель принял сообщение (проверка на его стороне, а не по журналу Notify):
    assert receiver.unique_notification_ids == {job_id}
    assert len(receiver.accepted_messages) == 1
    assert receiver.duplicate_requests == 2  # повторы той же Job, получатель их отсекает
    # в журнале Notify нет данных о том, что произошло у получателя после таймаута
    assert all("accepted" not in rec for rec in logs.records)
