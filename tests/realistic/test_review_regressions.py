from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from agent.state import Blocker, BlockerKind, TaskStatus
from tests.realistic.runner import _failure_category


def _result(status: TaskStatus, blocker: Blocker | None) -> Any:
    return cast(
        Any,
        SimpleNamespace(
            state=SimpleNamespace(status=status, blocker=blocker),
            reason="stopped",
            runtime_blocked=True,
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
