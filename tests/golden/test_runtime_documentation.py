from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import pytest

from agent._planner_documentation import documentation_follow_up_evidence
from agent._planner_types import PlanningDecision, PlanningResult
from agent.discovery import DiscoveryBundle
from agent.state import TaskState
from tests.executor_test_support import NOW, _state_and_plan
from tests.golden.runtime_documentation import (
    DocumentationRuntimeTelemetry,
    instrument_runtime_documentation,
)
from tests.test_runtime_documentation import _snippet
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.onec_docs import DocumentationResult, DocumentationStatus


def test_runtime_documentation_telemetry_tracks_plan_and_repair_consumption() -> None:
    state, plan = _state_and_plan()
    snippet = _snippet()
    result = DocumentationResult(
        DocumentationStatus.SUCCEEDED,
        snippet.requested_version,
        (snippet,),
    )
    evidence_id = documentation_follow_up_evidence((snippet,))[0].segment_id
    plan = replace(plan, provenance_ids=(*plan.provenance_ids, evidence_id))
    telemetry = DocumentationRuntimeTelemetry(lookup_attempts=1)

    telemetry.record_result(result)
    telemetry.record_plan(
        PlanningResult(
            PlanningDecision.PLAN,
            state,
            plan,
            1,
            1,
            "plan used exact-version documentation",
        )
    )
    telemetry.record_repair_from_report(
        {
            "official_documentation": {
                "repair": {
                    "materially_used_evidence_ids": [evidence_id],
                }
            }
        }
    )

    assert telemetry.evidence_by_id[evidence_id] == snippet
    assert telemetry.consumption(snippet.content_sha256) == (
        f"plan:{plan.plan_id}",
        "repair:corrective",
    )


def test_runtime_documentation_telemetry_records_non_success_lookup() -> None:
    telemetry = DocumentationRuntimeTelemetry(lookup_attempts=1)
    result = DocumentationResult(
        DocumentationStatus.NO_RESULT,
        "8.3.27",
        message="no exact-version result",
    )

    telemetry.record_result(result)

    assert telemetry.results == [result]
    assert telemetry.evidence_by_id == {}
    assert telemetry.last_exception is None


class _FakeDocumentation:
    def __init__(self, result: DocumentationResult) -> None:
        self.result = result
        self.calls = 0

    async def lookup(
        self,
        request: object,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DocumentationResult:
        del request, controls
        self.calls += 1
        return self.result


class _FakePlanner:
    def __init__(
        self,
        documentation: _FakeDocumentation,
        result: PlanningResult,
    ) -> None:
        self._documentation = documentation
        self.result = result

    async def plan(
        self,
        state: TaskState,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult:
        del state, discovery, now, model_controls
        await self._documentation.lookup(object(), operation_controls)
        return self.result


@pytest.mark.asyncio
async def test_runtime_observer_wraps_normal_lookup_and_plan_without_injection() -> None:
    state, plan = _state_and_plan()
    snippet = _snippet()
    evidence_id = documentation_follow_up_evidence((snippet,))[0].segment_id
    plan = replace(plan, provenance_ids=(*plan.provenance_ids, evidence_id))
    planning = PlanningResult(
        PlanningDecision.PLAN,
        state,
        plan,
        1,
        1,
        "normal runtime used documentation",
    )
    documentation = _FakeDocumentation(
        DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            snippet.requested_version,
            (snippet,),
        )
    )
    planner = _FakePlanner(documentation, planning)
    session = SimpleNamespace(runner=SimpleNamespace(_planner=planner))

    telemetry = instrument_runtime_documentation(session)
    result = await planner.plan(
        state,
        cast(DiscoveryBundle, object()),
        now=NOW,
    )

    assert result is planning
    assert documentation.calls == 1
    assert telemetry.lookup_attempts == 1
    assert telemetry.evidence_by_id[evidence_id] == snippet
    assert telemetry.consumption(snippet.content_sha256) == (f"plan:{plan.plan_id}",)
