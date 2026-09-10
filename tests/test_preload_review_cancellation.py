from __future__ import annotations

import asyncio
from typing import cast

import pytest

from agent._executor_ops import BeforeLoadReviewResult
from agent._planner_types import Plan
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from agent.state import AttemptStatus, TaskState, TaskStatus
from integrations.runtime_final_review import attach_runtime_final_review
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelFailureKind,
    ModelGateway,
    ModelRequest,
    ModelTurnResult,
)
from tools.onec import OneCTools, OperationControls
from tools.workspace import Workspace, WorkspacePath


class CancellingPreLoadReview:
    async def __call__(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        controls: OperationControls,
    ) -> BeforeLoadReviewResult:
        del state, plan, now, controls
        raise asyncio.CancelledError


class TimeoutReviewModel:
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del request, controls
        return ModelTurnResult.failed(
            kind=ModelFailureKind.TIMEOUT,
            message="scripted adversarial review timeout",
            duration_seconds=0.0,
        )


@pytest.mark.asyncio
async def test_cancelled_preload_review_is_known_cancel_before_onec_mutation() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(cast(ModelGateway, None)),
    )
    orchestrator.bind_before_load_review(CancellingPreLoadReview())

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.CANCELLED
    assert result.state.status is TaskStatus.CANCELLED
    assert len(result.state.attempts) == 1
    assert result.state.attempts[0].status is AttemptStatus.CANCELLED
    assert "load_changes" not in tools.calls
    assert "reconciliation" not in result.reason.casefold()
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
    assert workspace.rollback_count == 1


@pytest.mark.asyncio
async def test_timed_out_preload_review_blocks_before_onec_mutation_and_restores_source() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(cast(ModelGateway, None)),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        TimeoutReviewModel(),
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert len(result.state.attempts) == 1
    assert result.state.attempts[0].status is AttemptStatus.BLOCKED
    assert "timeout" in result.reason.casefold()
    assert "load_changes" not in tools.calls
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
    assert workspace.rollback_count == 1
