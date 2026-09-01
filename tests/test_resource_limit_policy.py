from __future__ import annotations

import pytest

from agent._orchestrator_stop import _RepairStopMixin
from agent._orchestrator_types import OrchestrationDecision
from agent._planner_context import FollowUpEvidence, _should_offer_follow_up_tools
from agent._planner_types import PlannerBudget
from agent.resource_limits import (
    ResourceLimitMode,
    current_resource_limit_mode,
    graceful_resource_limits_enabled,
    is_soft_resource_limit_reason,
    resource_limit_mode,
)
from agent.runtime import RuntimeRunResult
from agent.state import BlockerKind, TaskState, TaskStatus
from cli import EXIT_BLOCKED, _exit_code, _normalize_graceful_limit_result

NOW = "2026-09-01T00:00:00Z"


class _StopHarness(_RepairStopMixin):
    def __init__(self) -> None:
        self._workspace = object()  # type: ignore[assignment]


def _verifying_state() -> TaskState:
    state = TaskState.create(task_id="task-limit-001", goal="bounded repair", created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = state.transition(TaskStatus.EXECUTING, updated_at=NOW)
    return state.transition(TaskStatus.VERIFYING, updated_at=NOW)


def test_resource_limit_mode_is_strict_by_default_and_scoped() -> None:
    assert current_resource_limit_mode() is ResourceLimitMode.STRICT
    assert not graceful_resource_limits_enabled()

    with resource_limit_mode(ResourceLimitMode.GRACEFUL):
        assert current_resource_limit_mode() is ResourceLimitMode.GRACEFUL
        assert graceful_resource_limits_enabled()

    assert current_resource_limit_mode() is ResourceLimitMode.STRICT


@pytest.mark.parametrize(
    "reason",
    [
        "planner model-turn budget exhausted before final decision",
        "planner source follow-up call budget exhausted",
        "repair model-turn budget exhausted",
        "repair loop time budget exhausted after verification",
        "verification-only rerun budget exhausted",
        "attempt budget exhausted",
        "runtime cycle budget exhausted before a terminal outcome",
    ],
)
def test_known_resource_limit_reasons_are_soft_classified(reason: str) -> None:
    assert is_soft_resource_limit_reason(reason)


def test_safety_failure_is_not_soft_classified() -> None:
    assert not is_soft_resource_limit_reason(
        "disposable TEST reconciliation did not resolve unknown mutation"
    )


def test_planner_keeps_strict_followups_in_tests() -> None:
    budget = PlannerBudget(max_model_turns=3, max_follow_up_calls=2, max_follow_up_evidence_chars=8)
    assert _should_offer_follow_up_tools(3, budget, ())


def test_planner_graceful_mode_reserves_the_final_turn_for_a_decision() -> None:
    budget = PlannerBudget(max_model_turns=3, max_follow_up_calls=2, max_follow_up_evidence_chars=8)
    with resource_limit_mode(ResourceLimitMode.GRACEFUL):
        assert not _should_offer_follow_up_tools(3, budget, ())
        assert not _should_offer_follow_up_tools(
            2,
            budget,
            (
                FollowUpEvidence("a", "1234", "test"),
                FollowUpEvidence("b", "5678", "test"),
            ),
        )


@pytest.mark.asyncio
async def test_strict_repair_limit_preserves_existing_fail_closed_behavior() -> None:
    result = await _StopHarness()._fail(
        _verifying_state(),
        "repair model-turn budget exhausted",
        now=NOW,
        report=None,
    )

    assert result.decision is OrchestrationDecision.FAILED
    assert result.state.status is TaskStatus.FAILED


@pytest.mark.asyncio
async def test_graceful_repair_limit_yields_without_turning_task_terminal() -> None:
    with resource_limit_mode(ResourceLimitMode.GRACEFUL):
        result = await _StopHarness()._fail(
            _verifying_state(),
            "repair model-turn budget exhausted",
            now=NOW,
            report=None,
        )

    assert result.decision is OrchestrationDecision.NEEDS_HUMAN
    assert result.state.status is TaskStatus.NEEDS_HUMAN
    assert result.state.failure is None
    assert result.state.blocker is not None
    assert result.state.blocker.kind is BlockerKind.RESOURCE_LIMIT


def test_cli_softens_only_known_outer_resource_limit_blocks() -> None:
    state = TaskState.create(task_id="task-limit-002", goal="resume later", created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    blocked = RuntimeRunResult(
        state,
        "runtime cycle budget exhausted before a terminal outcome",
        runtime_blocked=True,
    )

    normalized = _normalize_graceful_limit_result(blocked)

    assert not normalized.runtime_blocked
    assert _exit_code(normalized) == EXIT_BLOCKED


def test_cli_does_not_soften_safety_runtime_block() -> None:
    state = TaskState.create(task_id="task-limit-003", goal="stay safe", created_at=NOW)
    blocked = RuntimeRunResult(
        state,
        "workspace content changed outside the durable task lifecycle",
        runtime_blocked=True,
    )

    assert _normalize_graceful_limit_result(blocked) is blocked
