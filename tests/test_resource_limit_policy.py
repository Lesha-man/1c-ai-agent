from __future__ import annotations

from typing import cast

import pytest

from agent._orchestrator_budget import _ensure_repair_budget
from agent._orchestrator_stop import _RepairStopMixin
from agent._orchestrator_types import OrchestrationDecision
from agent._planner_context import build_planner_request
from agent._planner_types import PlannerBudget
from agent.discovery import DISCOVERY_SCHEMA_VERSION, DiscoveryBundle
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
from tools.model import ContextSegmentKind
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    MutationEffect,
    OneCTools,
)

NOW = "2026-09-01T00:00:00Z"


class _StopHarness(_RepairStopMixin):
    def __init__(self) -> None:
        self._workspace = object()  # type: ignore[assignment]


class _PlannerTools:
    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            tuple(
                Capability(name, True, MutationEffect.READ_ONLY, True, False, True)
                for name in (
                    CapabilityName.SEARCH_CODE,
                    CapabilityName.READ_TEXT,
                    CapabilityName.INSPECT_METADATA,
                )
            )
        )


def _planner_bundle(goal: str) -> DiscoveryBundle:
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        goal,
        ("Prices",),
        (),
        (),
        (),
        (),
        ("register structure is unresolved",),
        0,
        0,
        False,
        (),
    )


def _planner_state() -> TaskState:
    return TaskState.create(
        task_id="task-limit-plan",
        goal="Set Price for Nomenclature in Prices",
        created_at=NOW,
    )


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


def test_planner_normal_request_keeps_read_only_followups_available() -> None:
    state = _planner_state()
    request = build_planner_request(
        state=state,
        discovery=_planner_bundle(state.goal),
        tools=cast(OneCTools, _PlannerTools()),
        follow_up=(),
        turn=3,
        budget=PlannerBudget(),
    )

    assert {item.name for item in request.tools} == {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
    }
    policies = tuple(
        item for item in request.segments if item.kind is ContextSegmentKind.SYSTEM_POLICY
    )
    assert len(policies) == 1
    assert "final planning turn" not in policies[0].content


def test_planner_finalize_only_request_has_no_followups_and_explicit_boundary() -> None:
    state = _planner_state()
    request = build_planner_request(
        state=state,
        discovery=_planner_bundle(state.goal),
        tools=cast(OneCTools, _PlannerTools()),
        follow_up=(),
        turn=3,
        budget=PlannerBudget(),
        finalize_only=True,
    )

    assert request.tools == ()
    policies = tuple(
        item for item in request.segments if item.kind is ContextSegmentKind.SYSTEM_POLICY
    )
    assert len(policies) == 1
    assert "final planning turn" in policies[0].content
    assert "Never weaken validation" in policies[0].content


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


@pytest.mark.asyncio
async def test_graceful_repair_time_limit_refreshes_durable_time_budget_on_resume() -> None:
    state, original = _ensure_repair_budget(
        _verifying_state(),
        max_model_turns=3,
        max_loop_seconds=600.0,
        now=NOW,
    )
    with resource_limit_mode(ResourceLimitMode.GRACEFUL):
        yielded = await _StopHarness()._fail(
            state,
            "repair loop time budget exhausted after verification",
            now="2026-09-01T00:10:01Z",
            report=None,
        )

    refreshed_state, refreshed = _ensure_repair_budget(
        yielded.state,
        max_model_turns=3,
        max_loop_seconds=600.0,
        now="2026-09-01T00:10:02Z",
    )

    assert yielded.state.status is TaskStatus.NEEDS_HUMAN
    assert refreshed.started_at == "2026-09-01T00:10:02Z"
    assert refreshed.started_epoch_seconds >= original.started_epoch_seconds
    assert (
        sum(item.source == "agent.orchestrator.repair-budget" for item in refreshed_state.evidence)
        == 1
    )
    assert not any(
        item.source == "agent.orchestrator.repair-time-budget-yield"
        for item in refreshed_state.evidence
    )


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
