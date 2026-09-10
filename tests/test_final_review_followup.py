from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent.final_review import (
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
)
from agent.final_review_followup import ReadOnlyFinalReviewer
from tests.executor_test_support import PATH, FakeTools, FakeWorkspace
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    RawToolCall,
    normalize_response,
)
from tools.onec import (
    Capability,
    CapabilityName,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
    TextSnapshot,
)
from tools.workspace import WorkspacePath


class ReadOnlyTools(FakeTools):
    def __init__(self, workspace: FakeWorkspace) -> None:
        super().__init__(workspace)
        self.capability_overrides[CapabilityName.READ_TEXT] = Capability(
            CapabilityName.READ_TEXT,
            True,
            MutationEffect.READ_ONLY,
            True,
            False,
            True,
        )
        self.read_calls = 0

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        self.read_calls += 1
        raw = self.workspace.read_bytes(WorkspacePath(path.value))
        snapshot = TextSnapshot(path, raw.decode(), hashlib.sha256(raw).hexdigest())
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=snapshot,
        )


class FollowUpThenPassModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        names = {item.name for item in request.tools}
        assert CapabilityName.READ_TEXT in names
        assert CapabilityName.WRITE_TEXT not in names
        if self.calls == 1:
            return normalize_response(
                request,
                RawModelResponse(
                    ModelFinishReason.TOOL_CALLS,
                    tool_calls=(
                        RawToolCall(
                            "review-read",
                            CapabilityName.READ_TEXT.value,
                            json.dumps({"path": PATH.value}),
                        ),
                    ),
                ),
                duration_seconds=0.0,
            )
        state = next(item for item in request.segments if item.segment_id == "final-review-state")
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        visible = "\n".join(item.content for item in request.segments)
        assert "final-review-followup-review-read" in visible
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "bounded read-only evidence resolved the question",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class DuplicateFollowUpModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.TOOL_CALLS,
                tool_calls=(
                    RawToolCall(
                        f"review-read-{self.calls}",
                        CapabilityName.READ_TEXT.value,
                        json.dumps({"path": PATH.value}),
                    ),
                ),
            ),
            duration_seconds=0.0,
        )


class PassModel:
    def __init__(self) -> None:
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        state = next(item for item in request.segments if item.segment_id == "final-review-state")
        fingerprint = json.loads(state.content)["candidate_fingerprint"]
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": "pass",
                        "candidate_fingerprint": fingerprint,
                        "reason": "scripted pass",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


def _candidate(attempts: list[dict[str, object]]) -> FinalReviewCandidate:
    return FinalReviewCandidate(
        task_id="review-followup-task",
        goal="review a bounded verified candidate",
        changed_resources=(PATH.value,),
        mutation_target="base_configuration",
        evidence=(
            FinalReviewEvidence(
                "final-review-plan",
                FinalReviewEvidenceKind.PLAN,
                "{}",
                "plan",
            ),
            FinalReviewEvidence(
                "final-review-diff",
                FinalReviewEvidenceKind.DIFF,
                "{}",
                "diff",
            ),
            FinalReviewEvidence(
                "final-review-verification",
                FinalReviewEvidenceKind.VERIFICATION,
                "{}",
                "verification",
            ),
            FinalReviewEvidence(
                "final-review-attempts",
                FinalReviewEvidenceKind.ATTEMPT,
                json.dumps({"attempts": attempts}),
                "attempts",
            ),
        ),
    )


@pytest.mark.asyncio
async def test_final_reviewer_can_request_bounded_read_only_evidence_before_pass() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = FollowUpThenPassModel()
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))

    invocation = await reviewer.review(
        _candidate([{"changed_resources": [PATH.value], "failure_diagnosis": None}]),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert model.calls == 2
    assert tools.read_calls == 1


@pytest.mark.asyncio
async def test_duplicate_read_only_follow_up_is_blocked_without_replay() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = DuplicateFollowUpModel()
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))

    invocation = await reviewer.review(
        _candidate([{"changed_resources": [PATH.value], "failure_diagnosis": None}]),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.BLOCKED
    assert "repeated" in invocation.result.reason
    assert model.calls == 2
    assert tools.read_calls == 1


@pytest.mark.asyncio
async def test_re_review_is_blocked_without_new_material_repair_attempt() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = PassModel()
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))

    invocation = await reviewer.review(
        _candidate(
            [
                {
                    "changed_resources": [PATH.value],
                    "failure_diagnosis": (
                        "failure_signature=abc; final_review=final adversarial review found "
                        "blocking correctness defects"
                    ),
                }
            ]
        ),
        round_number=2,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.BLOCKED
    assert "new material attempt" in invocation.result.reason
    assert model.calls == 0


@pytest.mark.asyncio
async def test_re_review_is_allowed_after_new_material_repair_attempt() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = PassModel()
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))

    invocation = await reviewer.review(
        _candidate(
            [
                {
                    "changed_resources": [PATH.value],
                    "failure_diagnosis": (
                        "failure_signature=abc; final_review=final adversarial review found "
                        "blocking correctness defects"
                    ),
                },
                {
                    "changed_resources": [PATH.value],
                    "failure_diagnosis": None,
                },
            ]
        ),
        round_number=2,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert model.calls == 1


@pytest.mark.asyncio
async def test_re_review_is_allowed_after_authoritative_failure_material_repair() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = PassModel()
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))

    invocation = await reviewer.review(
        _candidate(
            [
                {
                    "changed_resources": [PATH.value],
                    "failure_diagnosis": (
                        "failure_signature=abc; criterion-designer=failed:configuration_check failed"
                    ),
                },
                {
                    "changed_resources": [PATH.value],
                    "failure_diagnosis": None,
                },
            ]
        ),
        round_number=2,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert model.calls == 1


@pytest.mark.asyncio
async def test_re_review_is_blocked_for_new_attempt_without_material_change() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = PassModel()
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))

    invocation = await reviewer.review(
        _candidate(
            [
                {
                    "changed_resources": [PATH.value],
                    "failure_diagnosis": "failure_signature=abc; criterion-designer=failed",
                },
                {
                    "changed_resources": [],
                    "failure_diagnosis": None,
                },
            ]
        ),
        round_number=2,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.BLOCKED
    assert "material repair" in invocation.result.reason
    assert model.calls == 0
