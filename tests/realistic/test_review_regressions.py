from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from agent.state import Blocker, BlockerKind, TaskStatus
from tests.realistic.runner import _failure_category
from tests.realistic.verification import TEST_ORACLE_MISMATCH_REASON


def _result(
    status: TaskStatus,
    blocker: Blocker | None,
    *,
    runtime_blocked: bool = True,
    reason: str = "stopped",
) -> Any:
    return cast(
        Any,
        SimpleNamespace(
            state=SimpleNamespace(status=status, blocker=blocker),
            reason=reason,
            runtime_blocked=runtime_blocked,
        ),
    )


def test_needs_human_safety_boundary_is_not_reported_as_unsupported_breadth() -> None:
    result = _result(
        TaskStatus.NEEDS_HUMAN,
        Blocker(BlockerKind.SAFETY_BOUNDARY, "manual safety decision required"),
    )

    assert _failure_category(result, False, False, False) == "safety-boundary"


def test_unsupported_capability_keeps_breadth_category() -> None:
    result = _result(
        TaskStatus.UNSUPPORTED,
        Blocker(BlockerKind.UNSUPPORTED_CAPABILITY, "capability is unsupported"),
    )

    assert _failure_category(result, False, False, False) == "unsupported-breadth"


def test_needs_human_requirement_is_its_own_category() -> None:
    result = _result(
        TaskStatus.NEEDS_HUMAN,
        Blocker(BlockerKind.AMBIGUOUS_REQUIREMENT, "requirement needs clarification"),
    )

    assert _failure_category(result, False, False, False) == "needs-human"


def test_stale_test_infobase_is_a_product_bug_not_an_upstream_tool_failure() -> None:
    result = _result(TaskStatus.COMPLETED, None, runtime_blocked=False)

    assert (
        _failure_category(
            result,
            False,
            True,
            False,
            TEST_ORACLE_MISMATCH_REASON,
        )
        == "product-bug"
    )


def test_external_dependency_is_reported_as_upstream_tool() -> None:
    result = _result(
        TaskStatus.BLOCKED,
        Blocker(BlockerKind.EXTERNAL_DEPENDENCY, "provider transport is unavailable"),
    )

    assert _failure_category(result, False, False, False) == "upstream-tool"


def test_missing_prerequisite_is_reported_as_benchmark_environment() -> None:
    result = _result(
        TaskStatus.BLOCKED,
        Blocker(BlockerKind.MISSING_PREREQUISITE, "trusted input is unavailable"),
    )

    assert _failure_category(result, False, False, False) == "benchmark-environment"


def test_wall_budget_expiry_is_not_reported_as_a_product_bug() -> None:
    result = _result(
        TaskStatus.CANCELLED,
        None,
        reason="realistic task wall-time budget exhausted",
    )

    assert _failure_category(result, False, False, False) == "benchmark-environment"


def test_protected_repository_change_is_a_safety_boundary_failure() -> None:
    result = _result(TaskStatus.COMPLETED, None, runtime_blocked=False)

    assert (
        _failure_category(
            result,
            False,
            True,
            True,
            protection_ok=False,
        )
        == "safety-boundary"
    )


def test_provider_close_failure_is_an_upstream_tool_failure() -> None:
    result = _result(TaskStatus.COMPLETED, None, runtime_blocked=False)

    assert (
        _failure_category(
            result,
            False,
            True,
            True,
            close_error="product provider close failed: RuntimeError",
        )
        == "upstream-tool"
    )
