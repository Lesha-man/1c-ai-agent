from __future__ import annotations

from typing import cast

import pytest

from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from integrations.llm.scripted import ScriptedModel
from tests.test_form_executor import FakePlatformTools, FormWorkspace, _state_and_plan
from tools.onec import OneCTools
from tools.workspace import Workspace


@pytest.mark.asyncio
async def test_form_plan_without_form_tools_blocks_before_any_mutation() -> None:
    workspace = FormWorkspace()
    platform = FakePlatformTools(workspace)
    state, plan = _state_and_plan()
    orchestrator = RepairOrchestrator(
        cast(OneCTools, platform),
        cast(Workspace, workspace),
        RetryController(ScriptedModel(())),
    )

    result = await orchestrator.run(state, plan, (), now=lambda: state.updated_at)

    assert result.decision is OrchestrationDecision.BLOCKED
    assert "FormTools" in result.reason
    assert platform.calls == []
