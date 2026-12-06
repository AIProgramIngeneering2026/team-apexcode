"""Notification: обычный путь и проверка всех переходов (docs/state-machine.md)."""

from datetime import UTC, datetime, timedelta

import pytest

from notify.domain import notification as notification_module
from notify.domain.errors import InvalidTransition
from notify.domain.failure import FailureReason
from notify.domain.notification import ALLOWED_TRANSITIONS, Notification, NotificationStatus
from tests.domain.fakes import new_notification

S = NotificationStatus
ALL = list(S)

# Матрица из state-machine.md, записанная независимо от кода: ровно 4 разрешённые пары.
EXPECTED_ALLOWED = {
    (S.ACCEPTED, S.SENDING),
    (S.ACCEPTED, S.CANCELLED),
    (S.SENDING, S.DELIVERED),
    (S.SENDING, S.FAILED),
}


def notification_in(status: NotificationStatus) -> Notification:
    """Приводит новое уведомление в нужное состояние только законными командами."""
    n = new_notification()
    if status is S.ACCEPTED:
        return n
    if status is S.CANCELLED:
        n.cancel()
        return n
    n.start()
    if status is S.DELIVERED:
        n.deliver()
    elif status is S.FAILED:
        n.fail(FailureReason.TIMEOUT, "no response")
    return n


# --- обычный путь ---


def test_create_new_notification_starts_in_accepted_without_failure_info():
    # Act
    n = Notification.create("webhook", "https://example.org/hook", "Сборка завершена")

    # Assert
    assert n.status is S.ACCEPTED
    assert n.failure_reason is None and n.failure_detail is None
    assert n.id and n.created_at == n.updated_at
    assert n.created_at.utcoffset() == timedelta(0)


def test_create_twice_generates_unique_ids():
    # Act
    first, second = new_notification(), new_notification()

    # Assert
    assert first.id != second.id


def test_deliver_after_start_moves_notification_through_sending_to_delivered():
    # Arrange
    n = new_notification()

    # Act
    n.start()
    status_while_sending = n.status
    n.deliver()

    # Assert
    assert status_while_sending is S.SENDING
    assert n.status is S.DELIVERED
    assert n.failure_reason is None
    assert n.updated_at >= n.created_at


def test_fail_after_start_keeps_reason_and_detail():
    # Arrange
    n = new_notification()
    n.start()

    # Act
    n.fail(FailureReason.RECEIVER_ERROR, "503 on 3 attempts")

    # Assert
    assert n.status is S.FAILED
    assert n.failure_reason is FailureReason.RECEIVER_ERROR
    assert n.failure_detail == "503 on 3 attempts"


def test_cancel_from_accepted_moves_notification_to_cancelled():
    # Arrange
    n = new_notification()

    # Act
    n.cancel()

    # Assert
    assert n.status is S.CANCELLED


def test_interrupt_from_sending_sets_failed_with_interrupted_reason():
    # Arrange
    n = notification_in(S.SENDING)

    # Act
    n.interrupt()

    # Assert
    assert n.status is S.FAILED
    assert n.failure_reason is FailureReason.INTERRUPTED


@pytest.mark.parametrize(
    ("detail", "expected_length"),
    [("x" * 199, 199), ("x" * 200, 200), ("x" * 201, 200), ("x" * 500, 200)],
    ids=["199", "200", "201", "500"],
)
def test_fail_with_long_detail_cuts_it_to_200_characters(detail, expected_length):
    # Arrange
    n = notification_in(S.SENDING)

    # Act
    n.fail(FailureReason.BAD_RESPONSE, detail)

    # Assert
    assert len(n.failure_detail) == expected_length


@pytest.mark.parametrize("detail", ["", None], ids=["empty-string", "none"])
def test_fail_without_detail_stores_none(detail):
    # Arrange
    n = notification_in(S.SENDING)

    # Act
    n.fail(FailureReason.TIMEOUT, detail)

    # Assert
    assert n.failure_detail is None


def test_commands_move_updated_at_forward_and_keep_created_at(monkeypatch):
    # Arrange: часы подменены, чтобы время не зависело от скорости машины
    first_moment = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    later_moment = first_moment + timedelta(seconds=5)
    monkeypatch.setattr(notification_module, "_now", lambda: first_moment)
    n = new_notification()
    monkeypatch.setattr(notification_module, "_now", lambda: later_moment)

    # Act
    n.start()

    # Assert
    assert n.created_at == first_moment
    assert n.updated_at == later_moment
    assert n.updated_at.utcoffset() == timedelta(0)


# --- таблица переходов: все 25 пар ---


def test_transition_table_matches_state_machine_doc():
    # Act
    actual = {(a, b) for a, targets in ALLOWED_TRANSITIONS.items() for b in targets}

    # Assert
    assert actual == EXPECTED_ALLOWED
    assert len(ALL) ** 2 - len(actual) == 21  # запрещено 21 из 25


@pytest.mark.parametrize("source", ALL)
@pytest.mark.parametrize("target", ALL)
def test_check_transition_for_every_pair_matches_documented_matrix(source, target):
    # Arrange
    n = notification_in(source)
    allowed = (source, target) in EXPECTED_ALLOWED

    # Act / Assert
    assert n.can_move_to(target) is allowed
    if allowed:
        n.check_transition(target)
    else:
        with pytest.raises(InvalidTransition):
            n.check_transition(target)
    assert n.status is source  # проверка ничего не меняет


# --- все команды из всех состояний ---

COMMANDS = {
    "start": (lambda n: n.start(), S.SENDING),
    "cancel": (lambda n: n.cancel(), S.CANCELLED),
    "deliver": (lambda n: n.deliver(), S.DELIVERED),
    "fail": (lambda n: n.fail(FailureReason.TIMEOUT, "late"), S.FAILED),
    "interrupt": (lambda n: n.interrupt(), S.FAILED),
}


@pytest.mark.parametrize("source", ALL)
@pytest.mark.parametrize("command", list(COMMANDS))
def test_command_from_every_state_moves_as_documented_or_is_rejected_unchanged(source, command):
    # Arrange
    run, target = COMMANDS[command]
    n = notification_in(source)
    reason_before, detail_before = n.failure_reason, n.failure_detail

    # Act / Assert
    if (source, target) in EXPECTED_ALLOWED:
        run(n)
        assert n.status is target
    else:
        with pytest.raises(InvalidTransition) as error:
            run(n)
        assert error.value.current_status == source.value
        assert error.value.requested_status == target.value
        assert error.value.notification_id == n.id
        assert n.status is source
        assert (n.failure_reason, n.failure_detail) == (reason_before, detail_before)


# --- правило живёт в Notification ---


@pytest.mark.parametrize("status", ALL)
def test_status_assignment_from_outside_raises_attribute_error(status):
    # Arrange
    n = new_notification()

    # Act / Assert
    with pytest.raises(AttributeError):
        n.status = status


@pytest.mark.parametrize("status", [S.ACCEPTED, S.SENDING, S.DELIVERED, S.CANCELLED])
def test_constructor_with_failure_reason_for_non_failed_status_raises_value_error(status):
    # Act / Assert
    with pytest.raises(ValueError):
        Notification(
            id="1", channel="log", recipient="r", message="m",
            status=status, failure_reason=FailureReason.TIMEOUT,
        )  # fmt: skip


@pytest.mark.parametrize("status", [S.ACCEPTED, S.SENDING, S.DELIVERED, S.CANCELLED])
def test_constructor_with_failure_detail_but_no_reason_raises_value_error(status):
    # Act / Assert
    with pytest.raises(ValueError):
        Notification(
            id="1", channel="log", recipient="r", message="m",
            status=status, failure_detail="orphan detail",
        )  # fmt: skip


def test_constructor_with_failed_status_and_no_reason_raises_value_error():
    # Act / Assert
    with pytest.raises(ValueError):
        Notification(id="1", channel="log", recipient="r", message="m", status=S.FAILED)


def test_constructor_restores_failed_notification_with_reason_and_detail():
    # Act
    n = Notification(
        id="1", channel="log", recipient="r", message="m",
        status=S.FAILED, failure_reason=FailureReason.TIMEOUT, failure_detail="late",
    )  # fmt: skip

    # Assert
    assert (n.status, n.failure_reason, n.failure_detail) == (
        S.FAILED,
        FailureReason.TIMEOUT,
        "late",
    )


@pytest.mark.parametrize("status", [S.ACCEPTED, S.SENDING, S.DELIVERED, S.CANCELLED])
def test_failure_reason_for_non_failed_states_is_none(status):
    # Act
    n = notification_in(status)

    # Assert
    assert n.failure_reason is None
