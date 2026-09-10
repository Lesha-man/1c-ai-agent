from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import cast

import pytest

from agent._executor_ops import BeforeLoadReviewResult
from agent.change_policy import MutationTarget
from agent.executor import CodeExecutor, ExecutionDecision
from agent.final_review_runtime import (
    FinalReviewAcceptanceVerifier,
    FinalReviewer,
    FinalReviewGate,
    _candidate_binding,
    build_final_review_candidate,
    final_review_report_payload,
)
from agent.metadata_executor import MetadataExecutor
from agent.planner import Plan
from agent.retry import build_corrective_context
from agent.state import TaskState
from agent.verifier import AcceptanceVerifier, VerificationReport, execution_failure_report
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tests.test_metadata_executor import (
    OTHER_WS,
    PROVENANCE,
    SOURCE_WS,
    TARGET,
    FakeMetadataTools,
    FakePlatformTools,
    MetadataWorkspace,
)
from tests.test_metadata_executor import (
    _request as metadata_request,
)
from tests.test_metadata_executor import (
    _state_and_plan as metadata_state_and_plan,
)
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttestationResult,
    MetadataAttributeAttestation,
    MetadataOperationName,
    MetadataTools,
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
from tools.onec import OneCTools, OperationControls, OperationResult, OperationStatus
from tools.workspace import Workspace, WorkspacePath

_CANONICAL_XML = (
    b"<Catalog>\n"
    b"  <Properties><Name>GoldenItem</Name></Properties>\n"
    b"  <ChildObjects><Attribute><Properties><Name>NewField</Name></Properties>"
    b"</Attribute></ChildObjects>\n"
    b"</Catalog>\n"
)


class _ReviewModel:
    def __init__(self, decision: str) -> None:
        self.decision = decision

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
        findings: list[dict[str, object]] = []
        if self.decision == "findings":
            findings.append(
                {
                    "finding_id": "codex-regression",
                    "severity": "p1",
                    "resources": [PATH.value],
                    "invariant": "The reviewed source must preserve the requested behavior.",
                    "failure_scenario": "The current candidate violates the reviewed behavior.",
                    "evidence_ids": ["final-review-diff", "final-review-plan"],
                    "suggested_verification": "Repair the source and re-run the scoped checks.",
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
                        "reason": "scripted Codex regression review",
                        "findings": findings,
                    }
                ),
            ),
            duration_seconds=0.0,
        )


@pytest.mark.asyncio
async def test_blocked_preload_review_rolls_back_candidate() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()

    async def blocked_review(
        reviewed_state: TaskState,
        reviewed_plan: Plan,
        *,
        now: str,
        controls: OperationControls,
    ) -> BeforeLoadReviewResult:
        del reviewed_plan, now, controls
        return BeforeLoadReviewResult(
            reviewed_state,
            False,
            True,
            "review infrastructure blocked",
            "blocked-review-signature",
        )

    result = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        before_load_review=blocked_review,
    ).execute(state, plan, (_edit(),), attempt_id="blocked-review-1", now=NOW)

    assert result.decision is ExecutionDecision.BLOCKED
    assert result.rolled_back
    assert workspace.rollback_count == 1
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
    assert "load_changes" not in tools.calls


@pytest.mark.asyncio
async def test_review_findings_are_materialized_in_corrective_context() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(_ReviewModel("findings")),
        mutation_target="base_configuration",
    )

    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        before_load_review=gate.run_before_load,
    ).execute(state, plan, (_edit(),), attempt_id="finding-context-1", now=NOW)

    assert execution.decision is ExecutionDecision.FAILED
    report = execution_failure_report(
        execution.state,
        plan,
        reason=execution.reason,
        now=NOW,
    )
    context = build_corrective_context(report.state, plan, report)
    payload = json.loads(context.content)
    finding = next(
        item
        for item in payload["failure_evidence"]
        if item["source"] == "agent.final-review.finding"
    )

    assert finding["evidence_id"] in context.evidence_ids
    assert "requested behavior" in finding["summary"]
    assert "load_changes" not in tools.calls


@pytest.mark.asyncio
async def test_review_candidate_contains_planned_verification_intent() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(state, plan, (_edit(),), attempt_id="plan-context-1", now=NOW)

    candidate = build_final_review_candidate(
        execution.state,
        plan,
        VerificationReport(execution.state, (), False, ""),
        cast(Workspace, workspace),
        mutation_target="base_configuration",
    )
    plan_evidence = next(
        item for item in candidate.evidence if item.evidence_id == "final-review-plan"
    )
    payload = json.loads(plan_evidence.content)

    assert payload["verification_steps"] == [
        {
            "capability": "check_configuration",
            "criterion_ids": ["criterion-designer"],
            "kind": "designer",
            "resource_ids": ["source"],
            "summary": "Run the required Designer configuration check.",
            "verification_id": "designer-check",
        }
    ]


@pytest.mark.asyncio
async def test_late_stale_binding_reports_blocked_terminal_verdict() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(_ReviewModel("pass")),
        mutation_target="base_configuration",
    )
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        before_load_review=gate.run_before_load,
    ).execute(state, plan, (_edit(),), attempt_id="stale-telemetry-1", now=NOW)
    workspace.write_bytes(WorkspacePath(PATH.value), (UPDATED + "// drift\n").encode())

    report = await FinalReviewAcceptanceVerifier(
        AcceptanceVerifier(cast(OneCTools, tools)),
        gate,
    ).verify(execution.state, plan, now=NOW)
    summary = final_review_report_payload(report.state)

    assert not report.completed
    assert report.results[0].outcome.value == "blocked"
    assert summary["verdict"] == "blocked"
    assert summary["context_block_count"] == 1


class _ThreadProbeGate:
    def __init__(self) -> None:
        self.ran_off_event_loop = False

    def authorize_authoritative_verification(
        self,
        state: TaskState,
        plan: object,
    ) -> tuple[str | None, str | None]:
        del state, plan
        self.ran_off_event_loop = threading.current_thread() is not threading.main_thread()
        return None, "thread-probe blocked"


@pytest.mark.asyncio
async def test_authorization_filesystem_gate_is_offloaded_from_event_loop() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    probe = _ThreadProbeGate()

    report = await FinalReviewAcceptanceVerifier(
        AcceptanceVerifier(cast(OneCTools, tools)),
        cast(FinalReviewGate, probe),
    ).verify(state, plan, now=NOW)

    assert not report.completed
    assert probe.ran_off_event_loop


def test_scoped_extension_binding_detects_tail_drift_beyond_truncated_patch(
    tmp_path: Path,
) -> None:
    base_root = tmp_path / "base"
    extension_root = tmp_path / "extension"
    for root in (base_root, extension_root):
        source = root / PATH.value
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"old-line\n" * 30_000)

    workspace = ScopedRuntimeWorkspace(
        base_root,
        extension_root,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    state, plan = _state_and_plan()
    baseline = workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    changed = b"new-line\n" * 30_000
    workspace.write_bytes(WorkspacePath(PATH.value), changed)

    first_diff = workspace.diff(baseline, max_patch_chars=200_000)
    first_binding = _candidate_binding(
        state,
        plan,
        cast(Workspace, workspace),
        mutation_target="extension",
    )
    tail_drift = changed[:-1] + b"X"
    workspace.write_bytes(WorkspacePath(PATH.value), tail_drift)
    second_diff = workspace.diff(baseline, max_patch_chars=200_000)
    second_binding = _candidate_binding(
        state,
        plan,
        cast(Workspace, workspace),
        mutation_target="extension",
    )

    assert first_diff.truncated and second_diff.truncated
    assert first_diff.patch == second_diff.patch
    assert first_diff.stats[0].after_size == second_diff.stats[0].after_size
    assert first_binding != second_binding


class _CanonicalizingPlatform(FakePlatformTools):
    async def update_database(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        result = await super().update_database(controls)
        if result.succeeded:
            self.database_source = _CANONICAL_XML
        return result


class _CanonicalMetadataTools(FakeMetadataTools):
    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        del controls
        typed_request = metadata_request()
        assert request == typed_request
        self.attest_calls += 1
        current = self.workspace.read_bytes(SOURCE_WS)
        return MetadataAttestationResult(
            MetadataOperationName.ADD_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            0.01,
            typed_request,
            attestation=MetadataAttributeAttestation(
                TARGET,
                typed_request.attribute,
                SOURCE_WS,
                hashlib.sha256(current).hexdigest(),
                PROVENANCE.attestation_id,
            ),
        )


async def _canonical_metadata_execution() -> tuple[
    MetadataWorkspace,
    _CanonicalizingPlatform,
    Plan,
    FinalReviewGate,
    TaskState,
]:
    workspace = MetadataWorkspace()
    metadata = _CanonicalMetadataTools(workspace)
    platform = _CanonicalizingPlatform(workspace)
    state, plan = metadata_state_and_plan()
    gate = FinalReviewGate(
        cast(Workspace, workspace),
        FinalReviewer(_ReviewModel("pass")),
        mutation_target="base_configuration",
    )
    execution = await MetadataExecutor(
        cast(MetadataTools, metadata),
        cast(OneCTools, platform),
        cast(Workspace, workspace),
        before_load_review=gate.run_before_load,
    ).execute(
        state,
        plan,
        metadata_request(),
        attempt_id="metadata-canonical-1",
        now=NOW,
    )
    assert execution.decision is ExecutionDecision.SUCCEEDED
    assert workspace.read_bytes(SOURCE_WS) == _CANONICAL_XML
    return workspace, platform, plan, gate, execution.state


@pytest.mark.asyncio
async def test_metadata_canonical_redump_retains_review_authorization() -> None:
    workspace, platform, plan, gate, state = await _canonical_metadata_execution()

    report = await FinalReviewAcceptanceVerifier(
        AcceptanceVerifier(cast(OneCTools, platform)),
        gate,
    ).verify(state, plan, now=NOW)

    assert workspace.read_bytes(SOURCE_WS) == _CANONICAL_XML
    assert report.completed


@pytest.mark.asyncio
async def test_metadata_transition_rejects_unattested_workspace_drift() -> None:
    workspace, platform, plan, gate, state = await _canonical_metadata_execution()
    workspace.write_bytes(OTHER_WS, b"<Catalog />\n")

    report = await FinalReviewAcceptanceVerifier(
        AcceptanceVerifier(cast(OneCTools, platform)),
        gate,
    ).verify(state, plan, now=NOW)

    assert not report.completed
    assert report.results[0].outcome.value == "blocked"
    assert "exact-candidate review PASS" in report.results[0].diagnostic
