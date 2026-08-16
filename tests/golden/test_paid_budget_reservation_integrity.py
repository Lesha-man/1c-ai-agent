from __future__ import annotations

import pytest

from tests.golden.paid_budget import (
    PaidBudgetLedger,
    PaidBudgetReservation,
    PaidModelBudget,
)
from tools.model import ModelFinishReason, ModelTurnResult, ModelUsage


def _result(input_tokens: int, output_tokens: int) -> ModelTurnResult:
    return ModelTurnResult._succeeded(
        duration_seconds=0.1,
        finish_reason=ModelFinishReason.STOP,
        structured_output_json="{}",
        tool_calls=(),
        usage=ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        ),
        provider_request_id="reservation-integrity-test",
    )


def test_forged_reservation_cannot_change_paid_budget_accounting() -> None:
    ledger = PaidBudgetLedger(
        PaidModelBudget(
            max_model_turns=2,
            max_input_tokens=20,
            max_output_tokens=10,
            input_token_allowance_per_call=10,
            output_token_allowance_per_call=5,
        )
    )
    reservation = ledger.reserve("task-a")
    assert reservation is not None
    forged = PaidBudgetReservation(
        reservation.reservation_id,
        reservation.task_id,
        input_tokens=1_000,
        output_tokens=1_000,
    )

    with pytest.raises(RuntimeError, match="does not match the active reservation"):
        ledger.settle(forged, _result(0, 0))

    assert ledger.charged_input_tokens == 10
    assert ledger.charged_output_tokens == 5
    assert ledger.snapshot()["open_reservations"] == 1

    ledger.settle(reservation, _result(4, 2))

    assert ledger.charged_input_tokens == 4
    assert ledger.charged_output_tokens == 2
    assert ledger.snapshot()["open_reservations"] == 0
