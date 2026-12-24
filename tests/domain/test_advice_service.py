"""AdviceService: порядок проверок, отказы агента, идемпотентность, неизменность Job."""

import threading
from datetime import UTC, datetime, timedelta

import pytest

from notify.adapters.mock_advisor import MockAdvisor
from notify.domain.advice import AdviceStatus
from notify.domain.advice_service import AdviceService
from notify.domain.errors import (
    AdviceNotFound,
    AdvisorInvalidResponse,
    AdvisorTimeout,
    AdvisorUnavailable,
    DecisionConflict,
    InvalidParams,
    NotificationNotAnalyzable,
    NotificationNotFinished,
    NotificationNotFound,
)
from notify.domain.failure import FailureReason as R
from notify.domain.notification import Notification
from notify.storage.memory import InMemoryAdviceRepository, InMemoryNotificationRepository
from tests.storage.helpers import failed_attempt, new_notification, ok_attempt, to_state

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def repo():
    return InMemoryNotificationRepository()


@pytest.fixture
def advice_repo():
    return InMemoryAdviceRepository()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def advisor():
    return MockAdvisor()


@pytest.fixture
def service(repo, advice_repo, advisor, clock):
    svc = AdviceService(repo, advice_repo, advisor, timeout=0.2, clock=clock)
    yield svc
    svc.close()


def failed_job(repo, reason=R.TIMEOUT, key="key-f") -> str:
    """Завершённое с ошибкой уведомление: захват и итог законными операциями репозитория."""
    created = repo.create(new_notification(channel="webhook"), key, f"hash-{key}").notification
    claimed = repo.claim(created.id)
    claimed.fail(reason, "gave up")
    assert repo.finish(claimed, (failed_attempt(reason, None),) * 3)
    return created.id


def delivered_job(repo, key="key-d") -> str:
    created = repo.create(new_notification(), key, f"hash-{key}").notification
    claimed = repo.claim(created.id)
    claimed.deliver()
    assert repo.finish(claimed, (ok_attempt(),))
    return created.id


def snapshot(repo, notification_id):
    n = repo.get(notification_id)
    return (n.status, n.failure_reason, n.failure_detail, n.updated_at, repo.attempts(n.id))


# --- анализ: обычный путь ---


def test_analyze_failed_notification_saves_pending_proposal_with_fact_from_job(
    repo, service, advice_repo
):
    notification_id = failed_job(repo)

    result = service.analyze(notification_id, "req-1")

    proposal = result.view.proposal
    assert result.created is True
    assert result.view.status is AdviceStatus.PENDING_DECISION
    assert proposal.notification_id == notification_id
    assert proposal.action.value == "check_delivery"
    assert [(e.field, e.value) for e in proposal.evidence] == [("failure_reason", "timeout")]
    assert proposal.request_correlation_id == "req-1"
    assert proposal.created_at == T0
    assert advice_repo.get_by_notification(notification_id) == result.view


def test_analyze_delivered_notification_gives_no_action(repo, service):
    result = service.analyze(delivered_job(repo))

    assert result.view.proposal.action.value == "no_action"


def test_analyze_twice_returns_same_proposal_and_calls_advisor_once(repo, service, advisor):
    notification_id = failed_job(repo)

    first = service.analyze(notification_id)
    second = service.analyze(notification_id)

    assert (first.created, second.created) == (True, False)
    assert second.view == first.view
    assert advisor.calls == 1


def test_analyze_gives_advisor_only_allowed_context(repo, service, advisor):
    n = new_notification(channel="webhook", recipient="https://x.org/?token=SECRET-1")
    n = Notification.create("webhook", "https://x.org/?token=SECRET-1", "SECRET-MSG-2")
    repo.create(n, "k", "h")
    claimed = repo.claim(n.id)
    claimed.fail(R.TIMEOUT, "gave up")
    repo.finish(claimed, (failed_attempt(R.TIMEOUT, None),))

    service.analyze(n.id)

    assert "SECRET" not in repr(advisor.contexts)
    assert set(advisor.contexts[0]) == {
        "channel", "status", "failure_reason", "failure_detail", "attempts_count", "attempts",
    }  # fmt: skip


# --- анализ: состояние Job проверяется до вызова агента ---


def test_analyze_unknown_notification_raises_not_found_without_calling_advisor(service, advisor):
    for notification_id in ("00000000-0000-0000-0000-000000000000", "not-a-uuid"):
        with pytest.raises(NotificationNotFound):
            service.analyze(notification_id)
    assert advisor.calls == 0


@pytest.mark.parametrize("state", ["accepted", "sending"])
def test_analyze_unfinished_notification_raises_not_finished_without_calling_advisor(
    repo, service, advisor, advice_repo, state
):
    notification_id = to_state(repo, state)

    with pytest.raises(NotificationNotFinished) as error:
        service.analyze(notification_id)

    assert error.value.current_status == state
    assert advisor.calls == 0
    assert advice_repo.get_by_notification(notification_id) is None


def test_analyze_cancelled_notification_raises_not_analyzable_without_calling_advisor(
    repo, service, advisor
):
    notification_id = to_state(repo, "cancelled")

    with pytest.raises(NotificationNotAnalyzable):
        service.analyze(notification_id)

    assert advisor.calls == 0


# --- анализ: отказы агента ничего не сохраняют, повтор разрешён ---


def test_analyze_when_advisor_times_out_raises_timeout_saves_nothing_and_allows_retry(
    repo, advice_repo
):
    release = threading.Event()
    advisor = MockAdvisor(script=[lambda ctx: release.wait(5) or {}])
    service = AdviceService(repo, advice_repo, advisor, timeout=0.05)
    notification_id = failed_job(repo)
    try:
        with pytest.raises(AdvisorTimeout):
            service.analyze(notification_id)
        assert advice_repo.get_by_notification(notification_id) is None

        release.set()
        retry = service.analyze(notification_id)  # сценарий исчерпан: правила по умолчанию
    finally:
        release.set()
        service.close()

    assert retry.created is True


def test_analyze_when_advisor_raises_timeout_error_maps_to_advisor_timeout(repo, advice_repo):
    service = AdviceService(repo, advice_repo, MockAdvisor(script=[TimeoutError()]))
    notification_id = failed_job(repo)

    with pytest.raises(AdvisorTimeout):
        service.analyze(notification_id)
    service.close()


def test_analyze_when_advisor_crashes_raises_unavailable_without_leaking_text(
    repo, service, advice_repo
):
    service._advisor = MockAdvisor(script=[RuntimeError("secret=SECRET-1")])
    notification_id = failed_job(repo)

    with pytest.raises(AdvisorUnavailable) as error:
        service.analyze(notification_id)

    assert "SECRET" not in str(error.value)
    assert advice_repo.get_by_notification(notification_id) is None


def test_analyze_with_invalid_answer_saves_nothing_and_correct_answer_is_saved_after(
    repo, advice_repo
):
    bad = {"action": "no_action", "reason": "r", "evidence": [], "confidence": 2}
    service = AdviceService(repo, advice_repo, MockAdvisor(script=[bad]))
    notification_id = failed_job(repo)

    with pytest.raises(AdvisorInvalidResponse):
        service.analyze(notification_id)
    assert advice_repo.get_by_notification(notification_id) is None

    assert service.analyze(notification_id).created is True
    service.close()


def test_analyze_when_advisor_changes_its_context_validation_still_uses_original(
    repo, advice_repo
):
    def tamper(context):
        context["failure_reason"] = "invented"
        return {
            "action": "check_delivery",
            "reason": "r",
            "evidence": [{"field": "failure_reason", "value": "invented"}],
            "confidence": 0.5,
        }

    service = AdviceService(repo, advice_repo, MockAdvisor(script=[tamper]))
    notification_id = failed_job(repo)

    with pytest.raises(AdvisorInvalidResponse) as error:
        service.analyze(notification_id)
    service.close()

    assert error.value.violation == "evidence_mismatch"


# --- Job не меняется ---


def test_analyze_and_decide_do_not_change_notification_or_attempts(repo, service):
    notification_id = failed_job(repo)
    before = snapshot(repo, notification_id)

    advice_id = service.analyze(notification_id).view.proposal.id
    service.decide(advice_id, "accepted", "Сверю с журналом провайдера")

    assert snapshot(repo, notification_id) == before
    assert repo.list(None, 50, 0)[1] == 1


# --- чтение ---


def test_get_returns_saved_proposal_with_decision(repo, service):
    notification_id = failed_job(repo)
    advice_id = service.analyze(notification_id).view.proposal.id
    service.decide(advice_id, "rejected", "Не нужно")

    view = service.get(notification_id)

    assert view.status is AdviceStatus.REJECTED
    assert view.decision.comment == "Не нужно"


def test_get_without_proposal_raises_advice_not_found_with_notification_id(repo, service):
    notification_id = failed_job(repo)

    with pytest.raises(AdviceNotFound) as error:
        service.get(notification_id)

    assert error.value.notification_id == notification_id


def test_get_unknown_notification_raises_not_found(service):
    with pytest.raises(NotificationNotFound):
        service.get("not-a-uuid")


# --- решение оператора ---


def test_decide_accepted_saves_stripped_comment_and_server_time(repo, service, clock):
    advice_id = service.analyze(failed_job(repo), "req-a").view.proposal.id
    clock.now = T0 + timedelta(minutes=5)

    result = service.decide(advice_id, "accepted", "  Сверю с журналом провайдера  ", "req-d")

    decision = result.view.decision
    assert result.created is True
    assert result.view.status is AdviceStatus.ACCEPTED
    assert decision.comment == "Сверю с журналом провайдера"
    assert decision.decided_at == T0 + timedelta(minutes=5)
    assert decision.correlation_id == "req-d"


def test_decide_repeat_returns_saved_decision_with_original_time(repo, service, clock):
    advice_id = service.analyze(failed_job(repo)).view.proposal.id
    first = service.decide(advice_id, "accepted", "ок")
    clock.now = T0 + timedelta(minutes=5)

    again = service.decide(advice_id, "accepted", " ок ")

    assert (first.created, again.created) == (True, False)
    assert again.view.decision == first.view.decision
    assert again.view.decision.decided_at == T0


@pytest.mark.parametrize(("decision", "comment"), [("rejected", "ок"), ("accepted", "иначе")])
def test_decide_with_other_choice_or_comment_raises_conflict_and_keeps_first(
    repo, service, decision, comment
):
    advice_id = service.analyze(failed_job(repo)).view.proposal.id
    service.decide(advice_id, "accepted", "ок")

    with pytest.raises(DecisionConflict):
        service.decide(advice_id, decision, comment)

    kept = service.get(service._advice.get(advice_id).proposal.notification_id).decision
    assert (kept.decision.value, kept.comment) == ("accepted", "ок")


@pytest.mark.parametrize(
    ("decision", "comment", "field"),
    [
        ("maybe", "ок", "decision"),
        (None, "ок", "decision"),
        ("accepted", "", "comment"),
        ("accepted", "   ", "comment"),
        ("accepted", None, "comment"),
        ("accepted", 5, "comment"),
        ("accepted", "x" * 1001, "comment"),
    ],
)
def test_decide_with_invalid_values_raises_invalid_params_naming_the_field(
    repo, service, advice_repo, decision, comment, field
):
    notification_id = failed_job(repo)
    advice_id = service.analyze(notification_id).view.proposal.id

    with pytest.raises(InvalidParams) as error:
        service.decide(advice_id, decision, comment)

    assert field in {item.field for item in error.value.fields}
    assert advice_repo.get(advice_id).decision is None


def test_decide_with_comment_of_1000_characters_is_accepted(repo, service):
    advice_id = service.analyze(failed_job(repo)).view.proposal.id

    assert service.decide(advice_id, "rejected", "я" * 1000).created is True


def test_decide_unknown_advice_raises_advice_not_found(service):
    for advice_id in ("00000000-0000-0000-0000-000000000000", "not-a-uuid"):
        with pytest.raises(AdviceNotFound):
            service.decide(advice_id, "accepted", "ок")


# --- конструктор ---


@pytest.mark.parametrize("kwargs", [{"timeout": 0}, {"timeout": -1}, {"max_workers": 0}])
def test_constructor_with_non_positive_setting_raises_value_error(
    repo, advice_repo, advisor, kwargs
):
    with pytest.raises(ValueError):
        AdviceService(repo, advice_repo, advisor, **kwargs)


def test_close_twice_does_not_raise(service, repo):
    service.analyze(failed_job(repo))

    service.close()
    service.close()
