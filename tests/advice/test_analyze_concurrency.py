"""Concurrent analysis relies on UNIQUE(notification_id), not an application lock."""
from threading import Barrier

from tests.advice.conftest import finish_job
from tests.advice.helpers import analyze
from tests.storage.helpers import run_together

from notify.adapters.mock_advisor import MockAdvisor


def test_two_simultaneous_analysis_requests_create_one_identical_proposal_twenty_times(stack):
    barrier = Barrier(2)

    def scripted(_context):
        barrier.wait(timeout=2)
        return {
            "action": "check_delivery",
            "reason": "Проверить доставку",
            "evidence": [{"field": "failure_reason", "value": "timeout"}],
            "confidence": 0.8,
        }

    stack.advice.close()
    stack.advisor = MockAdvisor(script=[scripted] * 40)
    stack.advice._advisor = stack.advisor
    stack.advice._timeout = 2

    for _ in range(20):
        notification_id = finish_job(stack, "timeout")
        responses = run_together(
            2,
            lambda _index, notification_id=notification_id: analyze(
                stack.client, notification_id
            ),
        )
        assert {response.status_code for response in responses} == {200, 201}
        first, second = (response.json() for response in responses)
        assert first["id"] == second["id"]
        fields = ("action", "reason", "evidence", "confidence")
        assert tuple(first[field] for field in fields) == tuple(
            second[field] for field in fields
        )
        saved = stack.advice_repo.get_by_notification(notification_id)
        assert saved is not None and saved.proposal.id == first["id"]

    assert stack.advisor.calls == 40
