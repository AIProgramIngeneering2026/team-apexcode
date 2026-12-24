"""Mock-агент: правила по умолчанию и сценарий для тестов (ADR-0008)."""

import pytest

from notify.adapters.mock_advisor import MockAdvisor
from notify.domain.advice_logic import build_context, validate_advice
from notify.domain.failure import FailureReason as R
from notify.domain.notification import Notification
from tests.storage.helpers import failed_attempt, ok_attempt


def context_for(reason: R | None):
    n = Notification.create("webhook", "https://example.org/hook", "hi")
    n.start()
    if reason is None:
        n.deliver()
        return build_context(n, (ok_attempt(),)), "delivered"
    n.fail(reason, "detail")
    # `interrupted` ставит восстановление: у такого уведомления попыток может не быть
    attempts = () if reason is R.INTERRUPTED else (failed_attempt(reason, None),)
    return build_context(n, attempts), "failed"


EXPECTED = {
    None: "no_action",
    R.TIMEOUT: "check_delivery",
    R.BAD_RESPONSE: "check_delivery",
    R.INTERRUPTED: "check_delivery",
    R.REJECTED_BY_RECEIVER: "fix_recipient",
    R.INVALID_PARAMS: "fix_recipient",
    R.RECEIVER_ERROR: "contact_receiver_owner",
    R.INTERNAL_ERROR: "escalate_internal",
}


@pytest.mark.parametrize("reason", list(EXPECTED), ids=str)
def test_default_answer_passes_validation_and_gives_expected_action(reason):
    context, status = context_for(reason)

    raw = MockAdvisor().advise(context)

    assert validate_advice(raw, context, status).action.value == EXPECTED[reason]


def test_default_answer_uses_a_fact_from_the_context():
    context, _ = context_for(R.TIMEOUT)

    raw = MockAdvisor().advise(context)

    assert raw["evidence"] == [{"field": "failure_reason", "value": "timeout"}]


def test_calls_and_contexts_are_recorded_as_copies():
    advisor = MockAdvisor()
    context, _ = context_for(R.TIMEOUT)

    advisor.advise(context)
    context["status"] = "changed"

    assert advisor.calls == 1
    assert advisor.contexts[0]["status"] == "failed"


def test_script_items_are_used_in_order_then_default_rules_return():
    context, _ = context_for(R.TIMEOUT)
    custom = {"action": "no_action", "reason": "r", "evidence": [], "confidence": 0.1}
    advisor = MockAdvisor(script=[custom, lambda ctx: {"seen": ctx["status"]}])

    first = advisor.advise(context)
    second = advisor.advise(context)
    third = advisor.advise(context)

    assert first == custom
    assert second == {"seen": "failed"}
    assert third["action"] == "check_delivery"


def test_script_exception_instance_and_class_are_raised():
    context, _ = context_for(R.TIMEOUT)
    advisor = MockAdvisor(script=[RuntimeError("boom"), TimeoutError])

    with pytest.raises(RuntimeError):
        advisor.advise(context)
    with pytest.raises(TimeoutError):
        advisor.advise(context)
    assert advisor.advise(context)["action"] == "check_delivery"


def test_script_dict_is_returned_as_a_copy():
    context, _ = context_for(R.TIMEOUT)
    item = {"action": "x"}
    advisor = MockAdvisor(script=[item])

    advisor.advise(context)["action"] = "changed"

    assert item["action"] == "x"
