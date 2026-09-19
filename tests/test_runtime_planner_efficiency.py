from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent._planner_context import build_planner_request
from agent._planner_types import PlannerBudget, PlanningDecision
from agent.knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeLookupMode,
    KnowledgeStage,
    content_sha256,
    select_knowledge,
)
from agent.planner import Planner
from integrations.llm import ScriptedModel, ScriptedStep
from integrations.local_runtime import (
    _attach_knowledge_context_report,
    _attach_planner_efficiency_report,
)
from integrations.runtime_planner_efficiency import (
    instrument_runtime_planner_efficiency,
    planner_efficiency_report_payload,
)
from tests.golden.instrumentation import SessionTelemetry, _instrument_planner
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools
from tests.test_planner_documentation import FakeDocumentation, _documentation_request
from tools.onec import (
    CapabilityManifest,
    CapabilityName,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
)
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)
from tools.onec_standards import (
    StandardSnippet,
    StandardsResult,
    StandardsSource,
    StandardsStatus,
)
from tools.runtime_diagnostics import (
    EventLogFilter,
    EventLogRequest,
    EventLogResult,
    OneCRuntimeDiagnostics,
    QueryCell,
    QueryColumn,
    QueryRow,
    QueryValueKind,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
    repository_runtime_diagnostics_identity,
    runtime_diagnostic_capabilities,
)

_PREFETCH_ID = "followup-prefetch-source-1"


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_counts_deterministic_source_prefetch() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel((ScriptedStep(response=_response(_plan(state, evidence=_PREFETCH_ID))),))
    planner = instrument_runtime_planner_efficiency(Planner(model, tools))

    result = await planner.plan(state, _bundle(state), now=NOW)

    assert result.model_turns == 1
    assert raw.mutations == []
    assert planner_efficiency_report_payload(planner) == {
        "schema_version": 1,
        "model_turns": 1,
        "follow_up_calls": 1,
        "source_follow_up_calls": 1,
        "source_follow_up_by_capability": {
            "search_code": 0,
            "read_text": 1,
            "inspect_metadata": 0,
            "read_only_query": 0,
            "read_event_log": 0,
        },
        "documentation_follow_up_calls": 0,
        "standards_calls": 0,
        "standards_search_calls": 0,
        "standards_read_calls": 0,
        "standards_prefetch_calls": 0,
    }


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_counts_read_before_budget_block() -> None:
    state = _state()
    tools, raw = _tools()
    planner = instrument_runtime_planner_efficiency(
        Planner(
            ScriptedModel(()),
            tools,
            budget=PlannerBudget(max_follow_up_evidence_chars=32),
        )
    )

    result = await planner.plan(state, _bundle(state), now=NOW)
    payload = planner_efficiency_report_payload(planner)

    assert result.decision is PlanningDecision.BLOCKED
    assert result.model_turns == 0
    assert result.follow_up_calls == 0
    assert raw.mutations == []
    assert payload is not None
    assert payload["model_turns"] == 0
    assert payload["follow_up_calls"] == 1
    assert payload["source_follow_up_calls"] == 1
    assert payload["documentation_follow_up_calls"] == 0


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_attributes_documentation_separately() -> None:
    state = _state()
    tools, raw = _tools()
    text = "Transactions are scoped to the current 1C session."
    snippet = DocumentationSnippet(
        title="Transactions",
        section="Platform transactions",
        text=text,
        canonical_locator="https://1c-dn.com/library/transactions/",
        source=DocumentationSource.ONEC_DN,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at="2026-08-18T20:00:00Z",
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )
    docs = FakeDocumentation(
        DocumentationResult(DocumentationStatus.SUCCEEDED, "8.3.27", (snippet,))
    )
    model = ScriptedModel(
        (
            ScriptedStep(response=_response(_documentation_request())),
            ScriptedStep(response=_response(_plan(state))),
        )
    )
    planner = instrument_runtime_planner_efficiency(Planner(model, tools, documentation=docs))

    result = await planner.plan(state, _bundle(state), now=NOW)
    payload = planner_efficiency_report_payload(planner)

    assert result.model_turns == 2
    assert len(docs.lookups) == 1
    assert docs.lookups[0].query == "1C transaction semantics"
    assert raw.mutations == []
    assert payload is not None
    assert payload["model_turns"] == 2
    assert payload["follow_up_calls"] == 2
    assert payload["source_follow_up_calls"] == 1
    assert payload["documentation_follow_up_calls"] == 1


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_composes_with_golden_instrumentation() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel((ScriptedStep(response=_response(_plan(state, evidence=_PREFETCH_ID))),))
    planner = instrument_runtime_planner_efficiency(Planner(model, tools))
    telemetry = SessionTelemetry()
    session = SimpleNamespace(runner=SimpleNamespace(_planner=planner))

    _instrument_planner(session, telemetry)
    result = await planner.plan(state, _bundle(state), now=NOW)
    payload = planner_efficiency_report_payload(planner)

    assert result.model_turns == 1
    assert telemetry.planner_model_turns == 1
    assert len(model.received_requests) == 1
    assert raw.mutations == []
    assert payload is not None
    assert payload["model_turns"] == 1
    assert payload["follow_up_calls"] == 1
    source_calls = payload["source_follow_up_by_capability"]
    assert isinstance(source_calls, dict)
    assert source_calls["read_text"] == 1


def test_runtime_report_exposes_planner_efficiency_at_task_and_planning_stage() -> None:
    planner = instrument_runtime_planner_efficiency(Planner(ScriptedModel(()), _tools()[0]))
    planner.telemetry.model_turns = 2
    planner.telemetry.follow_up_calls = 1
    planner.telemetry.record_source_call(CapabilityName.READ_TEXT)
    session = SimpleNamespace(runner=SimpleNamespace(_planner=planner))
    payload: dict[str, object] = {
        "model_stages": {
            "planning": {
                "turns": 2,
            }
        }
    }

    _attach_planner_efficiency_report(payload, cast(Any, session))

    efficiency = payload["planner_efficiency"]
    assert isinstance(efficiency, dict)
    assert efficiency["source_follow_up_by_capability"] == {
        "search_code": 0,
        "read_text": 1,
        "inspect_metadata": 0,
        "read_only_query": 0,
        "read_event_log": 0,
    }
    stages = payload["model_stages"]
    assert isinstance(stages, dict)
    planning = stages["planning"]
    assert isinstance(planning, dict)
    assert planning["follow_up"] == efficiency


class _RuntimeDiagnosticTools:
    def __init__(self) -> None:
        self.identity = repository_runtime_diagnostics_identity("8.3.27.1644")
        self.calls: list[str] = []

    def capabilities(self) -> CapabilityManifest:
        return runtime_diagnostic_capabilities()

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls,
    ) -> OperationResult[ReadOnlyQueryResult]:
        del request, controls
        self.calls.append("query")
        return OperationResult(
            CapabilityName.READ_ONLY_QUERY,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            value=ReadOnlyQueryResult(
                self.identity,
                (QueryColumn("Probe"),),
                (QueryRow((QueryCell(QueryValueKind.INTEGER, "1"),)),),
            ),
        )

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls,
    ) -> OperationResult[EventLogResult]:
        del request, controls
        self.calls.append("event_log")
        return OperationResult(
            CapabilityName.READ_EVENT_LOG,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            value=EventLogResult(self.identity, ()),
        )


def test_planner_context_exposes_runtime_diagnostics_only_as_follow_up_tools() -> None:
    state = _state()
    raw = _RuntimeDiagnosticTools()
    request = build_planner_request(
        state=state,
        discovery=_bundle(state),
        tools=cast(Any, raw),
        follow_up=(),
        turn=1,
        budget=PlannerBudget(),
    )

    assert {item.name for item in request.tools} == {
        CapabilityName.READ_ONLY_QUERY,
        CapabilityName.READ_EVENT_LOG,
    }


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_forwards_runtime_diagnostics() -> None:
    raw = _RuntimeDiagnosticTools()
    planner = instrument_runtime_planner_efficiency(Planner(ScriptedModel(()), cast(Any, raw)))
    wrapped = cast(OneCRuntimeDiagnostics, planner._inner._tools)

    query = await wrapped.read_only_query(
        ReadOnlyQueryRequest("SELECT 1 AS Probe"),
        OperationControls(timeout_seconds=1),
    )
    events = await wrapped.read_event_log(
        EventLogRequest(EventLogFilter(datetime(2026, 9, 18, tzinfo=UTC))),
        OperationControls(timeout_seconds=1),
    )

    assert query.succeeded
    assert events.succeeded
    assert raw.calls == ["query", "event_log"]
    payload = planner_efficiency_report_payload(planner)
    assert payload is not None
    assert payload["source_follow_up_calls"] == 2
    by_capability = payload["source_follow_up_by_capability"]
    assert isinstance(by_capability, dict)
    assert by_capability["read_only_query"] == 1
    assert by_capability["read_event_log"] == 1


class _FailingEfficiencyStandards:
    async def search(self, request: object) -> StandardsResult:
        del request
        raise RuntimeError("standards cache unavailable")

    async def read(self, request: object) -> StandardsResult:
        raise AssertionError(f"unexpected standards read: {request!r}")


class _EfficiencyStandards:
    def __init__(self, result: StandardsResult) -> None:
        self.result = result

    async def search(self, request: object) -> StandardsResult:
        del request
        return self.result

    async def read(self, request: object) -> StandardsResult:
        raise AssertionError(f"unexpected standards read: {request!r}")


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_attributes_standards_prefetch_separately() -> None:
    state = _state()
    tools, raw = _tools()
    text = "Use bounded server calls."
    snippet = StandardSnippet(
        evidence_id="v8std:std998:0",
        standard_id="std998",
        title="Server calls",
        section="Bounds",
        applicability="Managed application",
        text=text,
        canonical_locator="https://its.1c.ru/db/v8std/content/998/hdoc",
        source=StandardsSource.ITS,
        synced_at="2026-09-19T00:00:00Z",
        content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        corpus_revision="c" * 64,
        chunk_index=0,
    )
    standards = _EfficiencyStandards(
        StandardsResult(
            StandardsStatus.SUCCEEDED,
            (snippet,),
            corpus_revision=snippet.corpus_revision,
            corpus_complete=True,
        )
    )
    final = _plan(state, evidence=_PREFETCH_ID)
    plan = final["plan"]
    assert isinstance(plan, dict)
    provenance = plan["provenance_ids"]
    assert isinstance(provenance, list)
    provenance.append(snippet.evidence_id)
    model = ScriptedModel((ScriptedStep(response=_response(final)),))
    planner = instrument_runtime_planner_efficiency(Planner(model, tools, standards=standards))

    result = await planner.plan(state, _bundle(state), now=NOW)
    payload = planner_efficiency_report_payload(planner)

    assert result.model_turns == 1
    assert raw.mutations == []
    assert payload is not None
    assert payload["follow_up_calls"] == 2
    assert payload["source_follow_up_calls"] == 1
    assert payload["standards_calls"] == 1
    assert payload["standards_search_calls"] == 1
    assert payload["standards_read_calls"] == 0
    assert payload["standards_prefetch_calls"] == 1
    assert payload["documentation_follow_up_calls"] == 0


@pytest.mark.asyncio
async def test_runtime_planner_efficiency_counts_failed_standards_prefetch_as_standards() -> None:
    state = _state()
    tools, raw = _tools()
    model = ScriptedModel(
        (ScriptedStep(response=_response(_plan(state, evidence=_PREFETCH_ID))),)
    )
    planner = instrument_runtime_planner_efficiency(
        Planner(model, tools, standards=_FailingEfficiencyStandards())
    )

    result = await planner.plan(state, _bundle(state), now=NOW)
    payload = planner_efficiency_report_payload(planner)

    assert result.decision is PlanningDecision.PLAN
    assert result.follow_up_calls == 2
    assert raw.mutations == []
    assert payload is not None
    assert payload["standards_calls"] == 1
    assert payload["standards_search_calls"] == 1
    assert payload["standards_read_calls"] == 0
    assert payload["standards_prefetch_calls"] == 1
    assert payload["documentation_follow_up_calls"] == 0


def test_runtime_report_exposes_bounded_common_knowledge_telemetry() -> None:
    planner = Planner(ScriptedModel(()), _tools()[0])
    selection = select_knowledge(
        (
            KnowledgeEvidence(
                evidence_id="v8std:telemetry",
                kind=KnowledgeKind.OFFICIAL_STANDARD,
                reason="runtime report fixture",
                source="official:v8std",
                title="Fixture",
                section="Section",
                content_sha256=content_sha256("bounded evidence"),
                text="bounded evidence",
                score=100,
            ),
        ),
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
    )
    planner._knowledge_telemetry.record_selection(
        stage=KnowledgeStage.PLANNING,
        lookup_mode=KnowledgeLookupMode.AUTOMATIC,
        outcome="succeeded",
        searched={KnowledgeKind.OFFICIAL_STANDARD: 1},
        selection=selection,
    )
    session = SimpleNamespace(runner=SimpleNamespace(_planner=planner))
    payload: dict[str, object] = {}

    _attach_knowledge_context_report(payload, cast(Any, session))

    report = payload["knowledge_context"]
    assert isinstance(report, dict)
    assert report["events"] == 1
    assert report["kinds"]["official-1c-standard"]["selected"] == 1
    assert "bounded evidence" not in repr(report)
