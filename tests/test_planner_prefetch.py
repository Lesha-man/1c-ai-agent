from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

import agent.planner as planner_module
from agent._planner_documentation import documentation_follow_up_evidence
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
from tests.test_planner import NOW, FakeTools, _bundle, _plan, _response, _state, _tools
from tests.test_planner_documentation import FakeDocumentation, _snippet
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
from tools.onec_docs import DocumentationResult, DocumentationStatus
from tools.onec_standards import (
    StandardSnippet,
    StandardsResult,
    StandardsSource,
    StandardsStatus,
)


class _Standards:
    def __init__(self, result: StandardsResult) -> None:
        self.result = result
        self.requests: list[object] = []

    async def search(self, request: object) -> StandardsResult:
        self.requests.append(request)
        return self.result

    async def read(self, request: object) -> StandardsResult:
        raise AssertionError(f"unexpected standards read: {request!r}")


def _standard() -> StandardSnippet:
    text = "Use explicit client/server separation and bounded server calls."
    return StandardSnippet(
        evidence_id="v8std:std999:0",
        standard_id="std999",
        title="Client/server interaction",
        section="Server calls",
        applicability="Managed application code",
        text=text,
        canonical_locator="https://its.1c.ru/db/v8std/content/999/hdoc",
        source=StandardsSource.ITS,
        synced_at="2026-09-19T00:00:00Z",
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        corpus_revision="b" * 64,
        chunk_index=0,
    )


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
async def test_prefetch_reduces_turns_without_changing_plan_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state()
    baseline_tools, baseline_raw = _tools()
    baseline_model = ScriptedModel(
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
            ScriptedStep(response=_response(_plan(state, evidence="followup-call-1"))),
        )
    )
    with monkeypatch.context() as disabled_prefetch:
        disabled_prefetch.setattr(
            planner_module,
            "select_prefetch_call",
            lambda *_args, **_kwargs: None,
        )
        baseline = await Planner(baseline_model, baseline_tools).plan(
            state,
            _bundle(state),
            now=NOW,
        )

    optimized_tools, optimized_raw = _tools()
    optimized_model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_SOURCE_PREFETCH_ID))),)
    )
    optimized = await Planner(optimized_model, optimized_tools).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert baseline.decision is optimized.decision is PlanningDecision.PLAN
    assert baseline.state.status is optimized.state.status is TaskStatus.EXECUTING
    assert baseline.model_turns == 2
    assert optimized.model_turns == 1
    assert baseline.follow_up_calls == optimized.follow_up_calls == 1
    assert baseline.state.plan_revisions[-1].plan_id == optimized.state.plan_revisions[-1].plan_id
    assert baseline.state.plan_revisions[-1].summary == optimized.state.plan_revisions[-1].summary
    assert baseline_raw.mutations == []
    assert optimized_raw.mutations == []


@pytest.mark.asyncio
async def test_cached_official_documentation_is_reused_before_first_paid_turn() -> None:
    state = _state()
    tools, raw = _tools()
    snippet = _snippet()
    documentation_evidence_id = documentation_follow_up_evidence((snippet,))[0].segment_id
    final = _plan(state, evidence=_SOURCE_PREFETCH_ID)
    plan = final["plan"]
    assert isinstance(plan, dict)
    provenance_ids = plan["provenance_ids"]
    assert isinstance(provenance_ids, list)
    provenance_ids.append(documentation_evidence_id)
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", (snippet,)),
        cached_snippets=(snippet,),
    )
    model = ScriptedModel((ScriptedStep(response=_response(final)),))

    result = await Planner(model, tools, documentation=docs).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert docs.cache_reads == 1
    assert docs.lookups == []
    assert len(model.received_requests) == 1
    assert {_SOURCE_PREFETCH_ID, documentation_evidence_id}.issubset(_segment_ids(model))
    assert raw.mutations == []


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
    assert model.received_requests == ()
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
    assert model.received_requests == ()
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


@pytest.mark.asyncio
async def test_prefetch_does_not_unlock_semantic_repair_for_uncited_evidence() -> None:
    state = _state()
    tools, raw = _tools()
    invalid = _plan(state, evidence="unknown-evidence", enterprise=False)
    model = ScriptedModel((ScriptedStep(response=_response(invalid)),))

    result = await Planner(model, tools).plan(state, _bundle(state), now=NOW)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.state.status is TaskStatus.BLOCKED
    assert result.model_turns == 1
    assert result.follow_up_calls == 1
    assert len(model.received_requests) == 1
    assert "unknown evidence" in result.reason
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_official_standards_are_prefetched_before_first_paid_turn() -> None:
    state = _state()
    tools, raw = _tools()
    standard = _standard()
    standards = _Standards(
        StandardsResult(
            StandardsStatus.SUCCEEDED,
            (standard,),
            corpus_revision=standard.corpus_revision,
            corpus_complete=True,
        )
    )
    final = _plan(state, evidence=_SOURCE_PREFETCH_ID)
    plan = final["plan"]
    assert isinstance(plan, dict)
    provenance_ids = plan["provenance_ids"]
    assert isinstance(provenance_ids, list)
    provenance_ids.append(standard.evidence_id)
    model = ScriptedModel((ScriptedStep(response=_response(final)),))

    result = await Planner(model, tools, standards=standards).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.model_turns == 1
    assert result.follow_up_calls == 2
    assert len(standards.requests) == 1
    assert standard.evidence_id in _segment_ids(model)
    evidence = next(
        item for item in result.state.evidence if item.evidence_id == standard.evidence_id
    )
    assert evidence.source == "official-standards:its.1c.ru"
    assert raw.mutations == []


@pytest.mark.asyncio
async def test_missing_standards_cache_does_not_fabricate_or_block_planning() -> None:
    state = _state()
    tools, raw = _tools()
    standards = _Standards(
        StandardsResult(
            StandardsStatus.CACHE_MISSING,
            message="standards cache is not configured",
        )
    )
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_SOURCE_PREFETCH_ID))),)
    )

    result = await Planner(model, tools, standards=standards).plan(
        state,
        _bundle(state),
        now=NOW,
    )

    assert result.decision is PlanningDecision.PLAN
    assert result.model_turns == 1
    assert result.follow_up_calls == 2
    assert len(standards.requests) == 1
    assert "v8std:std999:0" not in _segment_ids(model)
    assert raw.mutations == []
