"""Секреты и содержимое документов не попадают в журнал (искусственный секрет)."""

import httpx
import pytest
from fastapi.testclient import TestClient

from notify.adapters.ack import check_ack_body
from notify.adapters.httpx_sender import HttpxSender
from notify.api.app import create_app
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.dispatcher import Dispatcher
from notify.storage.memory import InMemoryNotificationRepository
from notify.worker import Worker
from tests.api.helpers import post_notification
from tests.domain.fakes import FakeChannel
from tests.observability.conftest import build_stack

TOKEN = "SECRET-TOKEN-123"
TEXT = "SECRET-MSG-456"
EXC = "SECRET-EXC-789"
URL = f"https://example.org/hook?token={TOKEN}"


def body(channel="webhook", recipient=URL, message=TEXT):
    return {"channel": channel, "recipient": recipient, "message": message}


def assert_clean(logs):
    assert logs.records, "журнал пуст: проверка ничего не доказывает"
    assert "SECRET" not in logs.text


@pytest.mark.parametrize("outcome", [200, 503, 404], ids=["ok", "5xx", "4xx"])
def test_webhook_job_does_not_log_recipient_or_message(logs, outcome):
    stack = build_stack([outcome])
    post_notification(stack.client, body())
    stack.worker.run_once()
    assert logs.events("job.finished")
    assert_clean(logs)


def test_log_channel_job_does_not_log_message_or_recipient(logs):
    stack = build_stack()
    post_notification(stack.client, body("log", f"label-{TOKEN}", TEXT))
    stack.worker.run_once()
    assert logs.events("channel.log.written")
    assert_clean(logs)


def test_validation_errors_do_not_log_values(logs):
    stack = build_stack()
    post_notification(stack.client, body(recipient=f"ftp://example.org/?token={TOKEN}"))
    post_notification(stack.client, body(message=""), key="k2")
    post_notification(stack.client, {**body(), "status": TEXT}, key="k3")
    stack.client.post("/notifications", content=TEXT.encode(), headers={"Idempotency-Key": "k4"})
    assert len(logs.events("http.request.completed")) == 4
    assert_clean(logs)


def test_conflict_and_unknown_path_do_not_log_values(logs):
    stack = build_stack()
    post_notification(stack.client, body(), key="same")
    post_notification(stack.client, body(message=EXC), key="same")
    stack.client.get(f"/notifications/{TOKEN}")
    stack.client.post(f"/notifications/{TOKEN}/cancel")
    stack.client.get(f"/no-such-path/{TOKEN}")
    assert_clean(logs)


def test_exception_text_of_channel_does_not_reach_log(logs):
    boom = FakeChannel(name="boom", error=RuntimeError(f"token={EXC}"))
    stack = build_stack(extra_channels=[boom])
    post_notification(stack.client, body("boom", f"x-{TOKEN}", TEXT))
    stack.worker.run_once()
    assert logs.events("dispatch.channel_raised")
    assert_clean(logs)


def test_unhandled_api_exception_does_not_log_exception_text(logs, monkeypatch):
    stack = build_stack()

    def boom(_id):
        raise RuntimeError(f"db password={EXC}")

    monkeypatch.setattr(stack.repo, "get", boom)
    response = stack.client.get("/notifications/whatever")
    assert response.status_code == 500
    assert logs.events("http.unhandled_exception")[0]["exc_type"] == "RuntimeError"
    assert_clean(logs)


def test_real_httpx_sender_does_not_log_receiver_url(logs):
    """httpx сам пишет «HTTP Request: POST <url>» на уровне INFO: `configure_logging` это гасит."""

    def receiver(request: httpx.Request) -> httpx.Response:
        nid = request.headers["X-Notification-Id"]
        return httpx.Response(
            200,
            json={"accepted": True, "notification_id": nid},
            headers={"X-Notification-Id": nid, "Content-Type": "application/json"},
        )

    sender = HttpxSender(
        transport=httpx.MockTransport(receiver), body_check=check_ack_body, retry_pause=0
    )
    repo = InMemoryNotificationRepository()
    registry = Registry([LogChannel(), WebhookChannel(sender)])
    client = TestClient(create_app(repo, registry))
    post_notification(client, body())

    Worker(repo, Dispatcher(registry), poll_interval=0.01).run_once()

    assert logs.events("job.finished", outcome="delivered")
    assert_clean(logs)
    sender.close()


def test_advice_does_not_log_recipient_message_reason_or_operator_comment(logs):
    from notify.adapters.mock_advisor import MockAdvisor

    secret_recipient = f"https://example.org/hook?token={TOKEN}"
    secret_message = f"private body {TEXT}"
    stack = build_stack([503])
    created = post_notification(
        stack.client, body(recipient=secret_recipient, message=secret_message)
    )
    nid = created.json()["id"]
    stack.worker.run_once()
    stack.advice._advisor = MockAdvisor(
        script=[
            {
                "action": "contact_receiver_owner",
                "reason": f"private rationale {TOKEN}",
                "evidence": [{"field": "failure_reason", "value": "receiver_error"}],
                "confidence": 0.75,
            }
        ]
    )
    stack.client.post(f"/notifications/{nid}/advice")
    advice = stack.client.get(f"/notifications/{nid}/advice").json()
    stack.client.post(
        f"/advice/{advice['id']}/decision",
        json={"decision": "accepted", "comment": f"operator {EXC}"},
    )
    assert logs.events("advice.created", job_id=nid)
    assert logs.events("advice.decision_saved", job_id=nid)
    assert_clean(logs)


def test_advisor_exception_text_with_secret_is_not_logged(logs):
    from notify.adapters.mock_advisor import MockAdvisor

    stack = build_stack([503])
    created = post_notification(stack.client)
    nid = created.json()["id"]
    stack.worker.run_once()
    stack.advice._advisor = MockAdvisor(script=[RuntimeError(f"password={EXC}")])
    response = stack.client.post(f"/notifications/{nid}/advice")
    assert response.status_code == 502
    event = logs.events("advice.rejected", job_id=nid)[0]
    assert event["exc_type"] == "AdvisorUnavailable" or event["error_code"] == "advisor_unavailable"
    assert_clean(logs)
