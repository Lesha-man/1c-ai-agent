from __future__ import annotations

import pytest

from tests.golden.paid_budget import (
    PaidBudgetConfigurationError,
    PaidBudgetLedger,
    PaidModelBudget,
    activate_paid_budget,
    require_paid_budget_context,
)
from tools.model import ModelFinishReason, ModelTurnResult, ModelUsage


def _budget(
    *,
    turns: int = 2,
    input_tokens: int = 20,
    output_tokens: int = 10,
    input_per_call: int = 10,
    output_per_call: int = 5,
) -> PaidModelBudget:
    return PaidModelBudget(
        max_model_turns=turns,
        max_input_tokens=input_tokens,
        max_output_tokens=output_tokens,
        input_token_allowance_per_call=input_per_call,
        output_token_allowance_per_call=output_per_call,
    )


def _result(
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_input_tokens: int | None = None,
) -> ModelTurnResult:
    usage = None
    if input_tokens is not None or output_tokens is not None:
        total = (
            None if input_tokens is None or output_tokens is None else input_tokens + output_tokens
        )
        usage = ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total,
            cached_input_tokens=cached_input_tokens,
        )
    return ModelTurnResult._succeeded(
        duration_seconds=0.1,
        finish_reason=ModelFinishReason.STOP,
        structured_output_json="{}",
        tool_calls=(),
        usage=usage,
        provider_request_id="paid-budget-test",
    )


def _assign_attribute(target: object, name: str, value: object) -> None:
    setattr(target, name, value)


def test_budget_rejects_invalid_or_non_conservative_allowances() -> None:
    with pytest.raises(PaidBudgetConfigurationError, match="max_model_turns"):
        _budget(turns=0)
    with pytest.raises(PaidBudgetConfigurationError, match="input_token_allowance"):
        _budget(input_tokens=9, input_per_call=10)
    with pytest.raises(PaidBudgetConfigurationError, match="output_token_allowance"):
        _budget(output_tokens=4, output_per_call=5)


def test_active_budget_contract_is_not_normally_mutable() -> None:
    budget = _budget()
    ledger = PaidBudgetLedger(budget)

    with pytest.raises(AttributeError):
        _assign_attribute(ledger, "budget", _budget(turns=3))
    with pytest.raises(AttributeError):
        _assign_attribute(budget, "max_model_turns", 99)

    assert ledger.budget is budget
    assert ledger.budget.max_model_turns == 2


def test_exact_boundary_dispatches_then_prevents_next_call() -> None:
    ledger = PaidBudgetLedger(_budget())

    first = ledger.reserve("task-a")
    second = ledger.reserve("task-a")

    assert first is not None
    assert second is not None
    assert ledger.dispatched_calls == 2
    assert ledger.charged_input_tokens == 20
    assert ledger.charged_output_tokens == 10

    denied = ledger.reserve("task-a")
    assert denied is None
    assert ledger.prevented_calls == 1
    assert ledger.exhausted
    assert ledger.stop_reason == "max-model-turns"
    assert ledger.stop_task_id == "task-a"


def test_observed_usage_releases_unused_conservative_reservation() -> None:
    ledger = PaidBudgetLedger(
        _budget(
            turns=3,
            input_tokens=16,
            output_tokens=8,
            input_per_call=10,
            output_per_call=5,
        )
    )
    reservation = ledger.reserve("task-a")
    assert reservation is not None

    ledger.settle(reservation, _result(input_tokens=4, output_tokens=2))

    assert ledger.charged_input_tokens == 4
    assert ledger.charged_output_tokens == 2
    assert ledger.observed_input_tokens == 4
    assert ledger.observed_output_tokens == 2
    second = ledger.reserve("task-a")
    assert second is not None


def test_cached_input_never_discounts_conservative_budget_charging() -> None:
    ledger = PaidBudgetLedger(_budget(turns=3))
    reservation = ledger.reserve("task-a")
    assert reservation is not None

    ledger.settle(
        reservation,
        _result(input_tokens=8, output_tokens=2, cached_input_tokens=7),
    )

    assert ledger.observed_input_tokens == 8
    assert ledger.charged_input_tokens == 8


def test_unknown_usage_keeps_full_reservation_charged() -> None:
    ledger = PaidBudgetLedger(_budget(turns=3, input_tokens=15, output_tokens=8))
    reservation = ledger.reserve("task-a")
    assert reservation is not None

    ledger.settle(reservation, _result(input_tokens=None, output_tokens=None))

    assert ledger.charged_input_tokens == 10
    assert ledger.charged_output_tokens == 5
    assert ledger.reserve("task-a") is None
    assert ledger.stop_reason == "max-paid-input-tokens"


def test_provider_usage_above_allowance_invalidates_future_dispatch() -> None:
    ledger = PaidBudgetLedger(
        _budget(
            turns=3,
            input_tokens=30,
            output_tokens=20,
            input_per_call=10,
            output_per_call=5,
        )
    )
    reservation = ledger.reserve("task-a")
    assert reservation is not None

    ledger.settle(reservation, _result(input_tokens=11, output_tokens=3))

    assert ledger.exhausted
    assert ledger.provider_usage_exceeded_reservation
    assert ledger.stop_reason == "provider-usage-exceeded-conservative-reservation"
    assert ledger.reserve("task-a") is None
    assert ledger.prevented_calls == 1


def test_context_is_explicit_and_restored() -> None:
    ledger = PaidBudgetLedger(_budget())

    with pytest.raises(PaidBudgetConfigurationError, match="externally supplied"):
        require_paid_budget_context()

    with activate_paid_budget(ledger, "task-a") as context:
        assert require_paid_budget_context() is context
        assert context.ledger is ledger
        assert context.task_id == "task-a"

    with pytest.raises(PaidBudgetConfigurationError, match="externally supplied"):
        require_paid_budget_context()
