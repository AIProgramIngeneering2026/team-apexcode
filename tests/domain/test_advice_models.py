"""Модели предложения и ошибки (ADR-0008): статус вычисляется, у ошибок есть коды API."""

from datetime import UTC, datetime

import pytest

from notify.api.errors import STATUS_BY_CODE, _domain_details
from notify.domain.advice import (
    AdviceAction,
    AdviceDecision,
    AdviceProposal,
    AdviceStatus,
    AdviceView,
    DecisionValue,
    Evidence,
)
from notify.domain.errors import (
    AdviceNotFound,
    AdvisorInvalidResponse,
    AdvisorTimeout,
    AdvisorUnavailable,
    DecisionConflict,
    NotificationNotAnalyzable,
    NotificationNotFinished,
    NotifyError,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def proposal() -> AdviceProposal:
    return AdviceProposal.create(
        "n-1", AdviceAction.CHECK_DELIVERY, "why", (Evidence("status", "failed"),), 0.8
    )


def test_view_without_decision_is_pending_decision():
    assert AdviceView(proposal()).status is AdviceStatus.PENDING_DECISION


@pytest.mark.parametrize(
    ("decision", "status"),
    [
        (DecisionValue.ACCEPTED, AdviceStatus.ACCEPTED),
        (DecisionValue.REJECTED, AdviceStatus.REJECTED),
    ],
)
def test_view_with_decision_has_matching_status(decision, status):
    view = AdviceView(proposal(), AdviceDecision(decision, "ok", NOW))

    assert view.status is status


def test_create_generates_unique_ids_and_utc_time():
    first, second = proposal(), proposal()

    assert first.id != second.id
    assert first.created_at.utcoffset().total_seconds() == 0


NEW_ERRORS = [
    (NotificationNotFinished("n", "sending"), "notification_not_finished", 409),
    (NotificationNotAnalyzable("n", "cancelled"), "notification_not_analyzable", 409),
    (AdviceNotFound(advice_id="a"), "advice_not_found", 404),
    (DecisionConflict("a", "n"), "decision_conflict", 409),
    (AdvisorTimeout(), "advisor_timeout", 504),
    (AdvisorUnavailable(), "advisor_unavailable", 502),
    (AdvisorInvalidResponse("forbidden_field"), "advisor_invalid_response", 502),
]


@pytest.mark.parametrize(("error", "code", "status"), NEW_ERRORS, ids=lambda v: str(v)[:30])
def test_error_has_machine_code_and_http_status(error, code, status):
    assert isinstance(error, NotifyError)
    assert error.code == code
    assert STATUS_BY_CODE[code] == status


def test_details_of_not_finished_name_notification_and_status():
    details = _domain_details(NotificationNotFinished("n-1", "sending"))

    assert details == {"notification_id": "n-1", "current_status": "sending"}


def test_details_of_advice_not_found_do_not_reveal_the_advice_id():
    assert _domain_details(AdviceNotFound(advice_id="secret-ish")) == {}
    assert _domain_details(AdviceNotFound(notification_id="n-1")) == {"notification_id": "n-1"}


def test_details_of_invalid_response_contain_violation_code_only():
    error = AdvisorInvalidResponse("evidence_mismatch")

    assert _domain_details(error) == {"violation": "evidence_mismatch"}
    assert "evidence_mismatch" not in str(error)  # текст ошибки не раскрывает детали ответа


def test_details_of_decision_conflict_name_advice():
    assert _domain_details(DecisionConflict("a-1", "n-1")) == {"advice_id": "a-1"}
