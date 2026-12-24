"""Контрактные тесты порта `AdviceRepository` на каждой реализации (ADR-0008)."""

from datetime import UTC, datetime, timedelta

import pytest

from notify.domain.advice import AdviceAction, AdviceProposal, AdviceStatus, DecisionValue, Evidence
from notify.domain.errors import AdviceNotFound, DecisionConflict
from notify.domain.notification import NotificationStatus as S
from tests.storage.helpers import new_notification, run_together, to_state

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)


def failed_job(repo, key="key-1") -> str:
    return to_state(repo, "failed", key=key, request_hash=f"hash-{key}")


def proposal(notification_id, **changes) -> AdviceProposal:
    values = {
        "action": AdviceAction.CHECK_DELIVERY,
        "reason": "Ответ получателя не получен.",
        "evidence": (Evidence("failure_reason", "receiver_error"),),
        "confidence": 0.8,
        "request_correlation_id": "req-analyze",
        "created_at": T0,
    }
    values.update(changes)
    return AdviceProposal.create(notification_id, **values)


# --- create / get ---


def test_create_new_proposal_is_pending_and_readable_by_id_and_notification(stores):
    repo, advice = stores
    notification_id = failed_job(repo)
    item = proposal(notification_id)

    result = advice.create(item)

    assert result.created is True
    assert result.view.status is AdviceStatus.PENDING_DECISION
    assert advice.get(item.id) == result.view
    assert advice.get_by_notification(notification_id) == result.view
    assert result.view.proposal == item


def test_evidence_values_of_any_scalar_type_and_unicode_survive_roundtrip(stores):
    repo, advice = stores
    evidence = (
        Evidence("failure_reason", "таймаут"),
        Evidence("attempts_count", 3),
        Evidence("attempts.0.status_code", None),
        Evidence("flag", True),
    )
    item = proposal(failed_job(repo), evidence=evidence)

    advice.create(item)

    assert advice.get(item.id).proposal.evidence == evidence
    assert type(advice.get(item.id).proposal.evidence[3].value) is bool


def test_request_correlation_id_and_creation_time_are_saved_in_utc(stores):
    repo, advice = stores
    item = proposal(failed_job(repo))

    advice.create(item)
    got = advice.get(item.id).proposal

    assert got.request_correlation_id == "req-analyze"
    assert got.created_at == T0
    assert got.created_at.utcoffset() == timedelta(0)
    assert got.confidence == 0.8


def test_create_second_proposal_for_same_notification_returns_first_and_keeps_one(stores):
    repo, advice = stores
    notification_id = failed_job(repo)
    first = advice.create(proposal(notification_id))

    second = advice.create(proposal(notification_id, action=AdviceAction.FIX_RECIPIENT))

    assert second.created is False
    assert second.view == first.view
    kept = advice.get_by_notification(notification_id).proposal
    assert kept.action is AdviceAction.CHECK_DELIVERY


def test_proposals_for_different_notifications_are_independent(stores):
    repo, advice = stores
    first = advice.create(proposal(failed_job(repo, "key-1")))
    second = advice.create(proposal(failed_job(repo, "key-2")))

    assert first.created and second.created
    assert first.view.proposal.id != second.view.proposal.id


@pytest.mark.parametrize("advice_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid", ""])
def test_get_unknown_or_malformed_advice_id_returns_none(stores, advice_id):
    _repo, advice = stores

    assert advice.get(advice_id) is None


def test_get_by_notification_without_proposal_returns_none(stores):
    repo, advice = stores

    assert advice.get_by_notification(failed_job(repo)) is None


# --- decide ---


def test_decide_saves_decision_comment_time_and_correlation_id(stores):
    repo, advice = stores
    item = proposal(failed_job(repo))
    advice.create(item)

    result = advice.decide(item.id, DecisionValue.ACCEPTED, "Сверю с журналом", T1, "req-decide")

    decision = result.view.decision
    assert result.created is True
    assert result.view.status is AdviceStatus.ACCEPTED
    assert (decision.decision, decision.comment) == (DecisionValue.ACCEPTED, "Сверю с журналом")
    assert (decision.decided_at, decision.correlation_id) == (T1, "req-decide")
    assert decision.decided_at.utcoffset() == timedelta(0)
    assert advice.get(item.id) == result.view
    assert advice.get_by_notification(item.notification_id) == result.view


def test_decide_does_not_change_proposal_part(stores):
    repo, advice = stores
    item = proposal(failed_job(repo))
    created = advice.create(item)

    after = advice.decide(item.id, DecisionValue.REJECTED, "Не нужно", T1, None).view

    assert after.proposal == created.view.proposal
    assert after.status is AdviceStatus.REJECTED


def test_decide_same_choice_and_comment_again_returns_saved_data_with_original_time(stores):
    repo, advice = stores
    item = proposal(failed_job(repo))
    advice.create(item)
    first = advice.decide(item.id, DecisionValue.ACCEPTED, "ок", T0, "req-1")

    again = advice.decide(item.id, DecisionValue.ACCEPTED, "ок", T1, "req-2")

    assert again.created is False
    assert again.view.decision == first.view.decision
    assert again.view.decision.decided_at == T0
    assert again.view.decision.correlation_id == "req-1"


@pytest.mark.parametrize(
    ("decision", "comment"),
    [(DecisionValue.REJECTED, "ок"), (DecisionValue.ACCEPTED, "иначе")],
    ids=["other-choice", "other-comment"],
)
def test_decide_with_other_choice_or_comment_raises_conflict_and_changes_nothing(
    stores, decision, comment
):
    repo, advice = stores
    item = proposal(failed_job(repo))
    advice.create(item)
    saved = advice.decide(item.id, DecisionValue.ACCEPTED, "ок", T0, None).view

    with pytest.raises(DecisionConflict) as error:
        advice.decide(item.id, decision, comment, T1, None)

    assert error.value.advice_id == item.id
    assert error.value.notification_id == item.notification_id
    assert advice.get(item.id) == saved


@pytest.mark.parametrize("advice_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid"])
def test_decide_for_unknown_proposal_raises_advice_not_found(stores, advice_id):
    _repo, advice = stores

    with pytest.raises(AdviceNotFound):
        advice.decide(advice_id, DecisionValue.ACCEPTED, "ок", T0, None)


def test_proposal_and_decision_do_not_touch_notification(stores):
    repo, advice = stores
    notification_id = failed_job(repo)
    before = repo.get(notification_id)
    attempts_before = repo.attempts(notification_id)
    item = proposal(notification_id)

    advice.create(item)
    advice.decide(item.id, DecisionValue.ACCEPTED, "ок", T0, None)

    after = repo.get(notification_id)
    assert (after.status, after.failure_reason, after.updated_at) == (
        S.FAILED,
        before.failure_reason,
        before.updated_at,
    )
    assert repo.attempts(notification_id) == attempts_before
    assert repo.list(None, 50, 0)[1] == 1


# --- гонки: победитель определяется хранилищем ---


def test_parallel_create_for_same_notification_makes_one_proposal(stores):
    repo, advice = stores
    notification_id = failed_job(repo)

    results = run_together(
        8, lambda _: advice.create(proposal(notification_id, reason="r"))
    )

    assert [result.created for result in results].count(True) == 1
    assert len({result.view.proposal.id for result in results}) == 1


def test_parallel_opposite_decisions_keep_exactly_one(stores):
    repo, advice = stores
    for round_number in range(10):
        item = proposal(failed_job(repo, f"key-{round_number}"))
        advice.create(item)

        def operation(index: int, item=item):
            choice = DecisionValue.ACCEPTED if index == 0 else DecisionValue.REJECTED
            try:
                return advice.decide(item.id, choice, f"comment-{index}", T1, None)
            except DecisionConflict:
                return None

        outcomes = run_together(2, operation)

        winners = [outcome for outcome in outcomes if outcome is not None]
        assert len(winners) == 1 and winners[0].created is True
        saved = advice.get(item.id).decision
        assert (saved.decision, saved.comment) == (
            winners[0].view.decision.decision,
            winners[0].view.decision.comment,
        )


def test_parallel_identical_decisions_create_one_and_replay_the_rest(stores):
    repo, advice = stores
    item = proposal(failed_job(repo))
    advice.create(item)

    results = run_together(
        6, lambda _: advice.decide(item.id, DecisionValue.ACCEPTED, "ок", T1, None)
    )

    assert [result.created for result in results].count(True) == 1
    assert len({result.view.decision.decided_at for result in results}) == 1


def test_helper_new_notification_is_importable():
    assert new_notification().id  # защита от случайного удаления общего помощника
