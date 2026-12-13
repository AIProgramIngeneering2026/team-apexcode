import dataclasses

import pytest

from notify.channels.http_sender import FakeSender, HttpSendResult
from notify.domain.failure import FailureReason

URL = "https://x.org"


def test_http_send_result_without_attempts_raises_value_error():
    # Act / Assert
    with pytest.raises(ValueError):
        HttpSendResult(())


def test_fake_sender_without_outcomes_raises_value_error():
    # Act / Assert
    with pytest.raises(ValueError):
        FakeSender([])


def test_fake_sender_takes_reason_and_status_from_last_attempt():
    # Act
    result = FakeSender([FailureReason.TIMEOUT, 503, 503]).send(URL, {}, {})

    # Assert
    assert result.reason is FailureReason.RECEIVER_ERROR
    assert result.status_code == 503
    assert len(result.attempts) == 3


@pytest.mark.parametrize(
    ("code", "ok", "reason", "attempts"),
    [
        (200, True, None, 1),
        (299, True, None, 1),
        (300, False, FailureReason.REJECTED_BY_RECEIVER, 1),
        (499, False, FailureReason.REJECTED_BY_RECEIVER, 1),
        (500, False, FailureReason.RECEIVER_ERROR, 3),
        (599, False, FailureReason.RECEIVER_ERROR, 3),
        (100, False, FailureReason.BAD_RESPONSE, 3),
        (199, False, FailureReason.BAD_RESPONSE, 3),
        (600, False, FailureReason.BAD_RESPONSE, 3),
    ],
    ids=lambda value: str(value),
)
def test_fake_sender_classifies_status_code_boundaries_as_documented(
    code, ok, reason, attempts
):
    # Act
    result = FakeSender([code]).send(URL, {}, {})

    # Assert
    assert result.ok is ok
    assert result.reason is reason
    assert len(result.attempts) == attempts


def test_fake_sender_when_first_attempt_fails_with_5xx_then_succeeds_after_retry():
    # Arrange
    sender = FakeSender([503, 200])

    # Act
    result = sender.send(URL, {}, {})

    # Assert
    assert result.ok is True
    assert len(result.attempts) == 2
    assert len(sender.calls) == 1  # один вызов `send`, повторы внутри него


def test_fake_sender_never_makes_more_than_three_attempts():
    # Act
    result = FakeSender([503] * 10).send(URL, {}, {})

    # Assert
    assert len(result.attempts) == 3


def test_fake_sender_records_url_body_and_headers_of_each_call():
    # Arrange
    sender = FakeSender([200])

    # Act
    sender.send(URL, {"message": "hi"}, {"X-Notification-Id": "n-1"})

    # Assert
    assert sender.calls == [
        {"url": URL, "json": {"message": "hi"}, "headers": {"X-Notification-Id": "n-1"}}
    ]


@pytest.mark.parametrize(
    ("outcomes", "expected_detail"),
    [([503], "HTTP 503"), ([FailureReason.TIMEOUT], "timeout"), ([200], None)],
    ids=["http-code", "transport-reason", "success"],
)
def test_http_send_result_detail_describes_last_attempt_without_response_body(
    outcomes, expected_detail
):
    # Act
    result = FakeSender(outcomes).send(URL, {}, {})

    # Assert
    assert result.detail == expected_detail


def test_http_send_result_detail_prefers_note_on_failure_and_is_none_on_success():
    # Arrange
    failed = FakeSender([503]).send(URL, {}, {})
    delivered = FakeSender([200]).send(URL, {}, {})

    # Act
    with_note = HttpSendResult(failed.attempts, note="HTTP 200: header is missing")
    ok_with_note = HttpSendResult(delivered.attempts, note="ignored")

    # Assert
    assert with_note.detail == "HTTP 200: header is missing"
    assert ok_with_note.detail is None
    assert HttpSendResult(failed.attempts).detail == "HTTP 503"


def test_http_send_result_is_immutable():
    # Arrange
    result = FakeSender([200]).send(URL, {}, {})

    # Act / Assert
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.attempts = ()
