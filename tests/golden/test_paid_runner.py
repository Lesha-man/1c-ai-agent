from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from tests.golden.benchmark import BenchmarkError
from tests.golden.paid_runner import (
    BenchmarkRunMode,
    BenchmarkSelection,
    _select_tasks,
    benchmark_execution_succeeded,
)


def _task(task_id: str, eligibility: str = "supported") -> Mapping[str, Any]:
    return {"task_id": task_id, "eligibility": eligibility}


def _targeted_report(*, failed_gate: str | None = None) -> Any:
    gates = {
        "owned-cleanup": True,
        "protected-repository": True,
        "human-intervention": True,
        "no-unrelated-changes": True,
        "paid-budget-not-exhausted": True,
        "full-pack-release-mode": False,
    }
    if failed_gate is not None:
        gates[failed_gate] = False
    return SimpleNamespace(
        controls={
            "run_mode": BenchmarkRunMode.TARGETED.value,
            "paid_budget": {"exhausted": False},
        },
        tasks=(SimpleNamespace(verified_pass=True),),
        exit_gates=gates,
        passed=False,
    )


def test_targeted_execution_requires_all_development_safety_gates() -> None:
    assert benchmark_execution_succeeded(_targeted_report())
    for gate in (
        "owned-cleanup",
        "protected-repository",
        "human-intervention",
        "no-unrelated-changes",
        "paid-budget-not-exhausted",
    ):
        assert not benchmark_execution_succeeded(_targeted_report(failed_gate=gate))


def test_targeted_selection_is_exactly_one_supported_task() -> None:
    tasks = (
        _task("first"),
        _task("second"),
        _task("later", "not-supported-yet"),
    )

    selected = _select_tasks(
        tasks,
        BenchmarkSelection(BenchmarkRunMode.TARGETED, ("second",)),
    )

    assert [item["task_id"] for item in selected] == ["second"]


def test_unknown_or_ineligible_target_fails_before_execution() -> None:
    tasks = (_task("first"), _task("later", "not-supported-yet"))

    with pytest.raises(BenchmarkError, match="unknown Golden task"):
        _select_tasks(
            tasks,
            BenchmarkSelection(BenchmarkRunMode.TARGETED, ("missing",)),
        )
    with pytest.raises(BenchmarkError, match="not eligible"):
        _select_tasks(
            tasks,
            BenchmarkSelection(BenchmarkRunMode.TARGETED, ("later",)),
        )


def test_regression_subset_preserves_explicit_order_and_never_expands() -> None:
    tasks = (_task("first"), _task("second"), _task("third"))

    selected = _select_tasks(
        tasks,
        BenchmarkSelection(
            BenchmarkRunMode.REGRESSION_SUBSET,
            ("third", "first"),
        ),
    )

    assert [item["task_id"] for item in selected] == ["third", "first"]


def test_full_pack_is_explicitly_all_supported_tasks_only() -> None:
    tasks = (
        _task("first"),
        _task("later", "not-supported-yet"),
        _task("second"),
    )

    selected = _select_tasks(
        tasks,
        BenchmarkSelection(BenchmarkRunMode.FULL_PACK),
    )

    assert [item["task_id"] for item in selected] == ["first", "second"]


def test_selection_rejects_duplicate_or_oversized_subsets() -> None:
    with pytest.raises(ValueError, match="duplicates"):
        BenchmarkSelection(
            BenchmarkRunMode.REGRESSION_SUBSET,
            ("a", "a"),
        )
    with pytest.raises(ValueError, match="1..4"):
        BenchmarkSelection(
            BenchmarkRunMode.REGRESSION_SUBSET,
            ("a", "b", "c", "d", "e"),
        )
