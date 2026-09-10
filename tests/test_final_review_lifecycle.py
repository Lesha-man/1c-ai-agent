from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import replace
from typing import cast

import pytest

from agent.executor import CodeExecutor
from agent.final_review_runtime import (
    FinalReviewAcceptanceVerifier,
    FinalReviewer,
    FinalReviewGate,
    build_final_review_candidate,
    final_review_report_payload,
)
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from agent.state import TaskStatus
from agent.verifier import AcceptanceVerifier, VerificationReport
from integrations.runtime_final_review import attach_runtime_final_review
from tests.executor_test_support import (
    NOW,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegmentKind,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import OneCTools
from tools.workspace import Workspace, WorkspacePath

REPAIRED = "Procedure Calculation()\n    Result = 3;\nEndProcedure\n"


class SequencedReviewModel:
    def __init__(
        self,
        decisions: tuple[str, ...],
        *,
        call_log: list[str] | None = None,
    ) -> None:
        self._decisions = deque(decisions)
        self._call_log = call_log
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        if self._call_log is not None:
            self._call_log.append("adversarial_review")
        decision = self._decisions.popleft()
        state_segment = next(
            item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE
        )
        fingerprint = json.loads(state_segment.content)["candidate_fingerprint"]
        findings: list[dict[str, object]] = []
        if decision == "findings":
            findings.append(
                {
                    "finding_id": "p2-edge-contract",
                    "severity": "p2",
                    "resources": [PATH.value],
                    "invariant": (
                        "The changed calculation must preserve the requested edge contract."
                    ),
                    "failure_scenario": (
                        "The direct acceptance check proves configuration validity but does not "
                        "exercise the calculation result that the current source returns."
                    ),
                    "evidence_ids": ["final-review-diff", "final-review-verification"],
                    "suggested_verification": (
                        "Add a regression that executes Calculation and checks its result."
                    ),
                }
            )
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": decision,
                        "candidate_fingerprint": fingerprint,
                        "reason": "scripted adversarial review",
                        "findings": findings,
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class RepairModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        current_sha = hashlib.sha256(UPDATED.encode()).hexdigest()
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "retry",
                        "diagnosis": "final review found an unexercised correctness defect",
                        "justification": (
                            "change the scoped source materially and re-run verification"
                        ),
                        "evidence_ids": [],
                        "edits": [
                            {
                                "path": PATH.value,
                                "expected_sha256": current_sha,
                                "content": REPAIRED,
                            }
                        ],
                        "verification_only": False,
                    }
                ),
            ),
            duration_seconds=0.0,
        )


@pytest.mark.asyncio
async def test_finding_repairs_reverifies_and_requires_fresh_review_pass() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    repair_model = RepairModel()
    review_model = SequencedReviewModel(("findings", "pass"), call_log=tools.calls)
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(repair_model),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        review_model,
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert result.state.status is TaskStatus.COMPLETED
    assert len(result.state.attempts) == 2
    assert result.state.attempts[0].failure_diagnosis is not None
    assert "failure_signature=" in (result.state.attempts[0].failure_diagnosis or "")
    assert workspace.read_bytes(WorkspacePath(PATH.value)).decode() == REPAIRED
    assert repair_model.calls == 1
    assert review_model.calls == 2
    assert tools.calls.count("load_changes") == 1
    assert tools.calls.index("load_changes") > max(
        index for index, call in enumerate(tools.calls) if call == "adversarial_review"
    )
    summary = final_review_report_payload(result.state)
    assert summary["verdict"] == "pass"
    assert summary["rounds"] == 2
    assert summary["re_review_count"] == 1
    assert summary["finding_count"] == 1


@pytest.mark.asyncio
async def test_clean_candidate_reviews_once_before_expensive_verification() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    review_model = SequencedReviewModel(("pass",), call_log=tools.calls)
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(RepairModel()),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        review_model,
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert review_model.calls == 1
    assert tools.calls.count("load_changes") == 1
    assert tools.calls.index("adversarial_review") < tools.calls.index("load_changes")
    summary = final_review_report_payload(result.state)
    assert summary["expensive_verification_invocations"] == 1
    assert summary["expensive_verification_avoided_by_review"] == 0


@pytest.mark.asyncio
async def test_material_source_mutation_invalidates_review_binding() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    review_model = SequencedReviewModel(("pass",))
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(review_model),
        mutation_target="base_configuration",
    )
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        before_load_review=gate.run_before_load,
    ).execute(state, plan, (_edit(),), attempt_id="stale-binding-1", now=NOW)
    workspace.write_bytes(WorkspacePath(PATH.value), REPAIRED.encode())

    report = await FinalReviewAcceptanceVerifier(
        AcceptanceVerifier(cast(OneCTools, tools)),
        gate,
    ).verify(execution.state, plan, now=NOW)

    assert not report.completed
    assert report.results[0].outcome.value == "blocked"
    assert "missing or stale" in report.results[0].diagnostic
    assert review_model.calls == 1


@pytest.mark.asyncio
async def test_candidate_exposes_attempt_mutation_and_retry_classification() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(state, plan, (_edit(),), attempt_id="review-classification-1", now=NOW)
    authoritative = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )
    review_state = replace(authoritative.state, status=TaskStatus.VERIFYING, updated_at=NOW)
    review_report = VerificationReport(
        review_state,
        authoritative.results,
        False,
        authoritative.failure_signature,
    )

    candidate = build_final_review_candidate(
        review_state,
        plan,
        review_report,
        cast(Workspace, workspace),
        mutation_target="base_configuration",
    )
    attempts_evidence = next(
        item for item in candidate.evidence if item.evidence_id == "final-review-attempts"
    )
    payload = json.loads(attempts_evidence.content)
    outcomes = payload["attempts"][-1]["tool_outcomes"]

    assert outcomes
    assert all("mutation_state" in item for item in outcomes)
    assert all("retryability" in item for item in outcomes)
    assert all("failure_kind" in item for item in outcomes)


@pytest.mark.asyncio
async def test_wrapper_rejects_authoritative_verification_without_current_review_pass() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(state, plan, (_edit(),), attempt_id="review-wrapper-1", now=NOW)
    review_model = SequencedReviewModel(("findings",))
    verifier = FinalReviewAcceptanceVerifier(
        AcceptanceVerifier(cast(OneCTools, tools)),
        FinalReviewGate(
            cast(Workspace, workspace),
            FinalReviewer(review_model),
            mutation_target="base_configuration",
        ),
    )

    report = await verifier.verify(execution.state, plan, now=NOW)

    assert not report.completed
    assert report.state.status is TaskStatus.VERIFYING
    assert review_model.calls == 0
    assert "adversarial review" in report.results[0].diagnostic


@pytest.mark.asyncio
async def test_repeated_equivalent_review_finding_stops_without_second_repair_turn() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    repair_model = RepairModel()
    review_model = SequencedReviewModel(("findings", "findings"))
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(repair_model),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        review_model,
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.FAILED
    assert result.state.status is TaskStatus.FAILED
    assert "identical deterministic failure signature" in result.reason
    assert repair_model.calls == 1
    assert review_model.calls == 2
    summary = final_review_report_payload(result.state)
    assert summary["rounds"] == 2
    assert summary["finding_count"] == 2


class MalformedReviewModel:
    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        state_segment = next(
            item for item in request.segments if item.kind is ContextSegmentKind.TASK_STATE
        )
        fingerprint = json.loads(state_segment.content)["candidate_fingerprint"]
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "findings",
                        "candidate_fingerprint": fingerprint,
                        "reason": "malformed scripted finding",
                        "findings": [
                            {
                                "finding_id": "missing-required-fields",
                                "severity": "p2",
                                "resources": [PATH.value],
                            }
                        ],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


@pytest.mark.asyncio
async def test_malformed_review_finding_fails_closed_without_completion() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(RepairModel()),
    )
    attach_runtime_final_review(
        orchestrator,
        cast(Workspace, workspace),
        MalformedReviewModel(),
    )

    result = await orchestrator.run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.BLOCKED
    assert result.report is None or not result.report.completed
    assert "load_changes" not in tools.calls
    assert "final_review=" in result.reason
