"""8.6: advice lifecycle events link analysis and operator requests safely."""
from notify.adapters.mock_advisor import MockAdvisor
from tests.api.helpers import post_notification
from tests.observability.conftest import build_stack


def test_advice_analysis_decision_and_rejection_are_correlated_and_print_safe_excerpt(logs):
    stack = build_stack([503])
    created = post_notification(stack.client)
    job_id = created.json()["id"]
    stack.worker.run_once()
    analyzed = stack.client.post(f"/notifications/{job_id}/advice",
        headers={"X-Correlation-ID":"req-analyze"})
    assert analyzed.status_code == 201
    advice_id = analyzed.json()["id"]
    decided = stack.client.post(f"/advice/{advice_id}/decision",
        headers={"X-Correlation-ID":"req-decide"},
        json={"decision":"accepted", "comment":"Сверю с журналом"})
    assert decided.status_code == 201
    analysis_replay = stack.client.post(f"/notifications/{job_id}/advice",
        headers={"X-Correlation-ID":"req-analyze-replay"})
    assert analysis_replay.status_code == 200
    decision_replay = stack.client.post(f"/advice/{advice_id}/decision",
        headers={"X-Correlation-ID":"req-decide-replay"},
        json={"decision":"accepted", "comment":"Сверю с журналом"})
    assert decision_replay.status_code == 200
    conflict = stack.client.post(f"/advice/{advice_id}/decision",
        headers={"X-Correlation-ID":"req-conflict"},
        json={"decision":"rejected", "comment":"Другое решение"})
    assert conflict.status_code == 409

    # Separate job and deliberately invalid advisor output for a rejection event.
    other = post_notification(stack.client, key="advice-rejected")
    other_id = other.json()["id"]
    stack.worker.run_once()
    stack.advice._advisor = MockAdvisor(script=[{"action":"unknown", "reason":"bad",
        "evidence":[{"field":"failure_reason", "value":"receiver_error"}], "confidence":0.5}])
    rejected = stack.client.post(f"/notifications/{other_id}/advice",
        headers={"X-Correlation-ID":"req-reject"})
    assert rejected.status_code == 502

    created_event = logs.events("advice.created", job_id=job_id)[0]
    saved_event = logs.events("advice.decision_saved", job_id=job_id)[0]
    assert created_event["advice_id"] == saved_event["advice_id"] == advice_id
    assert created_event["correlation_id"] == "req-analyze"
    assert saved_event["correlation_id"] == "req-decide"
    assert created_event["correlation_id"] != saved_event["correlation_id"]
    assert logs.events("advice.replayed", job_id=job_id, advice_id=advice_id)
    assert logs.events("advice.decision_replayed", job_id=job_id, advice_id=advice_id)
    conflict_event = logs.events("advice.decision_conflict", job_id=job_id, advice_id=advice_id)[0]
    assert conflict_event["error_code"] == "decision_conflict"
    conflict_http = logs.events("http.request.completed", correlation_id="req-conflict")[0]
    assert conflict_http["job_id"] == job_id and conflict_http["advice_id"] == advice_id
    rejection = logs.events("advice.rejected", job_id=other_id)[0]
    assert rejection["error_code"] == "advisor_invalid_response"
    assert rejection["violation"] == "unknown_action"
    get_response = stack.client.get(f"/notifications/{job_id}/advice",
        headers={"X-Correlation-ID":"req-get-advice"})
    assert get_response.status_code == 200
    get_event = logs.events("http.request.completed", correlation_id="req-get-advice")[0]
    assert get_event["job_id"] == job_id
    assert get_event["advice_id"] == advice_id

    excerpt = [created_event, saved_event, rejection]
    print("\n".join(__import__("json").dumps(item, ensure_ascii=False) for item in excerpt))
    assert "reason" not in created_event and "comment" not in saved_event
    assert "Сверю с журналом" not in logs.text
