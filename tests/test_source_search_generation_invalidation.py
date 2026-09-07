from __future__ import annotations

from typing import Any, cast

import pytest

from agent._orchestrator_types import OrchestrationDecision
from agent.orchestrator import RepairOrchestrator
from agent.retry import RetryController
from tests.executor_test_support import NOW, FakeTools, FakeWorkspace, _edit, _state_and_plan
from tools.onec import OneCTools
from tools.workspace import Workspace


@pytest.mark.asyncio
async def test_repair_orchestrator_invalidates_source_search_after_execution() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    invalidations = 0

    def invalidate() -> None:
        nonlocal invalidations
        invalidations += 1

    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(cast(Any, object())),
        source_search_invalidator=invalidate,
    )

    result = await orchestrator.run(
        state,
        plan,
        (_edit(),),
        now=lambda: NOW,
    )

    assert result.decision is OrchestrationDecision.COMPLETED
    assert invalidations == 1
