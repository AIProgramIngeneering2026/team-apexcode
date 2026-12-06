import pytest

from notify.channels.http_sender import FakeSender, HttpSendResult
from notify.channels.webhook import WebhookChannel
from notify.domain.channel import Attempt, SendContext
from notify.domain.errors import InvalidParams
from notify.domain.failure import FailureReason
from tests.domain.fakes import NOW

CTX = SendContext(notification_id="notification-1", correlation_id="correlation-1")
URL = "https://example.org/notify"
URL_PREFIX = "https://example.org/"


class LongDetailResult(HttpSendResult):
    """Результат отправителя с пояснением длиннее допустимых 200 символов."""

    @property
    def detail(self) -> str:
        return "x" * 500


class LongDetailSender:
    def send(self, url, json_body, headers):
        attempt = Attempt(NOW, 0, False, 503, FailureReason.RECEIVER_ERROR)
        return LongDetailResult((attempt,))


class ExplodingSender:
    def send(self, url, json_body, headers):
        raise ConnectionError("socket exploded")


def test_send_posts_payload_with_required_headers_to_recipient_url():
    # Arrange
    sender = FakeSender([200])

    # Act
    result = WebhookChannel(sender).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is True
    assert len(result.attempts) == 1
    call = sender.calls[0]
    assert call["url"] == URL
    assert call["json"] == {"notification_id": "notification-1", "message": "Hello"}
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["headers"]["X-Notification-Id"] == "notification-1"
    assert call["headers"]["X-Correlation-ID"] == "correlation-1"


@pytest.mark.parametrize(
    ("recipient", "message", "expected_field"),
    [
        ("file:///etc/passwd", "Hello", "recipient"),
        ("", "Hello", "recipient"),
        ("https://example.org", "", "message"),
        (URL, "x" * 4097, "message"),
    ],
)
def test_send_with_invalid_params_names_the_field_and_skips_sender(
    recipient, message, expected_field
):
    # Arrange
    sender = FakeSender([200])

    # Act
    result = WebhookChannel(sender).send(recipient, message, CTX)

    # Assert
    assert result.ok is False
    assert result.reason is FailureReason.INVALID_PARAMS
    assert result.attempts == ()
    assert expected_field in result.detail
    assert sender.calls == []


@pytest.mark.parametrize("status_code", [200, 201, 204])
def test_send_when_receiver_answers_2xx_returns_success(status_code):
    # Act
    result = WebhookChannel(FakeSender([status_code])).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is True
    assert result.status_code == status_code


@pytest.mark.parametrize("status_code", [301, 404])
def test_send_when_receiver_answers_3xx_or_4xx_fails_without_retry(status_code):
    # Arrange
    sender = FakeSender([status_code, 200])

    # Act
    result = WebhookChannel(sender).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is False
    assert result.reason is FailureReason.REJECTED_BY_RECEIVER
    assert len(result.attempts) == 1


def test_send_when_receiver_answers_5xx_then_2xx_succeeds_after_retry():
    # Act
    result = WebhookChannel(FakeSender([503, 200])).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is True
    assert len(result.attempts) == 2


def test_send_when_receiver_answers_5xx_every_time_fails_after_three_attempts():
    # Act
    result = WebhookChannel(FakeSender([503])).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is False
    assert result.reason is FailureReason.RECEIVER_ERROR
    assert len(result.attempts) == 3


@pytest.mark.parametrize("reason", [FailureReason.TIMEOUT, FailureReason.BAD_RESPONSE])
def test_send_when_transport_fails_retries_and_reports_the_same_reason(reason):
    # Act
    result = WebhookChannel(FakeSender([reason])).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is False
    assert result.reason is reason
    assert len(result.attempts) == 3


@pytest.mark.parametrize("status_code", [100, 199, 600])
def test_send_when_receiver_answers_code_outside_200_599_fails_with_bad_response(status_code):
    # Act
    result = WebhookChannel(FakeSender([status_code])).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is False
    assert result.reason is FailureReason.BAD_RESPONSE
    assert len(result.attempts) == 3


def test_send_when_sender_raises_does_not_swallow_the_exception():
    # Arrange: перехватывает и превращает в internal_error Dispatcher, а не канал
    channel = WebhookChannel(ExplodingSender())

    # Act / Assert
    with pytest.raises(ConnectionError):
        channel.send(URL, "Hello", CTX)


def test_send_when_sender_detail_is_longer_than_200_characters_cuts_it():
    # Act
    result = WebhookChannel(LongDetailSender()).send(URL, "Hello", CTX)

    # Assert
    assert result.ok is False
    assert len(result.detail) == 200


@pytest.mark.parametrize(
    "recipient",
    [
        "https://example.org/hook\n",
        "https://exa mple.org/hook",
        "https://example.org/\tpath",
        "http://",
        "ftp://example.org",
        "example.org/hook",
        "https://example.org:0/hook",
        "https://example.org:99999/hook",
        "https://example.org:65536/hook",
        URL_PREFIX + "a" * (2049 - len(URL_PREFIX)),
    ],
    ids=[
        "trailing-newline",
        "space-in-host",
        "tab-in-path",
        "no-host",
        "ftp-scheme",
        "no-scheme",
        "port-0",
        "port-99999",
        "port-65536",
        "length-2049",
    ],
)
def test_validate_with_malformed_recipient_reports_recipient_field(recipient):
    # Act
    errors = WebhookChannel(FakeSender()).validate(recipient, "Hello")

    # Assert
    assert [error.field for error in errors] == ["recipient"]


@pytest.mark.parametrize(
    "recipient",
    [
        "http://localhost:8080/hook?token=a",
        "https://example.org:65535/hook",
        "http://[::1]:8080/hook",
        URL_PREFIX + "a" * (2048 - len(URL_PREFIX)),
    ],
    ids=["port-and-query", "port-65535", "ipv6", "length-2048"],
)
def test_validate_with_acceptable_recipient_returns_no_errors(recipient):
    # Act
    errors = WebhookChannel(FakeSender()).validate(recipient, "Hello")

    # Assert
    assert errors == []


def test_ensure_valid_with_two_bad_fields_reports_every_field():
    # Act / Assert
    with pytest.raises(InvalidParams) as exc:
        WebhookChannel(FakeSender()).ensure_valid("ftp://example.org", "")
    assert exc.value.code == "invalid_params"
    assert {error.field for error in exc.value.fields} == {"recipient", "message"}
