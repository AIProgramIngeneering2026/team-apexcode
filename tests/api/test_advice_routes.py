"""HTTP API советов (ADR-0008): формы ответов, коды, неизменность Job.

Полный набор сценариев 8.5 (гонки, отказы, повторы) ведёт `tests/advice/`.
"""

import pytest
from fastapi.testclient import TestClient

from notify.api.app import create_app
from notify.domain.dispatcher import Dispatcher
from notify.worker import Worker
from tests.api.helpers import assert_error, post_notification, valid_body

COMMENT = "Сверю с журналом провайдера"


def finish(client, repo, registry, sender, outcomes=(503,), key="job-key"):
    sender._outcomes = tuple(outcomes)
    created = post_notification(client, valid_body(), key=key).json()
    Worker(repo, Dispatcher(registry), poll_interval=0.01).run_once()
    return created["id"]


def analyze(client, notification_id, **kwargs):
    return client.post(f"/notifications/{notification_id}/advice", **kwargs)


def decide(client, advice_id, decision="accepted", comment=COMMENT):
    return client.post(
        f"/advice/{advice_id}/decision", json={"decision": decision, "comment": comment}
    )


def test_analyze_failed_job_returns_201_with_pending_advice(client, repo, registry, sender):
    notification_id = finish(client, repo, registry, sender)

    response = analyze(client, notification_id)

    body = response.json()
    assert response.status_code == 201, response.text
    assert set(body) == {
        "id", "notification_id", "action", "reason", "evidence", "confidence", "status",
        "created_at", "decision",
    }  # fmt: skip
    assert body["notification_id"] == notification_id
    assert body["status"] == "pending_decision" and body["decision"] is None
    assert body["action"] == "contact_receiver_owner"
    assert body["evidence"] == [{"field": "failure_reason", "value": "receiver_error"}]
    assert response.headers["X-Correlation-ID"]


def test_analyze_delivered_job_returns_no_action(client, repo, registry, sender):
    notification_id = finish(client, repo, registry, sender, outcomes=(200,))

    response = analyze(client, notification_id)

    assert response.status_code == 201
    assert response.json()["action"] == "no_action"


def test_analyze_repeat_returns_200_same_proposal_and_one_advisor_call(
    client, repo, registry, sender, advisor
):
    notification_id = finish(client, repo, registry, sender)

    first = analyze(client, notification_id)
    second = analyze(client, notification_id)

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json() == first.json()
    assert advisor.calls == 1


def test_get_advice_before_analysis_is_404_advice_not_found(client, repo, registry, sender):
    notification_id = finish(client, repo, registry, sender)

    response = client.get(f"/notifications/{notification_id}/advice")

    error = assert_error(response, 404, "advice_not_found")
    assert error["details"] == {"notification_id": notification_id}


def test_get_advice_of_unknown_notification_is_404_not_found(client):
    assert_error(client.get("/notifications/not-a-uuid/advice"), 404, "not_found")


def test_get_advice_after_decision_shows_proposal_and_decision(client, repo, registry, sender):
    notification_id = finish(client, repo, registry, sender)
    advice_id = analyze(client, notification_id).json()["id"]
    decide(client, advice_id)

    body = client.get(f"/notifications/{notification_id}/advice").json()

    assert body["status"] == "accepted"
    assert body["decision"]["comment"] == COMMENT
    assert body["decision"]["decided_at"]


def test_analyze_unfinished_job_is_409_not_finished_and_advisor_not_called(client, advisor):
    notification_id = post_notification(client).json()["id"]

    response = analyze(client, notification_id)

    error = assert_error(response, 409, "notification_not_finished")
    assert error["details"] == {"notification_id": notification_id, "current_status": "accepted"}
    assert advisor.calls == 0


def test_analyze_cancelled_job_is_409_not_analyzable(client, advisor):
    notification_id = post_notification(client).json()["id"]
    client.post(f"/notifications/{notification_id}/cancel")

    assert_error(analyze(client, notification_id), 409, "notification_not_analyzable")
    assert advisor.calls == 0


@pytest.mark.parametrize("notification_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid"])
def test_analyze_unknown_job_is_404_not_found_and_advisor_not_called(
    client, advisor, notification_id
):
    assert_error(analyze(client, notification_id), 404, "not_found")
    assert advisor.calls == 0


def test_decide_201_then_repeat_200_then_other_choice_409(client, repo, registry, sender):
    advice_id = analyze(client, finish(client, repo, registry, sender)).json()["id"]

    first = decide(client, advice_id)
    again = decide(client, advice_id)
    conflict = decide(client, advice_id, "rejected")

    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    error = assert_error(conflict, 409, "decision_conflict")
    assert error["details"] == {"advice_id": advice_id}
    assert client.get(f"/advice/{advice_id}/decision").status_code == 405


@pytest.mark.parametrize("advice_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid"])
def test_decide_unknown_advice_is_404_advice_not_found(client, advice_id):
    assert_error(decide(client, advice_id), 404, "advice_not_found")


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"decision": "accepted", "comment": ""}, "comment"),
        ({"decision": "accepted", "comment": "   "}, "comment"),
        ({"decision": "accepted", "comment": "x" * 1001}, "comment"),
        ({"decision": "maybe", "comment": "ок"}, "decision"),
        ({"decision": "accepted"}, "comment"),
        ({"comment": "ок"}, "decision"),
        ({"decision": "accepted", "comment": "ок", "status": "done"}, "status"),
        ({"decision": 1, "comment": "ок"}, "decision"),
    ],
)
def test_decide_with_invalid_body_is_422_naming_field_and_saves_nothing(
    client, repo, registry, sender, body, field
):
    advice_id = analyze(client, finish(client, repo, registry, sender)).json()["id"]

    response = client.post(f"/advice/{advice_id}/decision", json=body)

    error = assert_error(response, 422, "invalid_params")
    assert field in {item["field"] for item in error["details"]["fields"]}
    assert client.get(f"/notifications/{repo.list(None, 1, 0)[0][0].id}/advice").json()[
        "decision"
    ] is None


def test_decide_with_not_json_is_400_bad_request(client, repo, registry, sender):
    advice_id = analyze(client, finish(client, repo, registry, sender)).json()["id"]

    response = client.post(
        f"/advice/{advice_id}/decision",
        content=b"{",
        headers={"Content-Type": "application/json"},
    )

    assert_error(response, 400, "bad_request")


def test_decide_with_huge_body_is_413(client):
    response = client.post(
        "/advice/any/decision", json={"decision": "accepted", "comment": "x" * 70000}
    )

    assert_error(response, 413, "payload_too_large")


def test_analyze_when_advisor_answer_is_invalid_is_502_with_violation_only(
    client, repo, registry, sender, advisor
):
    notification_id = finish(client, repo, registry, sender)
    advisor._script.append(
        {"action": "no_action", "reason": "SECRET-TEXT", "evidence": [], "confidence": 1,
         "decision": "accepted"}
    )  # fmt: skip

    response = analyze(client, notification_id)

    error = assert_error(response, 502, "advisor_invalid_response")
    assert error["details"] == {"violation": "forbidden_field"}
    assert "SECRET" not in response.text
    assert client.get(f"/notifications/{notification_id}/advice").status_code == 404


def test_analyze_when_advisor_crashes_is_502_unavailable(client, repo, registry, sender, advisor):
    notification_id = finish(client, repo, registry, sender)
    advisor._script.append(RuntimeError("boom"))

    assert_error(analyze(client, notification_id), 502, "advisor_unavailable")


def test_analyze_when_advisor_times_out_is_504(client, repo, registry, sender, advisor):
    notification_id = finish(client, repo, registry, sender)
    advisor._script.append(TimeoutError())

    assert_error(analyze(client, notification_id), 504, "advisor_timeout")
    assert analyze(client, notification_id).status_code == 201  # после сбоя анализ доступен


def test_analyze_and_decide_do_not_change_job_or_call_receiver(
    client, repo, registry, sender
):
    notification_id = finish(client, repo, registry, sender)
    before = client.get(f"/notifications/{notification_id}").json()
    calls = len(sender.calls)

    advice_id = analyze(client, notification_id).json()["id"]
    decide(client, advice_id)

    assert client.get(f"/notifications/{notification_id}").json() == before
    assert len(sender.calls) == calls


def test_without_advice_service_routes_are_absent(repo, registry):
    client = TestClient(create_app(repo, registry), raise_server_exceptions=False)

    assert_error(analyze(client, "any-id"), 404, "not_found")
    assert_error(decide(client, "any-id"), 404, "not_found")
