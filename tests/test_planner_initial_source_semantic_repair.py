from __future__ import annotations

from copy import deepcopy
from typing import cast

import pytest

from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools


@pytest.mark.asyncio
async def test_initial_source_evidence_allows_one_semantic_sequence_repair() -> None:
    state = _state()
    tools, raw = _tools()
    invalid = deepcopy(_plan(state))
    raw_plan = cast(dict[str, object], invalid["plan"])
    steps = cast(list[dict[str, object]], raw_plan["implementation_steps"])
    raw_plan["implementation_steps"] = [steps[0]]
    raw_plan["required_capabilities"] = ["write_text", "run_test"]
    corrected = _plan(state)
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(corrected)),
        )
    )

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 2
    assert result.follow_up_calls == 0
    assert raw.searches == []
    assert raw.mutations == []
    repair_request = model.received_requests[1]
    policy = next(
        segment for segment in repair_request.segments if segment.segment_id == "planner-policy"
    )
    assert "semantic validator feedback" in policy.content
    assert "platform verification after source edits" in policy.content


@pytest.mark.asyncio
async def test_unlinked_initial_source_does_not_enable_semantic_repair() -> None:
    state = _state()
    tools, _ = _tools()
    invalid = deepcopy(_plan(state, path="CommonModules/Other/Ext/Module.bsl"))
    raw_plan = cast(dict[str, object], invalid["plan"])
    steps = cast(list[dict[str, object]], raw_plan["implementation_steps"])
    raw_plan["implementation_steps"] = [steps[0]]
    raw_plan["required_capabilities"] = ["write_text", "run_test"]
    model = ScriptedModel((ScriptedStep(response=_response(invalid)),))

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.model_turns == 1
    assert len(model.received_requests) == 1
