"""Dispatcher: итог канала превращается в переход Notification; падения не выходят наружу."""

import dataclasses
import logging

import pytest

from notify.domain.channel import Attempt, ToolResult
from notify.domain.dispatcher import Dispatcher
from notify.domain.errors import InvalidTransition
from notify.domain.failure import FailureReason
from notify.domain.notification import NotificationStatus as S
from tests.domain.fakes import (
    NOW,
    FakeChannel,
    FakeRegistry,
    ctx_for,
    failed_result,
    new_notification,
    ok_result,
)


def sending_notification(channel: str = "fake"):
    n = new_notification(channel)
    n.start()  # захват воркером: accepted → sending
    return n


# --- обычный путь ---


def test_process_when_channel_succeeds_moves_to_delivered_and_returns_attempts():
    # Arrange
    channel = FakeChannel(result=ok_result())
    n = sending_notification()

    # Act
    result = Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))

    # Assert
    assert n.status is S.DELIVERED
    assert result.attempts == ok_result().attempts


def test_process_passes_recipient_message_and_context_to_channel():
    # Arrange
    channel = FakeChannel()
    n = sending_notification()
    ctx = ctx_for(n, "corr-42")

    # Act
    Dispatcher(FakeRegistry(channel)).process(n, ctx)

    # Assert
    assert channel.calls == [("target", "hello", ctx)]


@pytest.mark.parametrize(
    "reason",
    [
        FailureReason.TIMEOUT,
        FailureReason.REJECTED_BY_RECEIVER,
        FailureReason.RECEIVER_ERROR,
        FailureReason.BAD_RESPONSE,
    ],
)
def test_process_when_channel_fails_sets_failed_with_same_reason_and_detail(reason):
    # Arrange
    channel = FakeChannel(result=failed_result(reason, 503, "gave up"))
    n = sending_notification()

    # Act
    result = Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))

    # Assert
    assert (n.status, n.failure_reason, n.failure_detail) == (S.FAILED, reason, "gave up")
    assert len(result.attempts) == 1


def test_process_when_channel_returns_invalid_params_fails_without_attempts():
    # Arrange
    channel = FakeChannel(result=ToolResult(False, FailureReason.INVALID_PARAMS, None, "bad", ()))
    n = sending_notification()

    # Act
    result = Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))

    # Assert
    assert n.failure_reason is FailureReason.INVALID_PARAMS
    assert result.attempts == ()


def test_process_when_channel_retried_returns_all_attempts():
    # Arrange
    attempts = tuple(Attempt(NOW, 5, False, 503, FailureReason.RECEIVER_ERROR) for _ in range(3))
    tool_result = ToolResult(False, FailureReason.RECEIVER_ERROR, 503, None, attempts)
    n = sending_notification()

    # Act
    result = Dispatcher(FakeRegistry(FakeChannel(result=tool_result))).process(n, ctx_for(n))

    # Assert
    assert result.attempts == attempts


def test_process_when_failure_detail_is_longer_than_200_characters_cuts_it():
    # Arrange
    channel = FakeChannel(result=failed_result(FailureReason.BAD_RESPONSE, None, "x" * 300))
    n = sending_notification()

    # Act
    Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))

    # Assert
    assert n.failure_reason is FailureReason.BAD_RESPONSE
    assert len(n.failure_detail) == 200


def test_process_with_newly_registered_channel_delivers_without_dispatcher_changes():
    # Arrange
    class BrandNewChannel(FakeChannel):
        pass

    n = sending_notification("brand-new")

    # Act
    Dispatcher(FakeRegistry(BrandNewChannel(name="brand-new"))).process(n, ctx_for(n))

    # Assert
    assert n.status is S.DELIVERED


def test_dispatch_result_is_immutable():
    # Arrange
    n = sending_notification()
    result = Dispatcher(FakeRegistry(FakeChannel())).process(n, ctx_for(n))

    # Act / Assert
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.attempts = ()


# --- падение Tool превращается в failed / internal_error ---


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyError("x"), ZeroDivisionError()])
def test_process_when_channel_raises_sets_internal_error_with_exception_type(error):
    # Arrange
    n = sending_notification()

    # Act
    result = Dispatcher(FakeRegistry(FakeChannel(error=error))).process(n, ctx_for(n))

    # Assert
    assert n.status is S.FAILED
    assert n.failure_reason is FailureReason.INTERNAL_ERROR
    assert type(error).__name__ in n.failure_detail
    assert result.attempts == ()


def test_process_when_channel_raises_does_not_leak_exception_text_into_detail():
    # Arrange
    n = sending_notification()
    channel = FakeChannel(error=RuntimeError("token=secret-123"))

    # Act
    Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))

    # Assert
    assert "secret" not in n.failure_detail


def test_process_when_channel_raises_logs_error_with_notification_id(caplog):
    # Arrange
    n = sending_notification()
    dispatcher = Dispatcher(FakeRegistry(FakeChannel(error=RuntimeError("boom"))))

    # Act
    with caplog.at_level(logging.ERROR, logger="notify.domain.dispatcher"):
        dispatcher.process(n, ctx_for(n))

    # Assert
    assert any(
        getattr(record, "event", None) == "dispatch.channel_raised"
        and record.fields["job_id"] == n.id
        and record.fields["exc_type"] == "RuntimeError"
        for record in caplog.records
    )


def test_process_when_channel_returns_non_tool_result_sets_internal_error():
    # Arrange
    n = sending_notification()
    channel = FakeChannel()
    channel.send = lambda *args: None  # не ToolResult

    # Act
    Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))

    # Assert
    assert (n.status, n.failure_reason) == (S.FAILED, FailureReason.INTERNAL_ERROR)


def test_process_after_failed_channel_still_processes_next_notification():
    # Arrange
    registry = FakeRegistry(FakeChannel(name="bad", error=RuntimeError()), FakeChannel(name="ok"))
    dispatcher = Dispatcher(registry)
    bad, good = sending_notification("bad"), sending_notification("ok")

    # Act
    dispatcher.process(bad, ctx_for(bad))
    dispatcher.process(good, ctx_for(good))

    # Assert
    assert (bad.status, good.status) == (S.FAILED, S.DELIVERED)


# --- канал пропал из Registry после создания уведомления ---


def test_process_when_channel_not_registered_fails_without_calling_any_channel():
    # Arrange
    other = FakeChannel(name="other")
    n = sending_notification("telegram")  # создано, когда канал был; теперь его нет

    # Act
    result = Dispatcher(FakeRegistry(other)).process(n, ctx_for(n))

    # Assert
    assert n.status is S.FAILED
    assert n.failure_reason is FailureReason.INTERNAL_ERROR
    assert n.failure_detail == "channel not registered"
    assert result.attempts == ()
    assert other.calls == []


def test_process_when_registry_lookup_crashes_sets_internal_error():
    # Arrange
    class BrokenRegistry:
        def get(self, name):
            raise RuntimeError("registry broke")

    n = sending_notification()

    # Act
    Dispatcher(BrokenRegistry()).process(n, ctx_for(n))

    # Assert
    assert (n.status, n.failure_reason) == (S.FAILED, FailureReason.INTERNAL_ERROR)


# --- ошибки вызывающего: канал не вызывается ---


@pytest.mark.parametrize("finish", ["deliver", "fail", "cancel", "none"])
def test_process_when_notification_not_sending_raises_invalid_transition_and_skips_channel(
    finish,
):
    # Arrange
    channel = FakeChannel()
    n = new_notification()
    if finish == "cancel":
        n.cancel()
    elif finish != "none":
        n.start()
        if finish == "deliver":
            n.deliver()
        else:
            n.fail(FailureReason.TIMEOUT)
    status_before = n.status

    # Act / Assert
    with pytest.raises(InvalidTransition):
        Dispatcher(FakeRegistry(channel)).process(n, ctx_for(n))
    assert channel.calls == []
    assert n.status is status_before


def test_process_called_twice_sends_only_once():
    # Arrange
    channel = FakeChannel()
    dispatcher = Dispatcher(FakeRegistry(channel))
    n = sending_notification()
    dispatcher.process(n, ctx_for(n))

    # Act / Assert
    with pytest.raises(InvalidTransition):
        dispatcher.process(n, ctx_for(n))
    assert len(channel.calls) == 1
    assert n.status is S.DELIVERED


def test_process_with_context_of_another_notification_raises_value_error():
    # Arrange
    channel = FakeChannel()
    n, other = sending_notification(), sending_notification()

    # Act / Assert
    with pytest.raises(ValueError):
        Dispatcher(FakeRegistry(channel)).process(n, ctx_for(other))
    assert channel.calls == []
    assert n.status is S.SENDING
