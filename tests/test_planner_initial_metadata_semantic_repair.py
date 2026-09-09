from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_types import PlanningDecision
from agent.planner import Planner
from agent.state import TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tests import test_metadata_planner as metadata_planner
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools
from tools.metadata import MetadataTools
from tools.onec import CapabilityName, OneCTools


@pytest.mark.asyncio
async def test_initial_metadata_evidence_gets_one_semantic_repair_turn() -> None:
    state = metadata_planner._state()
    invalid = deepcopy(metadata_planner._payload(state))
    plan = cast(dict[str, object], invalid["plan"])
    resources = cast(list[dict[str, object]], plan["resources"])
    resources[0]["evidence_ids"] = []
    corrected = metadata_planner._payload(state)
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(invalid)),
            ScriptedStep(response=_response(corrected)),
        )
    )

    result = await Planner(
        model,
        cast(OneCTools, metadata_planner.PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, metadata_planner.PlannerMetadataTools()),
    ).plan(state, metadata_planner._bundle(state), now=metadata_planner.NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 2
    assert result.follow_up_calls == 0
    assert len(model.received_requests) == 2

    repair_request = model.received_requests[1]
    policy = next(
        segment for segment in repair_request.segments if segment.segment_id == "planner-policy"
    )
    assert "semantic validator feedback" in policy.content
    assert "mutating resource requires discovery evidence or a discovery step" in policy.content

    evidence_contract = json.loads(
        next(
            segment.content
            for segment in repair_request.segments
            if segment.segment_id == "planner-evidence-contract"
        )
    )
    allowed_ids = {item["evidence_id"] for item in evidence_contract["allowed_evidence"]}
    assert allowed_ids == {"evidence-1"}
    assert all("validation-feedback" not in evidence_id for evidence_id in allowed_ids)


@pytest.mark.asyncio
async def test_metadata_capability_summary_is_derived_from_executable_steps() -> None:
    state = metadata_planner._state()
    payload = deepcopy(metadata_planner._payload(state))
    plan = cast(dict[str, object], payload["plan"])
    required = cast(list[str], plan["required_capabilities"])
    required.remove("update_database")
    model = ScriptedModel((ScriptedStep(response=_response(payload)),))

    result = await Planner(
        model,
        cast(OneCTools, metadata_planner.PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, metadata_planner.PlannerMetadataTools()),
    ).plan(state, metadata_planner._bundle(state), now=metadata_planner.NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 1
    assert result.follow_up_calls == 0
    assert len(model.received_requests) == 1
    assert result.plan is not None
    assert result.plan.required_capabilities == (
        CapabilityName.DUMP_OBJECTS,
        CapabilityName.LOAD_CHANGES,
        CapabilityName.CHECK_CONFIGURATION,
        CapabilityName.UPDATE_DATABASE,
    )


@pytest.mark.asyncio
async def test_initial_metadata_repair_requires_visible_resource_evidence() -> None:
    state = metadata_planner._state()
    invalid = deepcopy(metadata_planner._payload(state))
    plan = cast(dict[str, object], invalid["plan"])
    resources = cast(list[dict[str, object]], plan["resources"])
    resources[0]["evidence_ids"] = []
    model = ScriptedModel((ScriptedStep(response=_response(invalid)),))
    discovery = replace(metadata_planner._bundle(state), snippets=())

    result = await Planner(
        model,
        cast(OneCTools, metadata_planner.PlannerPlatformTools()),
        metadata_tools=cast(MetadataTools, metadata_planner.PlannerMetadataTools()),
    ).plan(state, discovery, now=metadata_planner.NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 1
    assert len(model.received_requests) == 1


@pytest.mark.asyncio
async def test_direct_code_semantic_failure_gets_initial_evidence_repair_turn() -> None:
    state = _state()
    tools, _ = _tools()
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(_plan(state, enterprise=False))),
            ScriptedStep(response=_response(_plan(state, enterprise=True))),
        )
    )

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 2
    assert result.follow_up_calls == 0
    assert len(model.received_requests) == 2
    policy = next(
        segment
        for segment in model.received_requests[1].segments
        if segment.segment_id == "planner-policy"
    )
    assert "semantic validator feedback" in policy.content
    assert "Enterprise" in policy.content


@pytest.mark.asyncio
async def test_direct_code_semantic_repair_requires_cited_initial_evidence() -> None:
    state = _state()
    tools, _ = _tools()
    invalid = _plan(state, evidence="unknown-evidence", enterprise=False)
    model = ScriptedModel((ScriptedStep(response=_response(invalid)),))

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 1
    assert len(model.received_requests) == 1
    assert "unknown evidence" in result.reason
