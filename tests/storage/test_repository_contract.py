"""Контрактные тесты порта `NotificationRepository`.

Идут по каждой реализации, подключённой в conftest.py (`impl_sql`, `impl_memory`):
обе обязаны вести себя одинаково (ADR-0004).
"""

from datetime import timedelta
from uuid import uuid4

import pytest

from notify.domain.errors import IdempotencyKeyConflict, InvalidTransition, NotificationNotFound
from notify.domain.failure import FailureReason
from notify.domain.notification import Notification
from notify.domain.notification import NotificationStatus as S
from tests.storage.helpers import (
    NOW,
    STATES,
    failed_attempt,
    new_notification,
    ok_attempt,
    to_state,
)

# --- create / get ---


def test_create_new_notification_is_created_and_readable(repo):
    n = new_notification()
    result = repo.create(n, "key-1", "hash-1")
    assert result.created is True
    assert result.notification.id == n.id

    got = repo.get(n.id)
    assert got is not None
    assert (got.id, got.channel, got.recipient, got.message, got.status) == (
        n.id,
        n.channel,
        n.recipient,
        n.message,
        S.ACCEPTED,
    )
    assert got.failure_reason is None and got.failure_detail is None
    assert got.created_at == n.created_at and got.updated_at == n.updated_at
    assert got.created_at.utcoffset() == timedelta(0)  # время с поясом UTC


@pytest.mark.parametrize("notification_id", [str(uuid4()), "not-a-uuid", "", "a" * 1000])
def test_get_unknown_and_malformed_id_return_none(repo, notification_id):
    assert repo.get(notification_id) is None


def test_create_same_key_same_hash_returns_existing_with_created_false(repo):
    first = repo.create(new_notification(), "key-1", "hash-1")
    second = repo.create(new_notification(), "key-1", "hash-1")
    assert second.created is False
    assert second.notification.id == first.notification.id
    assert repo.list(None, 50, 0)[1] == 1


def test_create_same_key_other_hash_raises_conflict_and_changes_nothing(repo):
    first = repo.create(new_notification(message="first"), "key-1", "hash-1")
    other = new_notification(message="second")
    with pytest.raises(IdempotencyKeyConflict):
        repo.create(other, "key-1", "hash-2")
    assert repo.get(other.id) is None
    assert repo.get(first.notification.id).message == "first"
    assert repo.list(None, 50, 0)[1] == 1


@pytest.mark.parametrize("state", STATES)
def test_create_same_key_returns_current_state_of_existing(repo, state):
    notification_id = to_state(repo, state, key="key-1", request_hash="hash-1")
    again = repo.create(new_notification(), "key-1", "hash-1")
    assert again.created is False
    assert again.notification.id == notification_id
    assert again.notification.status is S(state)


def test_different_keys_create_different_notifications(repo):
    first = repo.create(new_notification(), "key-1", "hash-1")
    second = repo.create(new_notification(), "key-2", "hash-1")
    assert first.created and second.created
    assert first.notification.id != second.notification.id


def test_request_correlation_id_is_saved_and_restored(repo):
    n = Notification.create("log", "ops-team", "hello", request_correlation_id="req-create")
    result = repo.create(n, "key-corr", "hash-corr")
    assert result.notification.request_correlation_id == "req-create"
    assert repo.get(n.id).request_correlation_id == "req-create"
    assert repo.list_accepted(10)[0].request_correlation_id == "req-create"
    claimed = repo.claim(n.id)
    assert claimed.request_correlation_id == "req-create"


def test_request_correlation_id_is_none_when_not_given(repo):
    n = new_notification()
    repo.create(n, "key-none", "hash-none")
    assert repo.get(n.id).request_correlation_id is None


def test_idempotent_repeat_keeps_original_request_correlation_id(repo):
    first = Notification.create("log", "r", "m", request_correlation_id="req-1")
    repo.create(first, "key-1", "hash-1")
    again = Notification.create("log", "r", "m", request_correlation_id="req-2")
    result = repo.create(again, "key-1", "hash-1")
    assert result.created is False
    assert result.notification.request_correlation_id == "req-1"


# --- cancel ---


def test_cancel_accepted_becomes_cancelled(repo):
    notification_id = to_state(repo, "accepted")
    cancelled = repo.cancel(notification_id)
    assert cancelled.status is S.CANCELLED
    got = repo.get(notification_id)
    assert got.status is S.CANCELLED
    assert got.updated_at >= got.created_at


@pytest.mark.parametrize("state", ["sending", "delivered", "failed", "cancelled"])
def test_cancel_from_other_states_raises_invalid_transition(repo, state):
    notification_id = to_state(repo, state)
    before = repo.get(notification_id)
    with pytest.raises(InvalidTransition) as error:
        repo.cancel(notification_id)
    assert error.value.current_status == state
    assert error.value.requested_status == "cancelled"
    assert error.value.notification_id == notification_id
    after = repo.get(notification_id)
    assert (after.status, after.failure_reason, after.updated_at) == (
        before.status,
        before.failure_reason,
        before.updated_at,
    )


@pytest.mark.parametrize("notification_id", [str(uuid4()), "not-a-uuid"])
def test_cancel_unknown_id_raises_not_found(repo, notification_id):
    with pytest.raises(NotificationNotFound) as error:
        repo.cancel(notification_id)
    assert error.value.notification_id == notification_id


# --- claim / finish ---


def test_claim_moves_accepted_to_sending(repo):
    notification_id = to_state(repo, "accepted")
    claimed = repo.claim(notification_id)
    assert claimed is not None
    assert (claimed.id, claimed.status) == (notification_id, S.SENDING)
    assert repo.get(notification_id).status is S.SENDING


def test_claim_twice_returns_none_second_time(repo):
    notification_id = to_state(repo, "accepted")
    assert repo.claim(notification_id) is not None
    assert repo.claim(notification_id) is None
    assert repo.get(notification_id).status is S.SENDING


def test_claim_cancelled_returns_none(repo):
    notification_id = to_state(repo, "cancelled")
    assert repo.claim(notification_id) is None
    assert repo.get(notification_id).status is S.CANCELLED


@pytest.mark.parametrize("notification_id", [str(uuid4()), "not-a-uuid"])
def test_claim_unknown_returns_none(repo, notification_id):
    assert repo.claim(notification_id) is None


def test_finish_delivered_saves_status_and_attempts(repo):
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.deliver()
    assert repo.finish(claimed, (ok_attempt(200),)) is True

    got = repo.get(notification_id)
    assert (got.status, got.failure_reason, got.failure_detail) == (S.DELIVERED, None, None)
    assert got.updated_at == claimed.updated_at
    assert repo.attempts(notification_id) == (ok_attempt(200),)


def test_finish_failed_saves_reason_detail_and_all_attempts(repo):
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.fail(FailureReason.RECEIVER_ERROR, "503 on 3 attempts")
    attempts = (failed_attempt(),) * 3
    assert repo.finish(claimed, attempts) is True

    got = repo.get(notification_id)
    assert got.status is S.FAILED
    assert got.failure_reason is FailureReason.RECEIVER_ERROR
    assert got.failure_detail == "503 on 3 attempts"
    assert repo.attempts(notification_id) == attempts


def test_finish_failed_without_attempts_is_allowed(repo):
    """invalid_params и internal_error приходят без попыток."""
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.fail(FailureReason.INTERNAL_ERROR, "channel not registered")
    assert repo.finish(claimed, ()) is True
    assert repo.get(notification_id).failure_detail == "channel not registered"
    assert repo.attempts(notification_id) == ()


def test_finish_twice_returns_false_and_does_not_duplicate_attempts(repo):
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.deliver()
    assert repo.finish(claimed, (ok_attempt(),)) is True
    assert repo.finish(claimed, (ok_attempt(),)) is False
    assert len(repo.attempts(notification_id)) == 1
    assert repo.get(notification_id).status is S.DELIVERED


def test_finish_when_not_sending_returns_false_and_writes_nothing(repo):
    notification_id = to_state(repo, "accepted")
    ghost = Notification(id=notification_id, channel="log", recipient="ops-team", message="hello")
    ghost.start()
    ghost.deliver()
    assert repo.finish(ghost, (ok_attempt(),)) is False
    assert repo.get(notification_id).status is S.ACCEPTED
    assert repo.attempts(notification_id) == ()


def test_finish_for_unknown_id_returns_false(repo):
    ghost = new_notification()
    ghost.start()
    ghost.deliver()
    assert repo.finish(ghost, (ok_attempt(),)) is False
    assert repo.get(ghost.id) is None


def test_finish_rejects_delivered_without_successful_attempt(repo):
    """Н46: «доставлено» без успешной последней попытки записать нельзя."""
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.deliver()
    for attempts in ((), (failed_attempt(),)):
        with pytest.raises(ValueError):
            repo.finish(claimed, attempts)
    assert repo.get(notification_id).status is S.SENDING
    assert repo.attempts(notification_id) == ()


def test_finish_rejects_notification_not_in_final_state(repo):
    notification_id = to_state(repo, "sending")
    still_sending = repo.get(notification_id)
    with pytest.raises(ValueError):
        repo.finish(still_sending, (ok_attempt(),))
    assert repo.get(notification_id).status is S.SENDING


def test_attempts_keep_execution_order(repo):
    notification_id = to_state(repo, "sending")
    claimed = repo.get(notification_id)
    claimed.fail(FailureReason.RECEIVER_ERROR, "gave up")
    attempts = (
        failed_attempt(FailureReason.TIMEOUT, None),
        failed_attempt(FailureReason.BAD_RESPONSE, None),
        failed_attempt(FailureReason.RECEIVER_ERROR, 503),
    )
    assert repo.finish(claimed, attempts) is True
    assert repo.attempts(notification_id) == attempts


def test_attempts_of_unknown_or_fresh_notification_are_empty(repo):
    assert repo.attempts(str(uuid4())) == ()
    assert repo.attempts(to_state(repo, "accepted")) == ()


# --- list / list_accepted / ping ---


def create_many(repo, count: int) -> list[str]:
    """Создаёт `count` уведомлений с возрастающим created_at; возвращает id в порядке создания."""
    ids = []
    for index in range(count):
        n = new_notification(created_at=NOW + timedelta(seconds=index))
        ids.append(repo.create(n, f"key-{index}", f"hash-{index}").notification.id)
    return ids


def test_list_returns_newest_first_with_total(repo):
    ids = create_many(repo, 3)
    items, total = repo.list(None, 50, 0)
    assert [n.id for n in items] == ids[::-1]
    assert total == 3


def test_list_of_empty_repository(repo):
    assert repo.list(None, 50, 0) == ([], 0)


def test_list_filters_by_status_and_total_follows_filter(repo):
    ids = create_many(repo, 3)
    repo.cancel(ids[1])
    cancelled, cancelled_total = repo.list(S.CANCELLED, 50, 0)
    accepted, accepted_total = repo.list(S.ACCEPTED, 50, 0)
    assert [n.id for n in cancelled] == [ids[1]] and cancelled_total == 1
    assert [n.id for n in accepted] == [ids[2], ids[0]] and accepted_total == 2
    assert repo.list(S.DELIVERED, 50, 0) == ([], 0)


def test_list_pagination_limit_and_offset(repo):
    ids = create_many(repo, 5)
    newest_first = ids[::-1]
    assert [n.id for n in repo.list(None, 2, 0)[0]] == newest_first[:2]
    assert [n.id for n in repo.list(None, 2, 2)[0]] == newest_first[2:4]
    assert [n.id for n in repo.list(None, 2, 4)[0]] == newest_first[4:]
    items, total = repo.list(None, 2, 10)
    assert items == [] and total == 5  # total не зависит от limit и offset


def test_list_accepted_in_creation_order_and_respects_limit(repo):
    ids = create_many(repo, 4)
    repo.cancel(ids[1])
    assert repo.claim(ids[2]) is not None
    assert [n.id for n in repo.list_accepted(10)] == [ids[0], ids[3]]
    assert [n.id for n in repo.list_accepted(1)] == [ids[0]]


def test_ping_is_true(repo):
    assert repo.ping() is True
