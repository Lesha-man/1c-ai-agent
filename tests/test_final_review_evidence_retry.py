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
from agent.final_review_evidence_retry import EvidenceRetryFinalReviewer
from tests.executor_test_support import PATH, FakeTools, FakeWorkspace
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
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
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, raw.decode(), hashlib.sha256(raw).hexdigest()),
        )


class BlockThenPassModel:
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
        if self.calls == 1:
            decision = "blocked"
            reason = "Visible bounded diff is insufficient to establish the form invariant."
        else:
            visible = "\n".join(item.content for item in request.segments)
            assert "post-block-evidence" in visible
            assert "final-review-auto-read-" in visible
            decision = "pass"
            reason = "Exact read-only source evidence resolves the bounded-diff uncertainty."
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(
                    {
                        "decision": decision,
                        "candidate_fingerprint": fingerprint,
                        "reason": reason,
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


class AlwaysBlockedModel:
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
                        "decision": "blocked",
                        "candidate_fingerprint": fingerprint,
                        "reason": "Still cannot safely decide after visible evidence.",
                        "findings": [],
                    }
                ),
            ),
            duration_seconds=0.0,
        )


def _candidate(*, truncated: bool) -> FinalReviewCandidate:
    return FinalReviewCandidate(
        task_id="review-evidence-retry",
        goal="Review one verified managed-form change.",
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
        ),
        truncated=truncated,
        truncation_reasons=("diff-context-bound",) if truncated else (),
    )


@pytest.mark.asyncio
async def test_truncated_direct_block_gets_one_exact_read_only_evidence_retry() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = BlockThenPassModel()
    reviewer = EvidenceRetryFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=lambda: None,
        operation_controls_supplier=lambda controls: OperationControls(
            timeout_seconds=controls.timeout_seconds,
            deadline=controls.deadline,
        ),
    )

    invocation = await reviewer.review(
        _candidate(truncated=True),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.PASS
    assert model.calls == 2
    assert tools.read_calls == 1


@pytest.mark.asyncio
async def test_non_truncated_direct_block_is_not_retried() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = AlwaysBlockedModel()
    reviewer = EvidenceRetryFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=lambda: None,
        operation_controls_supplier=lambda controls: OperationControls(
            timeout_seconds=controls.timeout_seconds,
            deadline=controls.deadline,
        ),
    )

    invocation = await reviewer.review(
        _candidate(truncated=False),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.BLOCKED
    assert model.calls == 1
    assert tools.read_calls == 0


@pytest.mark.asyncio
async def test_repeated_block_after_exact_read_remains_fail_closed() -> None:
    workspace = FakeWorkspace()
    tools = ReadOnlyTools(workspace)
    model = AlwaysBlockedModel()
    reviewer = EvidenceRetryFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=lambda: None,
        operation_controls_supplier=lambda controls: OperationControls(
            timeout_seconds=controls.timeout_seconds,
            deadline=controls.deadline,
        ),
    )

    invocation = await reviewer.review(
        _candidate(truncated=True),
        round_number=1,
        controls=DEFAULT_MODEL_CONTROLS,
    )

    assert invocation.result.decision is FinalReviewDecision.BLOCKED
    assert model.calls == 2
    assert tools.read_calls == 1
    assert invocation.result.candidate_fingerprint != _candidate(truncated=True).fingerprint
