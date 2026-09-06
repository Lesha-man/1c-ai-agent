from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol, runtime_checkable

from tools.model import ModelControls, ModelGateway
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.workspace import (
    Workspace,
    WorkspaceDiff,
    WorkspaceError,
    WorkspacePath,
    WorkspaceSnapshot,
)

from ._planner_types import Plan
from .final_review import (
    MAX_FINAL_REVIEW_CONTEXT_CHARS,
    MAX_FINAL_REVIEW_EVIDENCE,
    MAX_FINAL_REVIEW_EVIDENCE_CHARS,
    MAX_FINAL_REVIEW_RESOURCES,
    FinalReviewCandidate,
    FinalReviewDecision,
    FinalReviewError,
    FinalReviewEvidence,
    FinalReviewEvidenceKind,
    FinalReviewResult,
    build_final_review_request,
    parse_final_review_output,
)
from .state import (
    MAX_EVIDENCE_SUMMARY_CHARS,
    AttemptStatus,
    CriterionResult,
    EvidenceKind,
    EvidenceRef,
    MutationState,
    TaskState,
    TaskStatus,
)
from .verifier import (
    AcceptanceVerifier,
    CriterionVerificationResult,
    VerificationAssertion,
    VerificationOutcome,
    VerificationReport,
)

_MAX_REVIEW_ATTEMPTS_CONTEXT = 6
_MAX_REVIEW_RELEVANT_EVIDENCE = 8
_MAX_WORKSPACE_PATCH_CHARS = 200_000
_MAX_RESOURCE_EXCERPT_CHARS = 1_200
_REVIEW_DECISION_SOURCE = "agent.final-review.decision"
_REVIEW_FINDING_SOURCE = "agent.final-review.finding"
_REVIEW_CONTEXT_SOURCE = "agent.final-review.context"
_RELEVANT_EVIDENCE_MARKERS = ("discovery", "documentation", "metadata", "skill")


@runtime_checkable
class _ObservedReviewWorkspace(Protocol):
    def diff_with_current_snapshot(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> tuple[WorkspaceDiff, WorkspaceSnapshot]: ...

    def quick_snapshot_matches(self, snapshot: WorkspaceSnapshot) -> bool | None: ...


@dataclass(frozen=True, slots=True)
class FinalReviewInvocation:
    result: FinalReviewResult
    model_turn_consumed: bool


@dataclass(frozen=True, slots=True)
class RecordedFinalReview:
    state: TaskState
    decision_evidence_id: str
    finding_evidence_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FinalReviewGateResult:
    report: VerificationReport
    review: FinalReviewResult
    model_turn_consumed: bool


class FinalReviewer:
    """One bounded provider-neutral final-review model invocation."""

    def __init__(self, model: ModelGateway) -> None:
        self._model = model

    async def review(
        self,
        candidate: FinalReviewCandidate,
        *,
        round_number: int,
        controls: ModelControls,
    ) -> FinalReviewInvocation:
        try:
            request = build_final_review_request(candidate, round_number=round_number)
        except (TypeError, ValueError) as exc:
            return FinalReviewInvocation(
                _blocked_result(
                    candidate,
                    f"final review request construction failed: {str(exc)[:800]}",
                ),
                False,
            )
        try:
            turn = await self._model.invoke(request, controls)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return FinalReviewInvocation(
                _blocked_result(
                    candidate,
                    f"final review model invocation failed: {type(exc).__name__}",
                ),
                True,
            )
        if not turn.succeeded or turn.structured_output_json is None:
            detail = "final review model did not return usable structured output"
            if turn.failure is not None:
                detail += f": {turn.failure.kind.value}: {turn.failure.message}"
            return FinalReviewInvocation(_blocked_result(candidate, detail), True)
        try:
            parsed = parse_final_review_output(turn.structured_output_json, candidate)
        except (TypeError, ValueError, KeyError) as exc:
            return FinalReviewInvocation(
                _blocked_result(candidate, f"invalid final review output: {str(exc)[:800]}"),
                True,
            )
        return FinalReviewInvocation(parsed, True)


class FinalReviewAcceptanceVerifier:
    """Canonical acceptance verifier followed by one adversarial final-review gate."""

    def __init__(self, inner: AcceptanceVerifier, gate: FinalReviewGate) -> None:
        self._inner = inner
        self._gate = gate

    async def verify(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        assertions: Mapping[str, VerificationAssertion] | None = None,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> VerificationReport:
        authoritative = await self._inner.verify(
            state,
            plan,
            now=now,
            assertions=assertions,
            controls=controls,
        )
        if not authoritative.completed:
            return authoritative

        # AcceptanceVerifier intentionally owns the canonical completion invariant.
        # Its terminal object is kept in-memory only; expose the same verified state
        # as VERIFYING until the review of this exact candidate passes.
        review_state = replace(
            authoritative.state,
            status=TaskStatus.VERIFYING,
            updated_at=now,
        )
        review_report = VerificationReport(
            review_state,
            authoritative.results,
            False,
            authoritative.failure_signature,
        )
        reviewed = await self._gate.run(
            review_state,
            plan,
            review_report,
            now=now,
            controls=controls,
        )
        return reviewed.report


class FinalReviewGate:
    """Adversarial gate over one already-authoritatively-verified candidate."""

    def __init__(
        self,
        workspace: Workspace,
        reviewer: FinalReviewer,
        *,
        mutation_target: str,
        max_review_rounds: int = 3,
    ) -> None:
        if not isinstance(mutation_target, str) or not mutation_target.strip():
            raise ValueError("final-review mutation target must not be empty")
        if isinstance(max_review_rounds, bool) or not isinstance(max_review_rounds, int):
            raise TypeError("max_review_rounds must be an integer")
        if max_review_rounds < 1:
            raise ValueError("max_review_rounds must be positive")
        self._workspace = workspace
        self._reviewer = reviewer
        self._mutation_target = mutation_target.strip()
        self._max_review_rounds = max_review_rounds

    async def run(
        self,
        state: TaskState,
        plan: Plan,
        report: VerificationReport,
        *,
        now: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FinalReviewGateResult:
        precondition = _review_precondition_failure(state, report)
        if precondition is not None:
            blocked = _context_blocked_report(state, precondition, now=now)
            return FinalReviewGateResult(
                blocked,
                _blocked_result_for_state(state, precondition),
                False,
            )

        round_number = 1 + sum(item.source == _REVIEW_DECISION_SOURCE for item in state.evidence)
        if round_number > self._max_review_rounds:
            reason = "final review round budget exhausted before completion"
            blocked = _context_blocked_report(state, reason, now=now)
            return FinalReviewGateResult(
                blocked,
                _blocked_result_for_state(state, reason),
                False,
            )

        try:
            candidate, observed_snapshot = _prepare_final_review_candidate(
                state,
                plan,
                report,
                self._workspace,
                mutation_target=self._mutation_target,
            )
        except (FinalReviewError, WorkspaceError, ValueError) as exc:
            reason = f"final review context unavailable: {str(exc)[:1200]}"
            blocked = _context_blocked_report(state, reason, now=now)
            return FinalReviewGateResult(
                blocked,
                _blocked_result_for_state(state, reason),
                False,
            )

        invocation = await self._reviewer.review(
            candidate,
            round_number=round_number,
            controls=_model_controls(controls),
        )

        refreshed: FinalReviewCandidate | None = None
        if observed_snapshot is not None and isinstance(self._workspace, _ObservedReviewWorkspace):
            try:
                still_current = self._workspace.quick_snapshot_matches(observed_snapshot)
            except (WorkspaceError, ValueError) as exc:
                reason = (
                    f"final review candidate changed while review was running: {str(exc)[:1000]}"
                )
                return _stale_review_gate_result(
                    state,
                    candidate,
                    reason,
                    round_number=round_number,
                    now=now,
                    model_turn_consumed=invocation.model_turn_consumed,
                )
            if still_current is False:
                reason = (
                    "final review candidate changed while review was running; "
                    "the stale review decision cannot authorize completion or repair"
                )
                return _stale_review_gate_result(
                    state,
                    candidate,
                    reason,
                    round_number=round_number,
                    now=now,
                    model_turn_consumed=invocation.model_turn_consumed,
                )
            if still_current is None:
                try:
                    refreshed = build_final_review_candidate(
                        state,
                        plan,
                        report,
                        self._workspace,
                        mutation_target=self._mutation_target,
                    )
                except (FinalReviewError, WorkspaceError, ValueError) as exc:
                    reason = (
                        "final review candidate changed while review was running: "
                        f"{str(exc)[:1000]}"
                    )
                    return _stale_review_gate_result(
                        state,
                        candidate,
                        reason,
                        round_number=round_number,
                        now=now,
                        model_turn_consumed=invocation.model_turn_consumed,
                    )
        else:
            try:
                refreshed = build_final_review_candidate(
                    state,
                    plan,
                    report,
                    self._workspace,
                    mutation_target=self._mutation_target,
                )
            except (FinalReviewError, WorkspaceError, ValueError) as exc:
                reason = (
                    f"final review candidate changed while review was running: {str(exc)[:1000]}"
                )
                return _stale_review_gate_result(
                    state,
                    candidate,
                    reason,
                    round_number=round_number,
                    now=now,
                    model_turn_consumed=invocation.model_turn_consumed,
                )

        if refreshed is not None and refreshed.fingerprint != candidate.fingerprint:
            reason = (
                "final review candidate changed while review was running; "
                "the stale review decision cannot authorize completion or repair"
            )
            return _stale_review_gate_result(
                state,
                candidate,
                reason,
                round_number=round_number,
                now=now,
                model_turn_consumed=invocation.model_turn_consumed,
            )

        recorded = record_final_review(
            state,
            invocation.result,
            round_number=round_number,
            now=now,
        )
        if invocation.result.decision is FinalReviewDecision.PASS:
            completed = recorded.state.transition(TaskStatus.COMPLETED, updated_at=now)
            return FinalReviewGateResult(
                VerificationReport(
                    completed,
                    report.results,
                    True,
                    report.failure_signature,
                ),
                invocation.result,
                invocation.model_turn_consumed,
            )
        if invocation.result.decision is FinalReviewDecision.BLOCKED:
            blocked = _review_blocked_report(
                recorded.state,
                invocation.result,
                recorded.decision_evidence_id,
                now=now,
            )
            return FinalReviewGateResult(
                blocked,
                invocation.result,
                invocation.model_turn_consumed,
            )
        findings = _review_findings_report(
            recorded.state,
            invocation.result,
            recorded.finding_evidence_ids,
            now=now,
        )
        return FinalReviewGateResult(
            findings,
            invocation.result,
            invocation.model_turn_consumed,
        )


def _prepare_final_review_candidate(
    state: TaskState,
    plan: Plan,
    report: VerificationReport,
    workspace: Workspace,
    *,
    mutation_target: str,
) -> tuple[FinalReviewCandidate, WorkspaceSnapshot | None]:
    if not isinstance(workspace, _ObservedReviewWorkspace):
        return (
            build_final_review_candidate(
                state,
                plan,
                report,
                workspace,
                mutation_target=mutation_target,
            ),
            None,
        )

    baseline = workspace.create_task_baseline()
    task_diff, current_snapshot = workspace.diff_with_current_snapshot(
        baseline,
        max_patch_chars=_MAX_WORKSPACE_PATCH_CHARS,
    )
    candidate = build_final_review_candidate(
        state,
        plan,
        report,
        workspace,
        mutation_target=mutation_target,
        task_diff=task_diff,
    )
    if workspace.quick_snapshot_matches(current_snapshot) is True:
        return candidate, current_snapshot

    # Observation was unavailable or the source moved while candidate context was built.
    # Re-enter the legacy exact path rather than authorizing a metadata-only shortcut.
    return (
        build_final_review_candidate(
            state,
            plan,
            report,
            workspace,
            mutation_target=mutation_target,
        ),
        None,
    )


def _select_review_supporting_evidence(
    state: TaskState,
    plan: Plan,
) -> tuple[tuple[EvidenceRef, ...], bool]:
    relevant = tuple(
        item
        for item in state.evidence
        if any(marker in item.source.casefold() for marker in _RELEVANT_EVIDENCE_MARKERS)
    )
    cited_ids = set(plan.provenance_ids)
    for resource in plan.resources:
        cited_ids.update(resource.evidence_ids)
    if state.plan_revisions:
        revision = state.plan_revisions[-1]
        if revision.plan_id == plan.plan_id and revision.revision == plan.revision:
            cited_ids.update(revision.evidence_ids)

    cited = tuple(item for item in relevant if item.evidence_id in cited_ids)
    if len(cited) > _MAX_REVIEW_RELEVANT_EVIDENCE:
        return cited[-_MAX_REVIEW_RELEVANT_EVIDENCE:], True

    cited_evidence_ids = {item.evidence_id for item in cited}
    supplemental = tuple(
        item for item in relevant if item.evidence_id not in cited_evidence_ids
    )
    remaining = _MAX_REVIEW_RELEVANT_EVIDENCE - len(cited)
    if remaining <= 0:
        return cited, False
    return (*cited, *supplemental[-remaining:]), False


def build_final_review_candidate(
    state: TaskState,
    plan: Plan,
    report: VerificationReport,
    workspace: Workspace,
    *,
    mutation_target: str,
    task_diff: WorkspaceDiff | None = None,
) -> FinalReviewCandidate:
    baseline = workspace.create_task_baseline()
    if task_diff is None:
        task_diff = workspace.diff(baseline, max_patch_chars=_MAX_WORKSPACE_PATCH_CHARS)
    elif task_diff.base_snapshot != baseline.snapshot_id:
        raise FinalReviewError("final-review diff does not belong to the current task baseline")
    changed_all = tuple(item.path.value for item in task_diff.stats)
    if not changed_all:
        raise FinalReviewError("verified candidate has no cumulative task diff")

    truncation: list[str] = []
    changed = changed_all[:MAX_FINAL_REVIEW_RESOURCES]
    if len(changed) < len(changed_all):
        truncation.append("changed-resource-bound")
    if task_diff.truncated:
        truncation.append("workspace-diff-hard-bound")

    evidence = [
        _evidence(
            "final-review-plan",
            FinalReviewEvidenceKind.PLAN,
            {
                "plan_id": plan.plan_id,
                "revision": plan.revision,
                "change_class": plan.change_class.value,
                "expected_mutation": plan.expected_mutation.value,
                "rationale": plan.rationale,
                "resources": [
                    {
                        "resource_id": item.resource_id,
                        "kind": item.kind.value,
                        "reference": item.reference,
                        "mutating": item.mutating,
                        "evidence_ids": item.evidence_ids,
                    }
                    for item in plan.resources
                ],
                "acceptance_criteria": [
                    {
                        "criterion_id": item.criterion_id,
                        "revision": item.revision,
                        "requirement": item.requirement,
                        "verification_kind": item.verification_kind.value,
                    }
                    for item in state.acceptance_criteria
                    if item.required
                ],
            },
            f"Plan:{plan.plan_id}@{plan.revision}",
            6_000,
            truncation,
            "plan-context-bound",
        )
    ]

    snapshots: list[dict[str, object]] = []
    for resource in changed:
        snapshot: dict[str, object] = {"path": resource}
        try:
            raw = workspace.read_bytes(WorkspacePath(resource))
        except (ValueError, WorkspaceError):
            snapshot["current_state"] = "deleted-or-unreadable"
        else:
            snapshot.update(
                {
                    "current_sha256": hashlib.sha256(raw).hexdigest(),
                    "current_size": len(raw),
                    "current_excerpt": _text_excerpt(raw),
                }
            )
        snapshots.append(snapshot)

    durable_diffs = [item for item in state.evidence if item.source == "workspace.diff"]
    diff_items = durable_diffs[-6:]
    if len(diff_items) < len(durable_diffs):
        truncation.append("diff-history-bound")
    evidence.append(
        _evidence(
            "final-review-diff",
            FinalReviewEvidenceKind.DIFF,
            {
                "base_snapshot": task_diff.base_snapshot.value,
                "patch_sha256": hashlib.sha256(task_diff.patch.encode()).hexdigest(),
                "patch": task_diff.patch,
                "workspace_diff_truncated": task_diff.truncated,
                "stats": [
                    {
                        "path": item.path.value,
                        "kind": item.kind.value,
                        "added_lines": item.added_lines,
                        "removed_lines": item.removed_lines,
                        "before_size": item.before_size,
                        "after_size": item.after_size,
                    }
                    for item in task_diff.stats
                ],
                "current_resources": snapshots,
                "durable_diff_evidence": [
                    {
                        "evidence_id": item.evidence_id,
                        "summary": item.summary,
                        "artifact_ref": item.artifact_ref,
                    }
                    for item in diff_items
                ],
            },
            f"workspace.diff(task-baseline={task_diff.base_snapshot.value})",
            MAX_FINAL_REVIEW_EVIDENCE_CHARS,
            truncation,
            "diff-context-bound",
        )
    )
    evidence.append(
        _evidence(
            "final-review-verification",
            FinalReviewEvidenceKind.VERIFICATION,
            {
                "results": [
                    {
                        "criterion_id": item.criterion_id,
                        "criterion_revision": item.criterion_revision,
                        "outcome": item.outcome.value,
                        "evidence_ids": item.evidence_ids,
                        "diagnostic": item.diagnostic,
                    }
                    for item in report.results
                ],
                "acceptance_state": [
                    {
                        "criterion_id": item.criterion_id,
                        "revision": item.revision,
                        "result": item.result.value,
                        "evidence_ids": item.evidence_ids,
                    }
                    for item in state.acceptance_criteria
                    if item.required
                ],
            },
            "current authoritative VerificationReport + TaskState criteria",
            6_000,
            truncation,
            "verification-context-bound",
        )
    )

    attempts = state.attempts[-_MAX_REVIEW_ATTEMPTS_CONTEXT:]
    if len(attempts) < len(state.attempts):
        truncation.append("attempt-history-bound")
    evidence.append(
        _evidence(
            "final-review-attempts",
            FinalReviewEvidenceKind.ATTEMPT,
            {
                "attempts": [
                    {
                        "attempt_number": item.attempt_number,
                        "attempt_id": item.attempt_id,
                        "status": item.status.value,
                        "changed_resources": item.changed_resources,
                        "diff_evidence_ids": item.diff_evidence_ids,
                        "failure_diagnosis": item.failure_diagnosis,
                        "tool_outcomes": [
                            {
                                "operation_id": outcome.operation_id,
                                "capability": outcome.capability.value,
                                "status": outcome.status.value,
                                "mutation_state": outcome.mutation_state.value,
                                "failure_kind": (
                                    None
                                    if outcome.failure_kind is None
                                    else outcome.failure_kind.value
                                ),
                                "retryability": (
                                    None
                                    if outcome.retryability is None
                                    else outcome.retryability.value
                                ),
                                "evidence_ids": outcome.evidence_ids,
                                "diagnostic": outcome.diagnostic,
                            }
                            for outcome in item.tool_outcomes
                        ],
                    }
                    for item in attempts
                ]
            },
            "bounded durable TaskState attempt + mutation/retry classification",
            8_000,
            truncation,
            "attempt-context-bound",
        )
    )

    relevant, cited_support_truncated = _select_review_supporting_evidence(state, plan)
    if cited_support_truncated:
        truncation.append("cited-supporting-evidence-bound")
    for index, item in enumerate(relevant, start=1):
        if len(evidence) >= MAX_FINAL_REVIEW_EVIDENCE:
            truncation.append("evidence-count-bound")
            break
        digest = hashlib.sha256(item.evidence_id.encode()).hexdigest()[:12]
        evidence.append(
            FinalReviewEvidence(
                f"supporting-{index}-{digest}",
                _supporting_kind(item.source),
                (f"durable_evidence_id={item.evidence_id}; summary={item.summary}")[:1_500],
                f"{item.source}:{item.artifact_ref or 'durable-state'}",
            )
        )

    reasons = tuple(dict.fromkeys(truncation))
    candidate = FinalReviewCandidate(
        task_id=state.task_id,
        goal=state.goal,
        changed_resources=changed,
        mutation_target=mutation_target,
        evidence=tuple(evidence),
        truncated=bool(reasons),
        truncation_reasons=reasons,
    )
    context_chars = sum(len(item.content) + len(item.provenance) for item in candidate.evidence)
    if context_chars > MAX_FINAL_REVIEW_CONTEXT_CHARS:
        raise FinalReviewError("final-review candidate exceeds the total context bound")
    return candidate


def _stale_review_gate_result(
    state: TaskState,
    candidate: FinalReviewCandidate,
    reason: str,
    *,
    round_number: int,
    now: str,
    model_turn_consumed: bool,
) -> FinalReviewGateResult:
    stale = _blocked_result(candidate, reason)
    recorded = record_final_review(
        state,
        stale,
        round_number=round_number,
        now=now,
    )
    blocked = _context_blocked_report(recorded.state, reason, now=now)
    return FinalReviewGateResult(blocked, stale, model_turn_consumed)


def record_final_review(
    state: TaskState,
    result: FinalReviewResult,
    *,
    round_number: int,
    now: str,
) -> RecordedFinalReview:
    decision_id = (
        f"final-review:{result.candidate_fingerprint[:16]}:round-{round_number}:"
        f"{result.decision.value}"
    )
    working = _add_review_evidence(
        state,
        EvidenceRef(
            evidence_id=decision_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source=_REVIEW_DECISION_SOURCE,
            recorded_at=now,
            summary=(
                f"decision={result.decision.value}; candidate={result.candidate_fingerprint}; "
                f"reason={result.reason}"
            )[:MAX_EVIDENCE_SUMMARY_CHARS],
            artifact_ref=(
                f"final-review:sha256:{result.candidate_fingerprint}:round:{round_number}"
            ),
        ),
        now=now,
    )
    finding_ids: list[str] = []
    for finding in result.findings:
        evidence_id = f"{decision_id}:finding:{finding.finding_id}"
        working = _add_review_evidence(
            working,
            EvidenceRef(
                evidence_id=evidence_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source=_REVIEW_FINDING_SOURCE,
                recorded_at=now,
                summary=(
                    f"severity={finding.severity.value}; signature={finding.signature}; "
                    f"resources={','.join(finding.resources)}; invariant={finding.invariant}; "
                    f"failure_scenario={finding.failure_scenario}; "
                    f"suggested_verification={finding.suggested_verification}; "
                    f"input_evidence={','.join(finding.evidence_ids)}"
                )[:MAX_EVIDENCE_SUMMARY_CHARS],
                artifact_ref=f"final-review-finding:sha256:{finding.signature}",
            ),
            now=now,
        )
        finding_ids.append(evidence_id)
    return RecordedFinalReview(working, decision_id, tuple(finding_ids))


def final_review_report_payload(
    state: TaskState,
    *,
    stage_usage: Mapping[str, object] | None = None,
) -> dict[str, object]:
    decisions = [item for item in state.evidence if item.source == _REVIEW_DECISION_SOURCE]
    findings = [item for item in state.evidence if item.source == _REVIEW_FINDING_SOURCE]
    context_blocks = [item for item in state.evidence if item.source == _REVIEW_CONTEXT_SOURCE]
    verdict = "not_run"
    if decisions:
        verdict = decisions[-1].evidence_id.rsplit(":", 1)[-1]
    elif context_blocks:
        verdict = "blocked"
    payload: dict[str, object] = {
        "schema_version": 1,
        "exercised": bool(decisions or context_blocks),
        "model_exercised": bool(decisions),
        "verdict": verdict,
        "rounds": len(decisions),
        "re_review_count": max(0, len(decisions) - 1),
        "decision_evidence_ids": [item.evidence_id for item in decisions[-4:]],
        "context_block_count": len(context_blocks),
        "final_decision_summary": (
            decisions[-1].summary
            if decisions
            else context_blocks[-1].summary
            if context_blocks
            else None
        ),
        "finding_count": len(findings),
        "finding_summaries_truncated": len(findings) > 16,
        "omitted_finding_summaries": max(0, len(findings) - 16),
        "findings": [
            {
                "evidence_id": item.evidence_id,
                "summary": item.summary,
                "artifact_ref": item.artifact_ref,
            }
            for item in findings[-16:]
        ],
    }
    if stage_usage is not None:
        payload["model_turns"] = stage_usage.get("turns")
        payload["latency_seconds"] = stage_usage.get("latency_seconds")
        payload["input_tokens"] = stage_usage.get("input_tokens")
        payload["output_tokens"] = stage_usage.get("output_tokens")
        payload["total_tokens"] = stage_usage.get("total_tokens")
        payload["cost_usd"] = stage_usage.get("cost_usd")
    return payload


def _review_findings_report(
    state: TaskState,
    result: FinalReviewResult,
    finding_evidence_ids: tuple[str, ...],
    *,
    now: str,
) -> VerificationReport:
    if result.decision is not FinalReviewDecision.FINDINGS:
        raise FinalReviewError("review findings report requires findings decision")
    if len(result.findings) != len(finding_evidence_ids):
        raise FinalReviewError("review finding evidence count does not match findings")
    results = tuple(
        CriterionVerificationResult(
            f"final-review-{finding.finding_id}",
            1,
            VerificationOutcome.FAILED,
            (evidence_id,),
            (
                f"{finding.severity.value}: {finding.invariant}; "
                f"resources={','.join(finding.resources)}; "
                f"failure scenario: {finding.failure_scenario}; "
                f"suggested verification: {finding.suggested_verification}"
            )[:1800],
        )
        for finding, evidence_id in zip(
            result.findings,
            finding_evidence_ids,
            strict=True,
        )
    )
    signature = hashlib.sha256(
        "|".join(sorted(item.signature for item in result.findings)).encode()
    ).hexdigest()
    updated = _mark_attempt_review_failure(
        state,
        status=AttemptStatus.FAILED,
        signature=signature,
        diagnostic="final adversarial review found blocking correctness defects",
        now=now,
    )
    return VerificationReport(updated, results, False, signature)


def _review_blocked_report(
    state: TaskState,
    result: FinalReviewResult,
    evidence_id: str,
    *,
    now: str,
) -> VerificationReport:
    signature = hashlib.sha256(
        ("final-review-blocked:" + result.reason.casefold()).encode()
    ).hexdigest()
    updated = _mark_attempt_review_failure(
        state,
        status=AttemptStatus.BLOCKED,
        signature=signature,
        diagnostic=result.reason,
        now=now,
    )
    return VerificationReport(
        updated,
        (
            CriterionVerificationResult(
                "final-review-blocked",
                1,
                VerificationOutcome.BLOCKED,
                (evidence_id,),
                result.reason[:1800],
            ),
        ),
        False,
        signature,
    )


def _context_blocked_report(
    state: TaskState,
    reason: str,
    *,
    now: str,
) -> VerificationReport:
    digest = hashlib.sha256(reason.casefold().encode()).hexdigest()
    evidence_id = f"final-review-context:{digest[:24]}"
    working = _add_review_evidence(
        state,
        EvidenceRef(
            evidence_id=evidence_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source=_REVIEW_CONTEXT_SOURCE,
            recorded_at=now,
            summary=reason[:MAX_EVIDENCE_SUMMARY_CHARS],
            artifact_ref=f"final-review-context:sha256:{digest}",
        ),
        now=now,
    )
    updated = _mark_attempt_review_failure(
        working,
        status=AttemptStatus.BLOCKED,
        signature=digest,
        diagnostic=reason,
        now=now,
    )
    return VerificationReport(
        updated,
        (
            CriterionVerificationResult(
                "final-review-context",
                1,
                VerificationOutcome.BLOCKED,
                (evidence_id,),
                reason[:1800],
            ),
        ),
        False,
        digest,
    )


def _review_precondition_failure(
    state: TaskState,
    report: VerificationReport,
) -> str | None:
    if state.status is not TaskStatus.VERIFYING:
        return "final review requires a non-terminal verifying TaskState"
    if report.state != state:
        return "final review report/state identity is stale"
    if report.completed:
        return "final review cannot run after task completion"
    required = {
        (item.criterion_id, item.revision) for item in state.acceptance_criteria if item.required
    }
    if not required or any(
        item.result is not CriterionResult.PASSED
        for item in state.acceptance_criteria
        if item.required
    ):
        return "final review requires current authoritative acceptance PASS evidence"
    reported = {
        (item.criterion_id, item.criterion_revision)
        for item in report.results
        if item.outcome is VerificationOutcome.PASSED
    }
    if reported != required or len(report.results) != len(required):
        return "final review requires the complete current required-criterion PASS report"
    if not state.attempts or state.attempts[-1].status is not AttemptStatus.SUCCEEDED:
        return "final review requires a successfully verified current attempt"
    if _has_unresolved_unknown_mutation(state):
        return "final review cannot run with unresolved unknown mutation state"
    return None


def _has_unresolved_unknown_mutation(state: TaskState) -> bool:
    resolved = {(item.attempt_id, item.operation_id) for item in state.mutation_resolutions}
    return any(
        outcome.mutation_state is MutationState.UNKNOWN
        and (attempt.attempt_id, outcome.operation_id) not in resolved
        for attempt in state.attempts
        for outcome in attempt.tool_outcomes
    )


def _mark_attempt_review_failure(
    state: TaskState,
    *,
    status: AttemptStatus,
    signature: str,
    diagnostic: str,
    now: str,
) -> TaskState:
    latest = state.attempts[-1]
    marker = f"failure_signature={signature}; final_review={diagnostic[:1200]}"
    diagnosis = latest.failure_diagnosis
    if diagnosis and marker not in diagnosis:
        diagnosis = f"{diagnosis} | {marker}"[:4096]
    elif not diagnosis:
        diagnosis = marker[:4096]
    updated_attempt = replace(
        latest,
        status=status,
        finished_at=now,
        failure_diagnosis=diagnosis,
    )
    return replace(
        state,
        attempts=(*state.attempts[:-1], updated_attempt),
        updated_at=now,
    )


def _add_review_evidence(
    state: TaskState,
    evidence: EvidenceRef,
    *,
    now: str,
) -> TaskState:
    if any(item.evidence_id == evidence.evidence_id for item in state.evidence):
        return state
    return state.add_evidence(evidence, updated_at=now)


def _evidence(
    evidence_id: str,
    kind: FinalReviewEvidenceKind,
    payload: object,
    provenance: str,
    max_chars: int,
    truncation: list[str],
    truncation_reason: str,
) -> FinalReviewEvidence:
    content, clipped = _bounded_json(payload, max_chars=max_chars)
    if clipped:
        truncation.append(truncation_reason)
    return FinalReviewEvidence(evidence_id, kind, content, provenance)


def _bounded_json(payload: object, *, max_chars: int) -> tuple[str, bool]:
    if max_chars < 1 or max_chars > MAX_FINAL_REVIEW_EVIDENCE_CHARS:
        raise ValueError("final-review JSON bound is invalid")
    content = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(content) <= max_chars:
        return content, False
    digest = hashlib.sha256(content.encode()).hexdigest()
    prefix_budget = max_chars
    while prefix_budget >= 0:
        bounded = json.dumps(
            {
                "truncated": True,
                "sha256": digest,
                "prefix": content[:prefix_budget],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(bounded) <= max_chars:
            return bounded, True
        prefix_budget -= max(1, len(bounded) - max_chars)
    raise FinalReviewError("final-review JSON bound cannot encode truncation metadata")


def _text_excerpt(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    if len(text) <= _MAX_RESOURCE_EXCERPT_CHARS:
        return text
    head = _MAX_RESOURCE_EXCERPT_CHARS // 2
    tail = _MAX_RESOURCE_EXCERPT_CHARS - head
    return text[:head] + "\n... [resource excerpt truncated] ...\n" + text[-tail:]


def _supporting_kind(source: str) -> FinalReviewEvidenceKind:
    lowered = source.casefold()
    if "documentation" in lowered:
        return FinalReviewEvidenceKind.DOCUMENTATION
    if "metadata" in lowered:
        return FinalReviewEvidenceKind.METADATA
    return FinalReviewEvidenceKind.DISCOVERY


def _blocked_result(
    candidate: FinalReviewCandidate,
    reason: str,
) -> FinalReviewResult:
    return FinalReviewResult(
        FinalReviewDecision.BLOCKED,
        candidate.fingerprint,
        reason[:2048],
    )


def _blocked_result_for_state(
    state: TaskState,
    reason: str,
) -> FinalReviewResult:
    fingerprint = hashlib.sha256(
        f"blocked:{state.task_id}:{state.updated_at}:{reason}".encode()
    ).hexdigest()
    return FinalReviewResult(
        FinalReviewDecision.BLOCKED,
        fingerprint,
        reason[:2048],
    )


def _model_controls(controls: OperationControls) -> ModelControls:
    timeout = controls.timeout_seconds
    deadline = controls.deadline
    if timeout is None and deadline is None:
        timeout = 120.0
    return ModelControls(timeout_seconds=timeout, deadline=deadline)


__all__ = [
    "FinalReviewAcceptanceVerifier",
    "FinalReviewGate",
    "FinalReviewGateResult",
    "FinalReviewInvocation",
    "FinalReviewer",
    "RecordedFinalReview",
    "build_final_review_candidate",
    "final_review_report_payload",
    "record_final_review",
]
