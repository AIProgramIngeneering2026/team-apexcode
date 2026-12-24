"""Проверка ответа агента (ADR-0008): схема, действие, уверенность, совпадение фактов."""

import copy
import math

import pytest

from notify.domain.advice import AdviceAction, Evidence
from notify.domain.advice_logic import build_context, validate_advice
from notify.domain.errors import AdvisorInvalidResponse
from notify.domain.failure import FailureReason
from notify.domain.notification import Notification
from tests.storage.helpers import failed_attempt, ok_attempt


def failed_context(reason=FailureReason.TIMEOUT, attempts=3):
    n = Notification.create("webhook", "https://example.org/hook", "hi")
    n.start()
    n.fail(reason, "detail")
    return build_context(n, (failed_attempt(reason, None),) * attempts)


def delivered_context():
    n = Notification.create("log", "ops", "hi")
    n.start()
    n.deliver()
    return build_context(n, (ok_attempt(),))


def good() -> dict:
    return {
        "action": "check_delivery",
        "reason": "Ответ провайдера не получен. Перед повтором стоит сверить доставку.",
        "evidence": [{"field": "failure_reason", "value": "timeout"}],
        "confidence": 0.8,
    }


def violation_of(raw, context=None, status="failed") -> str:
    with pytest.raises(AdvisorInvalidResponse) as error:
        validate_advice(raw, context or failed_context(), status)
    return error.value.violation


def test_valid_advice_is_accepted_and_normalized():
    result = validate_advice(good(), failed_context(), "failed")

    assert result.action is AdviceAction.CHECK_DELIVERY
    assert result.evidence == (Evidence("failure_reason", "timeout"),)
    assert result.confidence == 0.8


def test_valid_advice_strips_reason_and_accepts_nested_evidence_path():
    raw = good()
    raw["reason"] = "  причина  "
    raw["evidence"] = [
        {"field": "attempts.2.reason", "value": "timeout"},
        {"field": "attempts_count", "value": 3},
        {"field": "attempts.0.status_code", "value": None},
    ]

    result = validate_advice(raw, failed_context(), "failed")

    assert result.reason == "причина"
    assert len(result.evidence) == 3


@pytest.mark.parametrize("confidence", [0, 1, 0.0, 1.0, 0.5])
def test_confidence_inside_range_is_accepted_as_float(confidence):
    raw = good() | {"confidence": confidence}

    assert validate_advice(raw, failed_context(), "failed").confidence == float(confidence)


def test_delivered_notification_accepts_no_action():
    raw = {
        "action": "no_action",
        "reason": "Доставлено.",
        "evidence": [{"field": "status", "value": "delivered"}],
        "confidence": 1,
    }

    assert validate_advice(raw, delivered_context(), "delivered").action is AdviceAction.NO_ACTION


@pytest.mark.parametrize("raw", [[], "text", None, 5, [good()]], ids=repr)
def test_not_an_object_is_rejected(raw):
    assert violation_of(raw) == "not_an_object"


@pytest.mark.parametrize(
    "extra",
    [
        {"decision": "accepted"},
        {"status": "accepted"},
        {"comment": "ok"},
        {"operator_decision": {"decision": "accepted"}},
        {"auto_confirm": True},
    ],
    ids=lambda e: next(iter(e)),
)
def test_extra_field_such_as_operator_decision_is_rejected(extra):
    assert violation_of(good() | extra) == "forbidden_field"


@pytest.mark.parametrize("key", ["action", "reason", "evidence", "confidence"])
def test_missing_field_is_rejected(key):
    raw = good()
    del raw[key]

    assert violation_of(raw) == "missing_field"


@pytest.mark.parametrize("action", ["launch_missiles", "", None, 5, ["check_delivery"]], ids=repr)
def test_action_outside_closed_list_is_rejected(action):
    assert violation_of(good() | {"action": action}) == "unknown_action"


def test_action_not_allowed_for_delivered_status_is_rejected():
    raw = good() | {"evidence": [{"field": "status", "value": "delivered"}]}

    assert violation_of(raw, delivered_context(), "delivered") == "action_not_allowed_for_status"


@pytest.mark.parametrize("reason", ["", "   ", None, 5, ["x"]], ids=repr)
def test_empty_or_non_string_reason_is_rejected(reason):
    assert violation_of(good() | {"reason": reason}) == "empty_reason"


def test_reason_longer_than_500_is_rejected_and_exactly_500_is_accepted():
    assert violation_of(good() | {"reason": "x" * 501}) == "reason_too_long"
    assert validate_advice(good() | {"reason": "x" * 500}, failed_context(), "failed")


@pytest.mark.parametrize(
    "evidence",
    [
        [],
        "failure_reason",
        None,
        [{"field": "status", "value": "failed"}] * 11,
        [{"field": "status"}],
        [{"value": "failed"}],
        [{"field": 5, "value": "failed"}],
        [{"field": "status", "value": "failed", "extra": 1}],
        ["status"],
    ],
    ids=["empty", "string", "none", "eleven", "no-value", "no-field", "int-field", "extra", "str"],
)
def test_malformed_evidence_is_rejected(evidence):
    assert violation_of(good() | {"evidence": evidence}) == "bad_evidence"


@pytest.mark.parametrize(
    "item",
    [
        {"field": "recipient", "value": "https://example.org/hook"},
        {"field": "failure_reason", "value": "receiver_error"},
        {"field": "attempts_count", "value": 4},
        {"field": "attempts.7.reason", "value": "timeout"},
        {"field": "attempts_count", "value": "3"},
        {"field": "attempts_count", "value": 3.0},
        {"field": "attempts", "value": []},
    ],
    ids=["no-such-field", "wrong-value", "wrong-number", "no-such-attempt", "str-vs-int",
         "float-vs-int", "non-scalar"],
)  # fmt: skip
def test_invented_fact_is_rejected(item):
    assert violation_of(good() | {"evidence": [item]}) == "evidence_mismatch"


def test_one_invented_fact_among_true_ones_rejects_whole_answer():
    evidence = [
        {"field": "failure_reason", "value": "timeout"},
        {"field": "attempts_count", "value": 99},
    ]

    assert violation_of(good() | {"evidence": evidence}) == "evidence_mismatch"


def test_boolean_is_not_equal_to_integer_in_evidence():
    context = failed_context(attempts=1)

    raw = good() | {"evidence": [{"field": "attempts_count", "value": True}]}

    assert violation_of(raw, context) == "evidence_mismatch"


@pytest.mark.parametrize(
    "confidence",
    [1.5, 1.0001, -0.1, -1, 2, True, False, "0.8", None, [0.8], math.nan, math.inf, -math.inf],
    ids=repr,
)
def test_confidence_outside_range_or_not_a_number_is_rejected(confidence):
    assert violation_of(good() | {"confidence": confidence}) == "bad_confidence"


def test_validation_does_not_modify_the_answer_or_context():
    raw, context = good(), failed_context()
    raw_before, context_before = copy.deepcopy(raw), copy.deepcopy(context)

    validate_advice(raw, context, "failed")

    assert raw == raw_before
    assert context == context_before
