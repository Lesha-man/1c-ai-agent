from __future__ import annotations

from scripts.run_realistic_luna_canary import _failure_reason_class


def test_realistic_wall_budget_reason_is_classified_safely() -> None:
    reason = (
        "realistic task end-to-end wall-time budget exhausted before workspace snapshot"
    )

    assert _failure_reason_class(reason) == "task-wall-budget"
