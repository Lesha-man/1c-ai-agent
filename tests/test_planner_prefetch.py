from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent._planner_types import PlannerBudget, PlanningDecision
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryCandidate,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from agent.planner import Planner
from agent.state import TaskState, TaskStatus
from integrations.llm import ScriptedModel, ScriptedStep
from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionProvenance,
    MetadataInspectionRequest,
    MetadataObjectKind,
    MetadataOwnership,
)
from tools.model import ModelFinishReason, RawModelResponse, RawToolCall
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    MutationEffect,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SourcePath,
    TextSnapshot,
)

from tests.test_planner import FakeTools, NOW, _bundle, _plan, _response, _state, _tools

_SOURCE_PREFETCH_ID = "followup-prefetch-source-1"
_METADATA_PREFETCH_ID = "followup-prefetch-metadata-1"
_METADATA_TARGET = ConfigurationTarget("Catalog", "GoldenItem")
_METADATA_SOURCE = SourcePath("Catalogs/GoldenItem.xml")


def _segment_ids(model: ScriptedModel, request_index: int = 0) -> set[str]:
    return {item.segment_id for item in model.received_requests[request_index].segments}


class _MetadataPrefetchTools:
    def __init__(self) -> None:
        self.calls: list[MetadataInspectionRequest] = []
        self.mutations: list[str] = []

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                Capability(
                    CapabilityName.INSPECT_METADATA,
                    True,
                    MutationEffect.READ_ONLY,
                    True,
                    False,
                    True,
                ),
            )
        )

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls,
    ) -> OperationResult[MetadataInspection]:
        del controls
        self.calls.append(request)
        return OperationResult(
            CapabilityName.INSPECT_METADATA,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_target(request.target),)),
            value=MetadataInspection(
                target=request.target,
                object_kind=MetadataObjectKind.CATALOG,
                ownership=MetadataOwnership.BASE,
                provenance=MetadataInspectionProvenance(
                    _METADATA_SOURCE,
                    "fixture-revision",
                    hashlib.sha256(b"metadata-prefetch").hexdigest(),
                ),
            ),
        )

    def __getattr__(self, name: str) -> object:
        if name in {
            "write_text",
            "dump_objects",
            "load_changes",
            "update_database",
            "run_test",
        }:
            self.mutations.append(name)
            raise AssertionError(f"planner prefetch executed mutation: {name}")
        raise AttributeError(name)


class _CancelledSourceTools(FakeTools):
    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del path, controls
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.CANCELLED,
            0.0,
            OperationScope.full(),
            failure=OperationFailure(
                FailureKind.CANCELLED,
                "cancelled during deterministic prefetch",
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )


def _metadata_state() -> TaskState:
    return TaskState.create(
        task_id="task-prefetch-metadata",
        goal="Inspect the GoldenItem catalog structure before planning the change.",
        created_at=NOW,
    )


def _metadata_bundle(state: TaskState) -> DiscoveryBundle:
    snippet = DiscoverySnippet(
        "metadata-evidence-1",
        DiscoverySourceKind.SOURCE,
        "Exact GoldenItem metadata target.",
        DiscoveryProvenance(
            "fixture",
            "fixture-revision",
            _METADATA_SOURCE.value,
            sha256="a" * 64,
            line_start=1,
            line_end=2,
        ),
        "exact metadata target match",
        _METADATA_SOURCE,
        _METADATA_TARGET,
    )
    candidate = DiscoveryCandidate(
        _METADATA_SOURCE,
        "main",
        _METADATA_TARGET,
        10,
        ("exact metadata target match",),
        ("GoldenItem",),
        0,
        False,
    )
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        state.goal,
        ("GoldenItem",),
        (candidate,),
        (snippet,),
        ("meta-edit",),
        (),
        (),
        len(snippet.text),
        8,
        False,
        (),
    )


@pytest.mark.asyncio
async def test_strong_source_prefetch_allows_one_paid_model_turn() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_SOURCE_PREFETCH_ID))),)
    )

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.PLAN
    assert result.state.status is TaskStatus.EXECUTING
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert len(model.received_requests) == 1
    assert _SOURCE_PREFETCH_ID in _segment_ids(model)
    assert raw.searches == []
    assert raw.mutations == []
    assert {item.name for item in model.received_requests[0].tools} == {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
    }


@pytest.mark.asyncio
async def test_metadata_prefetch_and_selected_skill_are_visible_before_first_paid_turn() -> None:
    state = _metadata_state()
    raw_tools = _MetadataPrefetchTools()
    model = ScriptedModel(
        (
            ScriptedStep(
                response=RawModelResponse(
                    ModelFinishReason.STOP,
                    structured_output_json=json.dumps(
                        {
                            "decision": "needs-human",
                            "reason": "The requested mutation is intentionally unspecified.",
                        }
                    ),
                )
            ),
        )
    )

    result = await Planner(model, cast(OneCTools, raw_tools)).plan(
        state,
        _metadata_bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.NEEDS_HUMAN
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert raw_tools.calls == [MetadataInspectionRequest(_METADATA_TARGET)]
    assert raw_tools.mutations == []
    assert len(model.received_requests) == 1
    assert {_METADATA_PREFETCH_ID, "selected-skills"}.issubset(_segment_ids(model))
    prefetch = next(
        item
        for item in model.received_requests[0].segments
        if item.segment_id == _METADATA_PREFETCH_ID
    )
    assert _METADATA_TARGET.reference in prefetch.content
    assert _METADATA_SOURCE.value in prefetch.content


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
    assert _SOURCE_PREFETCH_ID not in _segment_ids(model)
    assert raw.searches == ["Resolved"]
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_prefetch_budget_exhaustion_blocks_before_paid_model_turn() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_SOURCE_PREFETCH_ID))),)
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
async def test_cancelled_prefetch_stops_before_paid_model_turn() -> None:
    state = _state()
    raw_tools = _CancelledSourceTools()
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_SOURCE_PREFETCH_ID))),)
    )

    result = await Planner(model, cast(OneCTools, raw_tools)).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.CANCELLED
    assert result.state.status is TaskStatus.CANCELLED
    assert result.model_turns == 0
    assert result.follow_up_calls == 1
    assert model.received_requests == []
    assert raw_tools.searches == []
    assert raw_tools.mutations == []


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
    assert _SOURCE_PREFETCH_ID in _segment_ids(model)
    assert "duplicate follow-up" in result.reason
    assert raw.searches == []
    assert raw.mutations == []
