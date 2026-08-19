from __future__ import annotations

import asyncio
import json
from typing import cast

import pytest

from agent._planner_types import Plan
from agent.executor import CodeExecutor
from agent.final_review import FinalReviewDecision
from agent.final_review_runtime import (
    FinalReviewGate,
    FinalReviewer,
    build_final_review_candidate,
    final_review_report_payload,
)
from agent.state import CriterionResult, EvidenceKind, EvidenceRef
from agent.verifier import (
    CriterionVerificationResult,
    VerificationOutcome,
    VerificationReport,
    failure_signature,
)
from tests.executor_test_support import (
    NOW,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegmentKind,
    ModelControls,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import OneCTools
from tools.workspace import Workspace, WorkspacePath


class _ReviewModel:
    def __init__(self, decision: str, *, mutate: FakeWorkspace | None = None) -> None:
        self.decision = decision
        self.mutate = mutate
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        state = next(
            item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE
        )
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        if self.mutate is not None:
            self.mutate.write_bytes(
                WorkspacePath(PATH.value),
                b"Procedure Calculation()\n    Result = 99;\nEndProcedure\n",
            )
        findings: list[dict[str, object]] = []
        if self.decision == "findings":
            findings.append(
                {
                    "finding_id": "wrong-result-invariant",
                    "severity": "p1",
                    "resources": [PATH.value],
                    "invariant": "Calculation must preserve the requested result contract.",
                    "failure_scenario": "The changed module returns an unintended value.",
                    "evidence_ids": ["final-review-diff"],
                    "suggested_verification": "Add a regression that executes Calculation.",
                }
            )
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": self.decision,
                        "candidate_fingerprint": fingerprint,
                        "reason": "scripted final review",
                        "findings": findings,
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class _FailedReviewModel:
    def __init__(self, kind: ModelFailureKind) -> None:
        self.kind = kind
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del request, controls
        self.calls += 1
        return ModelTurnResult.failed(
            kind=self.kind,
            message="scripted review failure",
            duration_seconds=0.0,
        )


class _CancelledReviewModel:
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del request, controls
        raise asyncio.CancelledError


async def _verified_candidate() -> tuple[FakeWorkspace, Plan, VerificationReport]:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="final-review-attempt-1",
        now=NOW,
    )
    evidence = EvidenceRef(
        evidence_id="authoritative-designer-pass",
        kind=EvidenceKind.ACCEPTANCE,
        source="agent.verifier.designer",
        recorded_at=NOW,
        summary="Designer validation passed for the current attempt.",
        artifact_ref="memory://designer-pass",
        criterion_id="criterion-designer",
        criterion_revision=1,
        verification_kind=plan.acceptance_criteria[0].verification_kind,
        authoritative=True,
    )
    verified = execution.state.add_evidence(evidence, updated_at=NOW)
    verified = verified.set_criterion_result(
        "criterion-designer",
        CriterionResult.PASSED,
        evidence_ids=(evidence.evidence_id,),
        updated_at=NOW,
    )
    result = CriterionVerificationResult(
        "criterion-designer",
        1,
        VerificationOutcome.PASSED,
        (evidence.evidence_id,),
        "current authoritative Designer PASS",
    )
    report = VerificationReport(
        verified,
        (result,),
        False,
        failure_signature((result,)),
    )
    return workspace, plan, report


@pytest.mark.asyncio
async def test_final_review_pass_completes_same_verified_candidate() -> None:
    workspace, plan, report = await _verified_candidate()
    model = _ReviewModel("pass")
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(model),
        mutation_target="base_configuration",
    )

    result = await gate.run(report.state, plan, report, now=NOW)

    assert result.report.completed
    assert result.report.state.status.value == "completed"
    assert model.calls == 1
    review_evidence = [
        item
        for item in result.report.state.evidence
        if item.source == "agent.final-review.decision"
    ]
    assert len(review_evidence) == 1
    assert "decision=pass" in review_evidence[0].summary


@pytest.mark.asyncio
async def test_final_review_finding_returns_stable_failed_signal_for_repair() -> None:
    workspace, plan, report = await _verified_candidate()
    model = _ReviewModel("findings")
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(model),
        mutation_target="base_configuration",
    )

    result = await gate.run(report.state, plan, report, now=NOW)

    assert not result.report.completed
    assert result.report.results[0].outcome is VerificationOutcome.FAILED
    assert result.report.state.acceptance_criteria[0].result is CriterionResult.PASSED
    assert result.report.state.attempts[-1].failure_diagnosis is not None
    assert f"failure_signature={result.report.failure_signature}" in (
        result.report.state.attempts[-1].failure_diagnosis or ""
    )
    assert any(
        item.source == "agent.final-review.finding"
        for item in result.report.state.evidence
    )


@pytest.mark.asyncio
async def test_material_mutation_during_review_invalidates_pass() -> None:
    workspace, plan, report = await _verified_candidate()
    model = _ReviewModel("pass", mutate=workspace)
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(model),
        mutation_target="base_configuration",
    )

    result = await gate.run(report.state, plan, report, now=NOW)

    assert not result.report.completed
    assert result.review.decision is FinalReviewDecision.BLOCKED
    assert result.report.results[0].outcome is VerificationOutcome.BLOCKED
    assert "changed while review was running" in result.report.results[0].diagnostic
    summary = final_review_report_payload(result.report.state)
    assert summary["verdict"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [ModelFailureKind.REFUSAL, ModelFailureKind.TIMEOUT])
async def test_review_refusal_and_timeout_fail_closed(kind: ModelFailureKind) -> None:
    workspace, plan, report = await _verified_candidate()
    model = _FailedReviewModel(kind)
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(model),
        mutation_target="base_configuration",
    )

    result = await gate.run(report.state, plan, report, now=NOW)

    assert not result.report.completed
    assert result.report.results[0].outcome is VerificationOutcome.BLOCKED
    assert kind.value in result.report.results[0].diagnostic
    assert model.calls == 1


@pytest.mark.asyncio
async def test_review_cancellation_propagates_to_orchestrator_owner() -> None:
    workspace, plan, report = await _verified_candidate()
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(_CancelledReviewModel()),
        mutation_target="base_configuration",
    )

    with pytest.raises(asyncio.CancelledError):
        await gate.run(report.state, plan, report, now=NOW)


@pytest.mark.asyncio
async def test_candidate_uses_cumulative_task_diff_not_attempt_union() -> None:
    workspace, plan, report = await _verified_candidate()
    candidate = build_final_review_candidate(
        report.state,
        plan,
        report,
        cast(Workspace, workspace),
        mutation_target="base_configuration",
    )

    assert candidate.changed_resources == (PATH.value,)
    diff = next(
        item for item in candidate.evidence if item.evidence_id == "final-review-diff"
    )
    payload = json.loads(diff.content)
    assert payload["stats"][0]["path"] == PATH.value
    assert payload["current_resources"][0]["current_sha256"]


@pytest.mark.asyncio
async def test_review_rejects_partial_or_stale_green_report() -> None:
    workspace, plan, report = await _verified_candidate()
    stale_result = CriterionVerificationResult(
        "different-criterion",
        1,
        VerificationOutcome.PASSED,
        report.results[0].evidence_ids,
        "forged partial PASS",
    )
    stale_report = VerificationReport(
        report.state,
        (stale_result,),
        False,
        failure_signature((stale_result,)),
    )
    model = _ReviewModel("pass")
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(model),
        mutation_target="base_configuration",
    )

    result = await gate.run(report.state, plan, stale_report, now=NOW)

    assert not result.report.completed
    assert model.calls == 0
    assert result.report.results[0].outcome is VerificationOutcome.BLOCKED
