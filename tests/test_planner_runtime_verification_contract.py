from __future__ import annotations

import pytest

from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools


@pytest.mark.asyncio
async def test_standard_planner_rejects_required_static_without_assertion_provider() -> None:
    state = _state("Formatting only: normalize whitespace in the discovered module")
    tools, _ = _tools()
    invalid = _plan(state, enterprise=False)
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(invalid)),
        )
    )

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 2
    assert len(model.received_requests) == 2
    assert "application-owned deterministic assertion" in result.reason
