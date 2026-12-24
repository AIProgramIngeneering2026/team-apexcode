"""Порт хранилища предложений и контракт агента: сигнатуры зафиксированы (ADR-0008)."""

import dataclasses
import inspect

import pytest

from notify.domain.advice import (
    AdviceAction,
    AdviceDecision,
    AdviceProposal,
    AdviceRepository,
    AdviceStatus,
    AdviceView,
    Advisor,
    CreateAdviceResult,
    DecideResult,
    DecisionValue,
)

# Метод → имена параметров без `self`. Менять только вместе с ADR-0008 и обеими реализациями.
EXPECTED = {
    "create": ["proposal"],
    "get": ["advice_id"],
    "get_by_notification": ["notification_id"],
    "decide": ["advice_id", "decision", "comment", "decided_at", "correlation_id"],
}


def public_methods() -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(member)
        for name, member in inspect.getmembers(AdviceRepository, inspect.isfunction)
        if not name.startswith("_")
    }


def test_advice_port_has_exactly_the_agreed_methods():
    assert set(public_methods()) == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_advice_port_method_parameters(name):
    assert list(public_methods()[name].parameters)[1:] == EXPECTED[name]


def test_advisor_port_has_single_advise_method_with_context_parameter():
    signature = inspect.signature(Advisor.advise)

    assert list(signature.parameters)[1:] == ["context"]


def test_action_list_is_closed_and_matches_documented_values():
    assert {item.value for item in AdviceAction} == {
        "check_delivery",
        "fix_recipient",
        "retry_with_new_key",
        "contact_receiver_owner",
        "escalate_internal",
        "no_action",
    }


@pytest.mark.parametrize(
    "result", [CreateAdviceResult, DecideResult, AdviceProposal, AdviceDecision, AdviceView]
)
def test_advice_dataclasses_are_frozen(result):
    assert result.__dataclass_params__.frozen is True
    assert dataclasses.is_dataclass(result)


def test_decision_values_are_accepted_and_rejected():
    assert {item.value for item in DecisionValue} == {"accepted", "rejected"}
    assert {item.value for item in AdviceStatus} == {"pending_decision", "accepted", "rejected"}
