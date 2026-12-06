"""Тесты общих контрактов ядра: ToolResult, Attempt, Channel.validate, ошибки."""

from datetime import UTC, datetime

import pytest

from notify.domain.channel import Attempt, Channel, FieldError, SendContext, ToolResult
from notify.domain.errors import InvalidParams, InvalidTransition, NotifyError, UnknownChannel
from notify.domain.failure import FailureReason

NOW = datetime(2026, 11, 18, tzinfo=UTC)


def attempt(ok: bool, reason: FailureReason | None = None, code: int | None = None) -> Attempt:
    return Attempt(started_at=NOW, duration_ms=10, ok=ok, status_code=code, reason=reason)


class DummyChannel(Channel):
    name = "dummy"
    recipient_format = "любая непустая строка"

    def validate_recipient(self, recipient: str) -> list[FieldError]:
        return [] if recipient else [FieldError("recipient", "must not be empty")]

    def send(self, recipient: str, message: str, ctx: SendContext) -> ToolResult:
        return ToolResult(True, None, None, None, (attempt(True),))


# --- Attempt ---


def test_attempt_when_ok_without_reason_is_created():
    # Act
    result = attempt(True)

    # Assert
    assert result.reason is None


@pytest.mark.parametrize(
    ("ok", "reason"),
    [(True, FailureReason.TIMEOUT), (False, None)],
    ids=["ok-with-reason", "failed-without-reason"],
)
def test_attempt_when_ok_and_reason_disagree_raises_value_error(ok, reason):
    # Act / Assert
    with pytest.raises(ValueError):
        attempt(ok, reason)


def test_attempt_with_interrupted_reason_raises_value_error():
    # Act / Assert: `interrupted` ставит только восстановление, не канал
    with pytest.raises(ValueError):
        attempt(False, FailureReason.INTERRUPTED)


# --- ToolResult ---


def test_tool_result_when_ok_with_successful_last_attempt_is_created():
    # Act
    result = ToolResult(True, None, 200, None, (attempt(True, code=200),))

    # Assert
    assert result.ok


def test_tool_result_when_failed_keeps_all_attempts():
    # Arrange
    failed = attempt(False, FailureReason.RECEIVER_ERROR, 503)

    # Act
    result = ToolResult(False, FailureReason.RECEIVER_ERROR, 503, "503 x3", (failed,) * 3)

    # Assert
    assert len(result.attempts) == 3


def test_tool_result_when_invalid_params_without_attempts_is_allowed():
    # Act
    result = ToolResult(False, FailureReason.INVALID_PARAMS, None, "bad recipient", ())

    # Assert
    assert result.attempts == ()


@pytest.mark.parametrize(
    "kwargs",
    [
        # успех с причиной
        dict(ok=True, reason=FailureReason.TIMEOUT, attempts=(attempt(True),)),
        # успех без попыток
        dict(ok=True, reason=None, attempts=()),
        # успех, но последняя попытка неудачная
        dict(ok=True, reason=None, attempts=(attempt(False, FailureReason.TIMEOUT),)),
        # отказ без причины
        dict(ok=False, reason=None, attempts=(attempt(False, FailureReason.TIMEOUT),)),
        # отказ, но последняя попытка успешна
        dict(ok=False, reason=FailureReason.TIMEOUT, attempts=(attempt(True),)),
        # отказ без попыток не по invalid_params
        dict(ok=False, reason=FailureReason.TIMEOUT, attempts=()),
        # interrupted ставит только восстановление
        dict(
            ok=False,
            reason=FailureReason.INTERRUPTED,
            attempts=(attempt(False, FailureReason.TIMEOUT),),
        ),
    ],
    ids=[
        "ok-with-reason",
        "ok-no-attempts",
        "ok-last-attempt-failed",
        "fail-no-reason",
        "fail-last-attempt-ok",
        "fail-no-attempts",
        "interrupted-from-channel",
    ],
)
def test_tool_result_with_inconsistent_state_raises_value_error(kwargs):
    # Act / Assert
    with pytest.raises(ValueError):
        ToolResult(status_code=None, detail=None, **kwargs)


# --- Channel.validate / ensure_valid ---


def test_validate_when_params_are_valid_returns_no_errors():
    # Act
    errors = DummyChannel().validate("anywhere", "hello")

    # Assert
    assert errors == []


@pytest.mark.parametrize("message", ["", "x" * 4097], ids=["empty", "too-long"])
def test_validate_when_message_is_empty_or_too_long_names_message_field(message):
    # Act
    errors = DummyChannel().validate("anywhere", message)

    # Assert
    assert [e.field for e in errors] == ["message"]


def test_validate_when_message_has_max_length_in_characters_returns_no_errors():
    # Arrange: длина считается в символах Unicode, а не в байтах
    message = "я" * 4096

    # Act
    errors = DummyChannel().validate("anywhere", message)

    # Assert
    assert errors == []


@pytest.mark.parametrize("message", [None, 123, b"abc", ["a"]], ids=repr)
def test_validate_when_message_is_not_a_string_reports_message_field(message):
    # Act
    errors = DummyChannel().validate("anywhere", message)

    # Assert
    assert [e.field for e in errors] == ["message"]


def test_validate_when_channel_overrides_max_length_uses_the_override():
    # Arrange
    class ShortChannel(DummyChannel):
        max_message_length = 5

    # Act
    ok_errors = ShortChannel().validate("anywhere", "12345")
    bad_errors = ShortChannel().validate("anywhere", "123456")

    # Assert
    assert ok_errors == []
    assert [e.field for e in bad_errors] == ["message"]


def test_validate_when_all_fields_are_bad_reports_every_field():
    # Act
    errors = DummyChannel().validate("", "")

    # Assert
    assert {e.field for e in errors} == {"message", "recipient"}


def test_ensure_valid_when_recipient_is_bad_raises_invalid_params_with_fields():
    # Act / Assert
    with pytest.raises(InvalidParams) as exc:
        DummyChannel().ensure_valid("", "hello")
    assert exc.value.code == "invalid_params"
    assert [f.field for f in exc.value.fields] == ["recipient"]


def test_ensure_valid_when_params_are_valid_returns_none():
    # Act / Assert
    assert DummyChannel().ensure_valid("anywhere", "hello") is None


# --- Ошибки ---


def test_errors_expose_machine_codes_and_share_notify_error_base():
    # Assert
    assert InvalidTransition("sending", "cancelled", "id-1").code == "invalid_transition"
    assert UnknownChannel("fax", ("log", "webhook")).code == "unknown_channel"
    assert issubclass(InvalidParams, NotifyError)


def test_invalid_transition_when_created_keeps_details_for_api():
    # Act
    error = InvalidTransition("sending", "cancelled", "id-1")

    # Assert
    assert (error.current_status, error.requested_status, error.notification_id) == (
        "sending",
        "cancelled",
        "id-1",
    )


def test_unknown_channel_when_created_keeps_available_names():
    # Act
    error = UnknownChannel("fax", ("log", "webhook"))

    # Assert
    assert error.available == ("log", "webhook")
