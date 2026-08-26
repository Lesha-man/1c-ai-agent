from __future__ import annotations

import pytest

from agent._planner_types import PlannerBudget, PlanningDecision
from agent.planner import Planner
from agent.state import TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tools.model import ModelFinishReason, RawModelResponse, RawToolCall
from tools.onec import CapabilityName

from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools

_PREFETCH_ID = "followup-prefetch-source-1"
_SOURCE = "CommonModules/Calculation/Ext/Module.bsl"


def _segment_ids(model: ScriptedModel, request_index: int = 0) -> set[str]:
    return {item.segment_id for item in model.received_requests[request_index].segments}


@pytest.mark.asyncio
async def test_strong_source_prefetch_allows_one_paid_model_turn() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_PREFETCH_ID))),)
    )

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert len(model.received_requests) == 1
    assert _PREFETCH_ID in _segment_ids(model)
    assert raw.searches == []
    assert raw.mutations == []
    assert {item.name for item in model.received_requests[0].tools} == {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
    }


@pytest.mark.asyncio
async def test_ambiguous_source_still_uses_model_requested_follow_up() -> None:
    state = _state()
    tools, raw = _tools()
    final = _plan(
        state,
        evidence="followup-call-1",
        path="CommonModules/Resolved/Ext/Module.bsl",
    )
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(RawToolCall("call-1", "search_code", '{"query":"Resolved"}'),),
                )
            ),
            ScriptedStep(response=_response(final)),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.model_turns == 2
    assert result.follow_up_calls == 1
    assert len(model.received_requests) == 2
    assert _PREFETCH_ID not in _segment_ids(model)
    assert raw.searches == ["Resolved"]
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_prefetch_budget_exhaustion_blocks_before_paid_model_turn() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_PREFETCH_ID))),)
    )

    result = await Planner(
        model,
        tools,
        budget=PlannerBudget(max_follow_up_evidence_chars=32),
    ).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 0
    assert result.follow_up_calls == 0
    assert model.received_requests == []
    assert "budget" in result.reason
    assert raw.searches == []
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_duplicate_prefetched_read_request_remains_fail_closed() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(
                        RawToolCall(
                            "call-1",
                            "read_text",
                            '{"path":"CommonModules/Calculation/Ext/Module.bsl"}',
                        ),
                    ),
                )
            ),
        )
    )

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert len(model.received_requests) == 1
    assert _PREFETCH_ID in _segment_ids(model)
    assert "duplicate follow-up" in result.reason
    assert raw.searches == []
    assert raw.mutations == []
