"""Advisor analysis and operator decisions must never mutate or resend the source Job."""
from tests.advice.conftest import finish_job
from tests.advice.helpers import analyze, decide


def test_analysis_and_decision_leave_job_attempts_and_sender_calls_unchanged(stack):
    notification_id = finish_job(stack, "failed")
    before_api = stack.client.get(f"/notifications/{notification_id}").json()
    before_list = stack.repo.list(None, 100, 0)
    before_calls = len(stack.sender.calls)
    proposal = analyze(stack.client, notification_id)
    assert proposal.status_code == 201
    decide(stack.client, proposal.json()["id"], "accepted", "Разобрать вручную")
    after_api = stack.client.get(f"/notifications/{notification_id}").json()
    after_list = stack.repo.list(None, 100, 0)
    assert after_api == before_api
    assert after_list[1] == before_list[1] == 1
    before_job = before_list[0][0]
    after_job = after_list[0][0]
    fields = ("id", "status", "failure_reason", "failure_detail", "updated_at")
    assert tuple(getattr(after_job, field) for field in fields) == tuple(
        getattr(before_job, field) for field in fields
    )
    assert len(stack.sender.calls) == before_calls
    assert after_api["status"] == "failed"
    assert after_api["failure_reason"] == "receiver_error"
    assert len(after_api["attempts"]) == 3
