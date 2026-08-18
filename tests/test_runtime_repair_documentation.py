from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from agent._executor_types import SourceEdit
from agent._orchestrator_types import OrchestrationDecision, OrchestrationResult
from agent._planner_documentation import (
    PlannerDocumentationOperation,
    PlannerDocumentationRequest,
    documentation_state_evidence,
)
from agent._planner_types import Plan
from agent._repair_documentation import current_repair_operation_controls
from agent.state import TaskState
from agent.verifier import (
    CriterionVerificationResult,
    VerificationOutcome,
    VerificationReport,
)
from integrations.runtime_repair_documentation import (
    RuntimeDocumentationOrchestrator,
    RuntimeRepairDocumentation,
)
from tests.executor_test_support import NOW, _state_and_plan
from tests.test_runtime_documentation import FakeProvider, _service
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.onec_docs import DocumentationResult, DocumentationSearchRequest, DocumentationStatus


@dataclass
class NoResultProvider(FakeProvider):
    async def search(self, request: DocumentationSearchRequest) -> DocumentationResult:
        self.searches.append(request)
        return DocumentationResult(
            DocumentationStatus.NO_RESULT,
            request.requested_version,
            message="no exact-version result",
        )


@dataclass
class CancelledProvider(FakeProvider):
    async def search(self, request: DocumentationSearchRequest) -> DocumentationResult:
        self.searches.append(request)
        raise asyncio.CancelledError


def _report(state: TaskState, diagnostic: str) -> VerificationReport:
    return VerificationReport(
        state,
        (
            CriterionVerificationResult(
                "criterion-repair",
                1,
                VerificationOutcome.FAILED,
                (),
                diagnostic,
            ),
        ),
        False,
        "repair-docs-failure-signature",
    )


async def _plan_with_documentation(
    tmp_path: Path,
    provider: FakeProvider,
) -> tuple[TaskState, Plan, RuntimeRepairDocumentation, str]:
    state, plan = _state_and_plan()
    service = _service(tmp_path, provider)
    result = await service.lookup(
        PlannerDocumentationRequest(
            PlannerDocumentationOperation.SEARCH,
            "planner needed exact platform semantics",
            query="platform semantics",
        ),
        OperationControls(),
    )
    evidence = documentation_state_evidence(result.snippets, recorded_at=NOW)[0]
    state = state.add_evidence(evidence, updated_at=NOW)
    plan = replace(plan, provenance_ids=(*plan.provenance_ids, evidence.evidence_id))
    return (
        state,
        plan,
        RuntimeRepairDocumentation(service, task_dir=tmp_path / "task"),
        evidence.evidence_id,
    )


@pytest.mark.asyncio
async def test_source_only_repair_does_not_fetch_documentation(tmp_path: Path) -> None:
    provider = FakeProvider()
    state, plan = _state_and_plan()
    repair = RuntimeRepairDocumentation(
        _service(tmp_path, provider),
        task_dir=tmp_path / "task",
    )

    context = await repair.prepare_repair(
        state,
        plan,
        _report(state, "generated source assertion mismatch"),
        OperationControls(),
        max_chars=8_000,
    )

    assert context.segments == ()
    assert context.evidence_ids == ()
    assert context.blocked_reason is None
    assert provider.searches == []
    assert repair.report_payload() is None


@pytest.mark.asyncio
async def test_plan_used_documentation_is_reused_without_new_lookup(tmp_path: Path) -> None:
    provider = FakeProvider()
    state, plan, repair, evidence_id = await _plan_with_documentation(tmp_path, provider)
    assert len(provider.searches) == 1

    context = await repair.prepare_repair(
        state,
        plan,
        _report(state, "generated source assertion mismatch"),
        OperationControls(),
        max_chars=8_000,
    )

    assert len(provider.searches) == 1
    assert context.blocked_reason is None
    assert context.evidence_ids == (evidence_id,)
    assert context.segments[0].segment_id == evidence_id


@pytest.mark.asyncio
async def test_semantic_repair_uses_one_sanitized_lookup_and_reuses_it(tmp_path: Path) -> None:
    provider = FakeProvider()
    state, plan = _state_and_plan()
    repair = RuntimeRepairDocumentation(
        _service(tmp_path, provider),
        task_dir=tmp_path / "task",
    )
    proprietary = "Catalog.CustomerSecret.Form.SecretForm"
    diagnostic = f"1C runtime method not found in server context: {proprietary}"

    first = await repair.prepare_repair(
        state,
        plan,
        _report(state, diagnostic),
        OperationControls(),
        max_chars=8_000,
    )
    second = await repair.prepare_repair(
        state,
        plan,
        _report(state, diagnostic),
        OperationControls(),
        max_chars=8_000,
    )

    assert first.blocked_reason is None
    assert second.blocked_reason is None
    assert len(provider.searches) == 1
    query = provider.searches[0].query
    assert proprietary not in query
    assert query.startswith("1C 8.3 official platform semantics:")
    assert "runtime semantics" in query
    assert "server context" in query
    assert "method availability" in query
    assert second.evidence_ids == first.evidence_ids

    exhausted = await repair.prepare_repair(
        state,
        plan,
        _report(state, "transaction semantics failed after retry"),
        OperationControls(),
        max_chars=8_000,
    )
    assert exhausted.blocked_reason is not None
    assert "lookup budget is exhausted" in exhausted.blocked_reason
    assert len(provider.searches) == 1


@pytest.mark.asyncio
async def test_required_semantic_lookup_fails_closed_on_no_result(tmp_path: Path) -> None:
    provider = NoResultProvider()
    state, plan = _state_and_plan()
    repair = RuntimeRepairDocumentation(
        _service(tmp_path, provider),
        task_dir=tmp_path / "task",
    )

    context = await repair.prepare_repair(
        state,
        plan,
        _report(state, "managed form server context platform method not found"),
        OperationControls(),
        max_chars=8_000,
    )

    assert context.blocked_reason is not None
    assert "exact-version official documentation" in context.blocked_reason
    assert len(provider.searches) == 1
    report = repair.report_payload()
    assert report is not None
    assert report["lookup_status"] == DocumentationStatus.NO_RESULT.value


@pytest.mark.asyncio
async def test_cancelled_lookup_is_not_replayed_after_resume(tmp_path: Path) -> None:
    provider = CancelledProvider()
    state, plan = _state_and_plan()
    repair = RuntimeRepairDocumentation(
        _service(tmp_path, provider),
        task_dir=tmp_path / "task",
    )
    diagnostic = "platform method not found in server context"

    with pytest.raises(asyncio.CancelledError):
        await repair.prepare_repair(
            state,
            plan,
            _report(state, diagnostic),
            OperationControls(),
            max_chars=8_000,
        )
    assert len(provider.searches) == 1
    interrupted = repair.report_payload()
    assert interrupted is not None
    assert interrupted["lookup_status"] == "in-progress"

    resumed_provider = FakeProvider()
    resumed = RuntimeRepairDocumentation(
        _service(tmp_path, resumed_provider),
        task_dir=tmp_path / "task",
    )
    context = await resumed.prepare_repair(
        state,
        plan,
        _report(state, diagnostic),
        OperationControls(),
        max_chars=8_000,
    )

    assert context.blocked_reason is not None
    assert "interrupted" in context.blocked_reason
    assert resumed_provider.searches == []


@pytest.mark.asyncio
async def test_material_use_records_only_injected_documentation(tmp_path: Path) -> None:
    provider = FakeProvider()
    state, plan = _state_and_plan()
    repair = RuntimeRepairDocumentation(
        _service(tmp_path, provider),
        task_dir=tmp_path / "task",
    )
    context = await repair.prepare_repair(
        state,
        plan,
        _report(state, "platform method not found in server context"),
        OperationControls(),
        max_chars=8_000,
    )
    assert context.evidence_ids

    repair.record_material_use(("not-injected", context.evidence_ids[0]))

    payload = repair.report_payload()
    assert payload is not None
    assert payload["materially_used_evidence_ids"] == [context.evidence_ids[0]]


class _ControlsProbeOrchestrator:
    def __init__(self, expected: OperationControls) -> None:
        self.expected = expected
        self.seen = False

    async def run(
        self,
        state: TaskState,
        plan: Plan,
        edits: tuple[SourceEdit, ...],
        *,
        now: Callable[[], str],
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OrchestrationResult:
        del plan, edits, now
        assert controls is self.expected
        assert current_repair_operation_controls() is self.expected
        self.seen = True
        return OrchestrationResult(OrchestrationDecision.BLOCKED, state, "probe")


@pytest.mark.asyncio
async def test_orchestrator_binds_and_resets_real_operation_controls() -> None:
    state, plan = _state_and_plan()
    controls = OperationControls(timeout_seconds=17.0)
    inner = _ControlsProbeOrchestrator(controls)
    orchestrator = RuntimeDocumentationOrchestrator(inner)

    result = await orchestrator.run(
        state,
        plan,
        (),
        now=lambda: NOW,
        controls=controls,
    )

    assert result.reason == "probe"
    assert inner.seen
    assert current_repair_operation_controls() is DEFAULT_CONTROLS
