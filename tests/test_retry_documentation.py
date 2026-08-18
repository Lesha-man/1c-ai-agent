from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from agent._planner_types import Plan
from agent._repair_documentation import RepairDocumentationContext
from agent.retry import CorrectiveDecision, RetryController
from agent.state import EvidenceKind, EvidenceRef, TaskState
from agent.verifier import (
    CriterionVerificationResult,
    VerificationOutcome,
    VerificationReport,
)
from tests.executor_test_support import NOW, _state_and_plan
from tests.test_acceptance_retry import ScriptedRepairModel
from tools.model import ContextSegment, ContextSegmentKind
from tools.onec import DEFAULT_CONTROLS, OperationControls


def _report(state: TaskState) -> VerificationReport:
    return VerificationReport(
        state,
        (
            CriterionVerificationResult(
                "criterion-repair-docs",
                1,
                VerificationOutcome.FAILED,
                (),
                "platform method not found in server context",
            ),
        ),
        False,
        "repair-docs-controller-signature",
    )


@dataclass
class FakeRepairDocumentation:
    context: RepairDocumentationContext
    prepared_controls: list[OperationControls] = field(default_factory=list)
    recorded: list[tuple[str, ...]] = field(default_factory=list)

    async def prepare_repair(
        self,
        state: TaskState,
        plan: Plan,
        report: VerificationReport,
        controls: OperationControls,
        *,
        max_chars: int,
    ) -> RepairDocumentationContext:
        del state, plan, report
        assert max_chars > 0
        self.prepared_controls.append(controls)
        return self.context

    def record_material_use(self, evidence_ids: tuple[str, ...]) -> None:
        self.recorded.append(evidence_ids)


def _documentation_context(evidence_id: str) -> RepairDocumentationContext:
    return RepairDocumentationContext(
        segments=(
            ContextSegment(
                evidence_id,
                ContextSegmentKind.TOOL_EVIDENCE,
                "bounded exact-version official 1C evidence",
                "official-docs:test",
            ),
        ),
        evidence_ids=(evidence_id,),
    )


def _stop_model(evidence_id: str) -> ScriptedRepairModel:
    return ScriptedRepairModel(
        [
            {
                "decision": "stop_failed",
                "diagnosis": "The failure is platform-semantic.",
                "justification": "The cited official evidence rules out a safe source retry.",
                "evidence_ids": [evidence_id],
                "edits": [],
                "verification_only": False,
            }
        ]
    )


@pytest.mark.asyncio
async def test_retry_accepts_new_documentation_without_leaking_non_durable_id() -> None:
    state, plan = _state_and_plan()
    evidence_id = "official-doc-evidence"
    documentation = FakeRepairDocumentation(_documentation_context(evidence_id))
    model = _stop_model(evidence_id)
    controller = RetryController(model, documentation=documentation)

    action = await controller.propose(state, plan, _report(state))

    assert action.decision is CorrectiveDecision.STOP_FAILED
    assert action.evidence_ids == ()
    assert action.model_turn_consumed
    assert model.calls == 1
    assert documentation.prepared_controls == [DEFAULT_CONTROLS]
    assert documentation.recorded == [(evidence_id,)]


@pytest.mark.asyncio
async def test_retry_preserves_plan_documentation_already_durable_in_state() -> None:
    state, plan = _state_and_plan()
    evidence_id = "official-doc-durable"
    state = state.add_evidence(
        EvidenceRef(
            evidence_id=evidence_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source="official-docs:1c-dn.com",
            recorded_at=NOW,
            summary="exact-version official 1C evidence",
            artifact_ref="https://1c-dn.com/library/platform-semantics/",
        ),
        updated_at=NOW,
    )
    documentation = FakeRepairDocumentation(_documentation_context(evidence_id))
    model = _stop_model(evidence_id)
    controller = RetryController(model, documentation=documentation)

    action = await controller.propose(state, plan, _report(state))

    assert action.evidence_ids == (evidence_id,)
    assert documentation.recorded == [(evidence_id,)]


@pytest.mark.asyncio
async def test_retry_documentation_safety_blocker_stops_before_model_turn() -> None:
    state, plan = _state_and_plan()
    documentation = FakeRepairDocumentation(
        RepairDocumentationContext(
            blocked_reason="repair documentation durable cache is malformed"
        )
    )
    model = ScriptedRepairModel([])
    controller = RetryController(model, documentation=documentation)

    action = await controller.propose(state, plan, _report(state))

    assert action.decision is CorrectiveDecision.BLOCKED
    assert not action.model_turn_consumed
    assert model.calls == 0
    assert documentation.recorded == []


@pytest.mark.asyncio
async def test_retry_documentation_external_dependency_is_distinct() -> None:
    state, plan = _state_and_plan()
    documentation = FakeRepairDocumentation(
        RepairDocumentationContext(
            blocked_reason="exact-version official documentation returned no result",
            external_dependency=True,
        )
    )
    model = ScriptedRepairModel([])
    controller = RetryController(model, documentation=documentation)

    action = await controller.propose(state, plan, _report(state))

    assert action.decision is CorrectiveDecision.EXTERNAL_DEPENDENCY
    assert not action.model_turn_consumed
    assert model.calls == 0
