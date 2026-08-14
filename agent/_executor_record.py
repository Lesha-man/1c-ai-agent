from __future__ import annotations

import hashlib
from typing import Any, TypeVar

from tools.onec import (
    CapabilityName,
    FailureKind,
    OperationResult,
    OperationStatus,
    SourcePath,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace, WorkspaceDiff, WorkspaceError, WorkspaceSnapshot

from ._executor_types import ExecutionDecision, ExecutionResult, SourceMutation
from ._executor_workspace import diff as workspace_diff
from ._executor_workspace import rollback_attempt as workspace_rollback_attempt
from .state import (
    MAX_EVIDENCE_SUMMARY_CHARS,
    MAX_TOOL_DIAGNOSTIC_CHARS,
    AttemptStatus,
    Blocker,
    BlockerKind,
    EvidenceKind,
    EvidenceRef,
    MutationState,
    TaskState,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
)

MAX_DIFF_PATCH_CHARS = 200_000
_MAX_EVIDENCE_PATCH_EXCERPT = 1_200
_DIAGNOSTIC_CHUNK_CHARS = min(1_600, MAX_EVIDENCE_SUMMARY_CHARS - 128)
_NON_MUTATING_FAILURE_KINDS = frozenset(
    {
        FailureKind.INVALID_INPUT,
        FailureKind.CAPABILITY_UNAVAILABLE,
        FailureKind.SOURCE_VALIDATION,
        FailureKind.PLATFORM_STARTUP,
        FailureKind.TOOL_STARTUP,
    }
)
T = TypeVar("T")


def add_snapshot_evidence(
    state: TaskState,
    *,
    attempt_id: str,
    task_baseline: WorkspaceSnapshot,
    attempt_snapshot: WorkspaceSnapshot,
    now: str,
) -> TaskState:
    for label, snapshot in (("task", task_baseline), ("attempt", attempt_snapshot)):
        evidence = EvidenceRef(
            evidence_id=f"{attempt_id}:baseline:{label}",
            kind=EvidenceKind.IMPLEMENTATION,
            source="workspace.snapshot",
            recorded_at=now,
            summary=(
                f"{label} baseline snapshot sha256={snapshot.snapshot_id.value}; "
                f"files={len(snapshot.files)}"
            ),
            artifact_ref=f"workspace-snapshot:sha256:{snapshot.snapshot_id.value}",
            attempt_id=attempt_id,
            operation_id=f"workspace-baseline-{label}",
        )
        state = state.add_evidence(evidence, updated_at=now)
    return state


def record_operation(
    state: TaskState,
    *,
    attempt_id: str,
    operation_id: str,
    result: OperationResult[T],
    now: str,
) -> tuple[TaskState, tuple[str, ...]]:
    evidence_ids: list[str] = []
    for index, item in enumerate(result.evidence, start=1):
        evidence_id = f"{attempt_id}:{operation_id}:native:{index}:{item.evidence_id}"
        summary_parts = [f"{item.kind.value} evidence from {result.operation.value}"]
        if item.sha256 is not None:
            summary_parts.append(f"sha256={item.sha256}")
        evidence = EvidenceRef(
            evidence_id=evidence_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source=f"OneCTools.{result.operation.value}",
            recorded_at=now,
            summary="; ".join(summary_parts),
            artifact_ref=item.location,
            attempt_id=attempt_id,
            operation_id=operation_id,
        )
        state = state.add_evidence(evidence, updated_at=now)
        evidence_ids.append(evidence_id)

    diagnostic = _operation_diagnostic(result)
    if diagnostic is not None and len(diagnostic) > MAX_TOOL_DIAGNOSTIC_CHARS:
        chunks = tuple(
            diagnostic[index : index + _DIAGNOSTIC_CHUNK_CHARS]
            for index in range(0, len(diagnostic), _DIAGNOSTIC_CHUNK_CHARS)
        )
        digest = hashlib.sha256(diagnostic.encode("utf-8")).hexdigest()
        for index, chunk in enumerate(chunks, start=1):
            evidence_id = f"{attempt_id}:{operation_id}:diagnostic:{index}:{digest[:12]}"
            evidence = EvidenceRef(
                evidence_id=evidence_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source=f"OneCTools.{result.operation.value}.diagnostic-chunk",
                recorded_at=now,
                summary=f"diagnostic chunk {index}/{len(chunks)} sha256={digest}: {chunk}",
                attempt_id=attempt_id,
                operation_id=operation_id,
            )
            state = state.add_evidence(evidence, updated_at=now)
            evidence_ids.append(evidence_id)
    elif not result.succeeded and not evidence_ids:
        evidence = EvidenceRef(
            evidence_id=f"{attempt_id}:{operation_id}:diagnostic",
            kind=EvidenceKind.IMPLEMENTATION,
            source=f"OneCTools.{result.operation.value}",
            recorded_at=now,
            summary=(diagnostic or f"{result.operation.value} failed")[:MAX_EVIDENCE_SUMMARY_CHARS],
            attempt_id=attempt_id,
            operation_id=operation_id,
        )
        state = state.add_evidence(evidence, updated_at=now)
        evidence_ids.append(evidence.evidence_id)

    outcome = ToolOutcome.bounded(
        operation_id=operation_id,
        capability=result.operation,
        status=_tool_outcome_status(result.status),
        mutation_state=_state_mutation_state(result),
        recorded_at=now,
        evidence_ids=tuple(evidence_ids),
        failure_kind=None if result.failure is None else result.failure.kind,
        retryability=None if result.failure is None else result.failure.retryability,
        diagnostic=diagnostic,
    )
    state = state.record_attempt_progress(
        attempt_id=attempt_id,
        updated_at=now,
        tool_outcome=outcome,
    )
    return state, tuple(evidence_ids)


def record_source_mutation_evidence(
    state: TaskState,
    *,
    attempt_id: str,
    operation_id: str,
    mutation: SourceMutation,
    diff: WorkspaceDiff,
    authorized_paths: tuple[SourcePath, ...],
    now: str,
) -> TaskState:
    evidence = EvidenceRef(
        evidence_id=f"{attempt_id}:{operation_id}:source-hash",
        kind=EvidenceKind.IMPLEMENTATION,
        source="workspace.source-hash",
        recorded_at=now,
        summary=(
            f"path={mutation.path.value}; before_sha256={mutation.before_sha256}; "
            f"after_sha256={mutation.after_sha256}"
        ),
        artifact_ref=f"workspace-path:{mutation.path.value}",
        attempt_id=attempt_id,
        operation_id=operation_id,
    )
    state = state.add_evidence(evidence, updated_at=now)
    allowed = {path.value for path in authorized_paths}
    changed = tuple(item.path.value for item in diff.stats if item.path.value in allowed)
    return state.record_attempt_progress(
        attempt_id=attempt_id,
        updated_at=now,
        changed_resources=changed,
    )


def record_diff_evidence(
    state: TaskState,
    *,
    attempt_id: str,
    diff: WorkspaceDiff,
    now: str,
) -> TaskState:
    patch_digest = hashlib.sha256(diff.patch.encode("utf-8")).hexdigest()
    stat_text = (
        ", ".join(
            f"{item.path.value}:{item.kind.value}:+{item.added_lines}/-{item.removed_lines}"
            for item in diff.stats
        )
        or "no changes"
    )
    excerpt = diff.patch[:_MAX_EVIDENCE_PATCH_EXCERPT]
    summary = (
        f"base_snapshot={diff.base_snapshot.value}; patch_sha256={patch_digest}; "
        f"truncated={diff.truncated}; stats={stat_text}; patch_excerpt={excerpt!r}"
    )[:MAX_EVIDENCE_SUMMARY_CHARS]
    evidence_id = f"{attempt_id}:diff:{patch_digest}"
    if any(item.evidence_id == evidence_id for item in state.evidence):
        return state
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.IMPLEMENTATION,
        source="workspace.diff",
        recorded_at=now,
        summary=summary,
        artifact_ref=f"workspace-diff:sha256:{patch_digest}",
        attempt_id=attempt_id,
        operation_id="workspace-diff",
    )
    state = state.add_evidence(evidence, updated_at=now)
    return state.record_attempt_progress(
        attempt_id=attempt_id,
        updated_at=now,
        changed_resources=tuple(item.path.value for item in diff.stats),
        diff_evidence_ids=(evidence_id,),
    )


async def finish_tool_failure(
    workspace: Workspace,
    state: TaskState,
    *,
    attempt_id: str,
    now: str,
    result: OperationResult[Any],
    task_baseline: WorkspaceSnapshot,
    attempt_snapshot: WorkspaceSnapshot,
    mutations: tuple[SourceMutation, ...],
    rollback: bool,
    evidence_ids: tuple[str, ...],
) -> ExecutionResult:
    failure = result.failure
    reason = (
        f"{result.operation.value} returned {result.status.value}"
        if failure is None
        else f"{result.operation.value} {failure.kind.value}: {failure.message}"
    )
    unknown = result_has_unknown_mutation(result)
    cancelled = result.status is OperationStatus.CANCELLED
    unavailable = result.status is OperationStatus.UNAVAILABLE
    return await finish_failure(
        workspace,
        state,
        attempt_id=attempt_id,
        now=now,
        reason=reason,
        task_baseline=task_baseline,
        attempt_snapshot=attempt_snapshot,
        mutations=mutations,
        rollback=rollback,
        blocked=unknown or unavailable,
        cancelled=cancelled,
        unknown=unknown,
        blocker_evidence=evidence_ids,
        blocker_kind=(
            BlockerKind.UNSUPPORTED_CAPABILITY if unavailable else BlockerKind.SAFETY_BOUNDARY
        ),
    )


async def finish_failure(
    workspace: Workspace,
    state: TaskState,
    *,
    attempt_id: str,
    now: str,
    reason: str,
    task_baseline: WorkspaceSnapshot,
    attempt_snapshot: WorkspaceSnapshot,
    mutations: tuple[SourceMutation, ...],
    rollback: bool,
    blocked: bool = False,
    cancelled: bool = False,
    unknown: bool = False,
    blocker_evidence: tuple[str, ...] = (),
    blocker_kind: BlockerKind = BlockerKind.SAFETY_BOUNDARY,
) -> ExecutionResult:
    diff: WorkspaceDiff | None = None
    try:
        diff = await workspace_diff(
            workspace,
            attempt_snapshot,
            max_patch_chars=MAX_DIFF_PATCH_CHARS,
        )
        state = record_diff_evidence(state, attempt_id=attempt_id, diff=diff, now=now)
    except WorkspaceError as exc:
        reason = f"{reason}; failed-state workspace diff unavailable: {exc}"
        blocked = True
        unknown = True

    rolled_back = False
    if rollback:
        try:
            await workspace_rollback_attempt(workspace, attempt_snapshot)
            rolled_back = True
        except WorkspaceError as exc:
            reason = f"{reason}; source rollback failed: {exc}"
            blocked = True
            unknown = True

    current = state.current_attempt
    tool_outcomes = () if current is None else current.tool_outcomes
    diff_ids = () if current is None else current.diff_evidence_ids
    changed = () if diff is None else tuple(item.path.value for item in diff.stats)
    attempt_status = (
        AttemptStatus.UNKNOWN
        if unknown
        else AttemptStatus.CANCELLED
        if cancelled
        else AttemptStatus.BLOCKED
        if blocked
        else AttemptStatus.FAILED
    )
    state = state.finish_attempt(
        attempt_id=attempt_id,
        finished_at=now,
        status=attempt_status,
        changed_resources=changed,
        tool_outcomes=tool_outcomes,
        diff_evidence_ids=diff_ids,
        failure_diagnosis=reason[:4096],
    )
    if cancelled:
        state = state.transition(TaskStatus.CANCELLED, updated_at=now)
        decision = ExecutionDecision.CANCELLED
    elif blocked:
        state = state.transition(
            TaskStatus.BLOCKED,
            updated_at=now,
            blocker=Blocker(
                BlockerKind.SAFETY_BOUNDARY if unknown else blocker_kind,
                reason[:2048],
                blocker_evidence,
            ),
        )
        decision = ExecutionDecision.UNKNOWN if unknown else ExecutionDecision.BLOCKED
    else:
        state = state.transition(TaskStatus.VERIFYING, updated_at=now)
        decision = ExecutionDecision.FAILED
    return ExecutionResult(
        decision,
        state,
        attempt_id,
        reason,
        task_baseline,
        attempt_snapshot,
        diff,
        mutations,
        rolled_back,
    )


def load_failure_can_restore_source(result: OperationResult[Any]) -> bool:
    return (
        result.failure is not None
        and result.failure.mutation_state is ToolMutationState.NOT_MUTATED
    )


def result_has_unknown_mutation(result: OperationResult[Any]) -> bool:
    return result.failure is not None and result.failure.mutation_state is ToolMutationState.UNKNOWN


def _operation_diagnostic(result: OperationResult[Any]) -> str | None:
    parts: list[str] = []
    if result.failure is not None:
        parts.append(result.failure.message)
    for item in result.diagnostics:
        detail = f"{item.code}: {item.message}"
        if item.raw_excerpt:
            detail += f" | raw: {item.raw_excerpt}"
        parts.append(detail)
    return None if not parts else " | ".join(parts)


def _tool_outcome_status(status: OperationStatus) -> ToolOutcomeStatus:
    return {
        OperationStatus.SUCCEEDED: ToolOutcomeStatus.SUCCEEDED,
        OperationStatus.FAILED: ToolOutcomeStatus.FAILED,
        OperationStatus.UNAVAILABLE: ToolOutcomeStatus.UNAVAILABLE,
        OperationStatus.CANCELLED: ToolOutcomeStatus.CANCELLED,
        OperationStatus.UNKNOWN: ToolOutcomeStatus.UNKNOWN,
    }[status]


def _state_mutation_state(result: OperationResult[Any]) -> MutationState:
    if result.operation in {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.CHECK_CONFIGURATION,
    }:
        return MutationState.NOT_APPLICABLE
    if result.succeeded:
        return MutationState.KNOWN_SUCCEEDED
    if result.failure is None:
        return MutationState.UNKNOWN
    if result.failure.kind in _NON_MUTATING_FAILURE_KINDS:
        return MutationState.NOT_RUN
    if result.failure.mutation_state is ToolMutationState.UNKNOWN:
        return MutationState.UNKNOWN
    if result.failure.mutation_state is ToolMutationState.MUTATED:
        return MutationState.KNOWN_SUCCEEDED
    return MutationState.KNOWN_FAILED
