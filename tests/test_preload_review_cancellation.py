from __future__ import annotations

import asyncio
from typing import cast

import pytest

from agent._executor_ops import BeforeLoadReviewResult
from agent._planner_types import Plan
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from agent.state import AttemptStatus, TaskState, TaskStatus
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tools.model import ModelGateway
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
