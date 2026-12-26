"""Opposite operator decisions race through the repository's unique decision key."""
from tests.advice.conftest import finish_job
from tests.advice.helpers import analyze, decide
from tests.storage.helpers import run_together


def test_opposite_operator_decisions_have_one_winner_for_twenty_jobs(stack):
    for index in range(20):
        nid = finish_job(stack, "timeout")
        aid = analyze(stack.client, nid).json()["id"]
        responses = run_together(
            2,
            lambda i, aid=aid, index=index: decide(
                stack.client,
                aid,
                "accepted" if i == 0 else "rejected",
                f"operator-{i}-{index}",
            ),
        )
        assert {r.status_code for r in responses} == {201, 409}
        winner = next(r.json() for r in responses if r.status_code == 201)
        conflict = next(r.json() for r in responses if r.status_code == 409)
        assert conflict["error"]["code"] == "decision_conflict"
        saved = stack.client.get(f"/notifications/{nid}/advice").json()
        assert saved["decision"] == winner["decision"]
        assert saved["status"] == winner["decision"]["decision"]
