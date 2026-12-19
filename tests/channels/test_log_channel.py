import logging

import pytest

from notify.channels.log import LogChannel
from notify.domain.channel import SendContext
from notify.domain.failure import FailureReason

CTX = SendContext(notification_id="notification-1", correlation_id="correlation-1")


def test_send_with_valid_params_succeeds_and_logs_event_without_message_text(caplog):
    # Arrange
    channel = LogChannel()

    # Act
    with caplog.at_level(logging.INFO, logger="notify.channels.log"):
        result = channel.send("ops-team", "Hello-SECRET", CTX)

    # Assert
    assert result.ok is True
    assert result.reason is None
    assert len(result.attempts) == 1
    record = caplog.records[0]
    assert record.levelno == logging.INFO
    assert record.event == "channel.log.written"
    assert record.fields["job_id"] == "notification-1"
    assert record.fields["correlation_id"] == "correlation-1"
    assert record.fields["message_length"] == len("Hello-SECRET")
    # содержимое пользователя и метка получателя в журнал не попадают
    assert "SECRET" not in repr(record.__dict__)
    assert "ops-team" not in repr(record.__dict__)


@pytest.mark.parametrize(
    ("recipient", "message", "expected_field"),
    [
        ("", "Hello", "recipient"),
        ("x" * 256, "Hello", "recipient"),
        ("ops-team", "", "message"),
        ("ops-team", "x" * 4097, "message"),
    ],
    ids=["empty-recipient", "recipient-256", "empty-message", "message-4097"],
)
def test_send_with_invalid_params_returns_invalid_params_naming_the_field(
    recipient, message, expected_field
):
    # Act
    result = LogChannel().send(recipient, message, CTX)

    # Assert
    assert result.ok is False
    assert result.reason is FailureReason.INVALID_PARAMS
    assert result.attempts == ()
    assert expected_field in result.detail


@pytest.mark.parametrize(
    ("recipient", "message"),
    [
        ("r" * 255, "Hello"),
        ("ops-team", "m" * 4096),
        ("ops-team", "я🙂" * 2048),
    ],
    ids=["recipient-255", "message-4096", "message-4096-unicode"],
)
def test_send_with_params_at_maximum_length_succeeds(recipient, message):
    # Act
    result = LogChannel().send(recipient, message, CTX)

    # Assert
    assert result.ok is True


def test_send_with_invalid_params_does_not_write_to_log(caplog):
    # Act
    with caplog.at_level(logging.INFO, logger="notify.channels.log"):
        LogChannel().send("", "Hello", CTX)

    # Assert
    assert caplog.records == []
