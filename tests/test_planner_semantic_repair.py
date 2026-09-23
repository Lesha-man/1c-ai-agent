from __future__ import annotations

import json
from typing import cast

import pytest

from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import TaskState, TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools
from tools.model import ModelFinishReason, RawModelResponse, RawToolCall
from tools.onec import CapabilityName


def _search_step() -> ScriptedStep:
    return ScriptedStep(
        response=RawModelResponse(
            ModelFinishReason.TOOL_CALLS,
            tool_calls=(
                RawToolCall(
                    "call-1",
                    CapabilityName.SEARCH_CODE.value,
                    '{"query":"Resolved"}',
                ),
            ),
        )
    )


def _resolved_plan(state: TaskState, *, enterprise: bool) -> dict[str, object]:
    return _plan(
        state,
        evidence="followup-call-1",
        path="CommonModules/Resolved/Ext/Module.bsl",
        enterprise=enterprise,
    )


@pytest.mark.asyncio
async def test_resource_bound_semantic_failure_gets_one_repair_turn() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (
            _search_step(),
            ScriptedStep(response=_response(_resolved_plan(state, enterprise=False))),
            ScriptedStep(response=_response(_resolved_plan(state, enterprise=True))),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 3
    assert result.follow_up_calls == 1
    assert raw.searches == ["Resolved"]
    assert raw.mutations == []

    repair_request = model.received_requests[2]
    policy = next(
        segment for segment in repair_request.segments if segment.segment_id == "planner-policy"
    )
    assert "semantic validator feedback" in policy.content
    assert "Enterprise" in policy.content
    assert "resources[].evidence_ids" in policy.content
    assert "omit discovery_step_id entirely" in policy.content

    evidence_contract = json.loads(
        next(
            segment.content
            for segment in repair_request.segments
            if segment.segment_id == "planner-evidence-contract"
        )
    )
    allowed_ids = {item["evidence_id"] for item in evidence_contract["allowed_evidence"]}
    assert "followup-call-1" in allowed_ids
    assert all("validation-feedback" not in evidence_id for evidence_id in allowed_ids)


@pytest.mark.asyncio
async def test_code_only_executor_incompatible_capability_gets_one_repair_turn() -> None:
    state = _state()
    tools, raw = _tools()
    invalid = _resolved_plan(state, enterprise=True)
    invalid_plan = cast(dict[str, object], invalid["plan"])
    invalid_steps = cast(list[dict[str, object]], invalid_plan["implementation_steps"])
    invalid_steps.insert(
        0,
        {
            "step_id": "read-before-edit",
            "kind": "implementation",
            "summary": "Read the already discovered source again before editing.",
            "resource_ids": ["r1"],
            "capabilities": [CapabilityName.READ_TEXT.value],
            "depends_on": [],
            "mutates": False,
        },
    )
    model = ScriptedModel(
        (
            _search_step(),
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(_resolved_plan(state, enterprise=True))),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 3
    assert result.follow_up_calls == 1
    assert raw.searches == ["Resolved"]
    assert raw.mutations == []
    repair_request = model.received_requests[2]
    policy = next(
        segment for segment in repair_request.segments if segment.segment_id == "planner-policy"
    )
    assert "semantic validator feedback" in policy.content
    assert (
        "code-only implementation steps may use only write_text and load_changes" in policy.content
    )
    assert "read_text" in policy.content


@pytest.mark.asyncio
async def test_second_semantic_repair_can_recover_after_follow_up() -> None:
    state = _state()
    tools, raw = _tools()
    invalid = _resolved_plan(state, enterprise=False)
    model = ScriptedModel(
        (
            _search_step(),
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(_resolved_plan(state, enterprise=True))),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 4
    assert result.follow_up_calls == 1
    assert raw.searches == ["Resolved"]
    assert raw.mutations == []
    assert len(model.received_requests) == 4


@pytest.mark.asyncio
async def test_repeated_semantic_failure_blocks_after_two_repair_turns() -> None:
    state = _state()
    tools, _ = _tools()
    invalid = _resolved_plan(state, enterprise=False)
    model = ScriptedModel(
        (
            _search_step(),
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(invalid)),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 4
    assert result.follow_up_calls == 1
    assert "Enterprise" in result.reason
    assert len(model.received_requests) == 4


@pytest.mark.asyncio
async def test_unsupported_after_follow_up_is_not_semantically_retried() -> None:
    state = _state()
    tools, _ = _tools(run_test=False)
    model = ScriptedModel(
        (
            _search_step(),
            ScriptedStep(response=_response(_resolved_plan(state, enterprise=True))),
        )
    )

    result = await Planner(model, tools).plan(
        state,
        _bundle(state, ambiguous=True),
        now=NOW,
    )

    assert result.decision is PlanningDecision.UNSUPPORTED
    assert result.state.status is TaskStatus.UNSUPPORTED
    assert result.model_turns == 2
    assert len(model.received_requests) == 2
