"""Helpers for advice scenario tests."""
from tests.api.helpers import assert_error, post_notification


def analyze(client, notification_id):
    return client.post(f"/notifications/{notification_id}/advice")


def decide(client, advice_id, decision, comment):
    return client.post(
        f"/advice/{advice_id}/decision",
        json={"decision": decision, "comment": comment},
    )


__all__ = ["analyze", "assert_error", "decide", "post_notification"]
