from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent._planner_types import PlannerBudget, PlanningDecision
from agent.planner import Planner
from integrations.llm import ScriptedModel, ScriptedStep
from integrations.local_runtime import _attach_planner_efficiency_report
from integrations.runtime_planner_efficiency import (
    instrument_runtime_planner_efficiency,
    planner_efficiency_report_payload,
)
from tests.golden.instrumentation import SessionTelemetry, _instrument_planner
from tests.test_planner import NOW, _bundle, _plan, _response, _state, _tools
from tests.test_planner_documentation import FakeDocumentation, _documentation_request
from tools.onec import CapabilityName
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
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
