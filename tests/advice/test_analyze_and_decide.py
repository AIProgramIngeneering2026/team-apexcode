"""Main advice flow and precondition/decision validation scenarios."""
import uuid

import pytest

from tests.advice.conftest import finish_job
from tests.advice.helpers import analyze, assert_error, decide


def test_delivered_job_advice_rejected_and_get_returns_final_state(stack):
    nid = finish_job(stack, "delivered")
    created = analyze(stack.client, nid)
    assert created.status_code == 201
    assert created.json()["action"] == "no_action"
    aid = created.json()["id"]
    calls = stack.advisor.calls
    replay = analyze(stack.client, nid)
    assert replay.status_code == 200 and replay.json()["id"] == aid
    assert stack.advisor.calls == calls
    saved = decide(stack.client, aid, "rejected", "Проверено вручную")
    assert saved.status_code == 201
    fetched = stack.client.get(f"/notifications/{nid}/advice").json()
    assert fetched["status"] == "rejected"
    assert fetched["decision"]["decision"] == "rejected"


@pytest.mark.parametrize("outcome", ["failed", "timeout"])
def test_failed_job_advice_accepted_and_get_returns_final_state(stack, outcome):
    nid = finish_job(stack, outcome)
    created = analyze(stack.client, nid)
    assert created.status_code == 201
    assert created.json()["action"] in {"check_delivery", "contact_receiver_owner"}
    saved = decide(stack.client, created.json()["id"], "accepted", "Сверю доставку")
    assert saved.status_code == 201
    fetched = stack.client.get(f"/notifications/{nid}/advice").json()
    assert fetched["status"] == "accepted"
    assert fetched["decision"]["decision"] == "accepted"


def test_analyze_unfinished_cancelled_and_unknown_jobs_does_not_call_advisor(stack):
    body = {"channel": "webhook", "recipient": "https://e.test", "message": "x"}
    accepted = stack.client.post(
        "/notifications", json=body, headers={"Idempotency-Key": "pre-accepted"}
    ).json()["id"]
    sending = stack.client.post(
        "/notifications", json=body, headers={"Idempotency-Key": "pre-sending"}
    ).json()["id"]
    claimed = stack.repo.claim(sending)
    assert claimed is not None
    cancelled_response = stack.client.post(
        "/notifications", json=body, headers={"Idempotency-Key": "pre-cancel"}
    )
    cancelled = cancelled_response.json()["id"]
    stack.client.post(f"/notifications/{cancelled}/cancel")
    assert_error(analyze(stack.client, accepted), 409, "notification_not_finished")
    assert_error(analyze(stack.client, sending), 409, "notification_not_finished")
    assert_error(analyze(stack.client, cancelled), 409, "notification_not_analyzable")
    assert_error(analyze(stack.client, str(uuid.uuid4())), 404, "not_found")
    assert_error(analyze(stack.client, "not-a-uuid"), 404, "not_found")
    assert stack.advisor.calls == 0
    assert stack.advice_repo.get_by_notification(accepted) is None
    assert stack.advice_repo.get_by_notification(sending) is None
    assert stack.advice_repo.get_by_notification(cancelled) is None


def test_decision_replay_preserves_decided_at_after_clock_moves_and_strips_comment(stack):
    nid = finish_job(stack)
    aid = analyze(stack.client, nid).json()["id"]
    first = decide(stack.client, aid, "accepted", "  Сверю журнал  ")
    stack.clock.advance(30)
    replay = decide(stack.client, aid, "accepted", "Сверю журнал")
    assert first.status_code == 201 and replay.status_code == 200
    assert replay.json()["decision"] == first.json()["decision"]
    assert replay.json()["decision"]["comment"] == "Сверю журнал"


@pytest.mark.parametrize("decision,comment", [("rejected", "другой"), ("accepted", "другой")])
def test_decision_conflict_does_not_change_saved_decision(stack, decision, comment):
    nid = finish_job(stack)
    aid = analyze(stack.client, nid).json()["id"]
    decide(stack.client, aid, "accepted", "Первый")
    assert_error(decide(stack.client, aid, decision, comment), 409, "decision_conflict")
    saved = stack.client.get(f"/notifications/{nid}/advice").json()
    assert saved["decision"]["comment"] == "Первый"


@pytest.mark.parametrize("body,expected", [
    ({"decision":"accepted","comment":""}, 422),
    ({"decision":"accepted","comment":"   "}, 422),
    ({"decision":"accepted","comment":"x"*1001}, 422),
    ({"decision":"maybe","comment":"ok"}, 422),
    ({"decision":"accepted","comment":"ok","extra":1}, 422),
])
def test_invalid_decision_payload_is_rejected_without_record(stack, body, expected):
    nid = finish_job(stack)
    aid = analyze(stack.client, nid).json()["id"]
    response = stack.client.post(f"/advice/{aid}/decision", json=body)
    assert response.status_code == expected
    assert stack.client.get(f"/notifications/{nid}/advice").json()["decision"] is None


def test_unknown_and_malformed_advice_ids_have_same_not_found(stack):
    nid = finish_job(stack)
    aid = analyze(stack.client, nid).json()["id"]
    for value in (str(uuid.uuid4()), "not-a-uuid"):
        assert_error(decide(stack.client, value, "accepted", "ok"), 404, "advice_not_found")
    invalid_json = stack.client.post(
        "/advice/not-a-uuid/decision",
        content=b"not-json",
        headers={"Content-Type": "application/json"},
    )
    assert invalid_json.status_code == 400
    assert stack.client.get(f"/notifications/{nid}/advice").json()["decision"] is None
