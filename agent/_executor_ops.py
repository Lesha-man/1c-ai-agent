from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Protocol

from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationScope,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace, WorkspaceError, WorkspacePath, WorkspaceSnapshot

from ._executor_record import (
    MAX_DIFF_PATCH_CHARS,
    finish_failure,
    finish_tool_failure,
    load_failure_can_restore_source,
    record_diff_evidence,
    record_operation,
    record_source_mutation_evidence,
)
from ._executor_types import ExecutionResult, SourceEdit, SourceMutation
from ._executor_validate import result_scope_safety, unexpected_diff_paths
from ._executor_workspace import diff as workspace_diff
from ._executor_workspace import read_bytes as workspace_read_bytes
from ._planner_types import Plan
from .mutation import (
    DatabaseUpdateRequirement,
    MutationClass,
    classify_mutation,
    record_mutation_classification,
)
from .state import BlockerKind, TaskState


@dataclass(frozen=True, slots=True)
class WriteSuccess:
    state: TaskState
    mutation: SourceMutation


@dataclass(frozen=True, slots=True)
class BeforeLoadReviewResult:
    """Result of the exact-candidate review that must precede expensive 1C work."""

    state: TaskState
    passed: bool
    blocked: bool
    reason: str
    failure_signature: str


class BeforeLoadReview(Protocol):
    async def __call__(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        controls: OperationControls,
    ) -> BeforeLoadReviewResult: ...


async def execute_write(
    tools: OneCTools,
    workspace: Workspace,
    state: TaskState,
    *,
    path: SourcePath,
    edit: SourceEdit,
    authorized_paths: tuple[SourcePath, ...],
    attempt_id: str,
    operation_id: str,
    now: str,
    controls: OperationControls,
    task_baseline: WorkspaceSnapshot,
    attempt_snapshot: WorkspaceSnapshot,
    previous_mutations: tuple[SourceMutation, ...],
) -> WriteSuccess | ExecutionResult:
    try:
        before = await workspace_read_bytes(workspace, WorkspacePath(path.value))
    except WorkspaceError as exc:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=f"source pre-read failed for {path.value}: {exc}",
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
        )
    before_sha = hashlib.sha256(before).hexdigest()
    if before_sha != edit.expected_sha256:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=(
                f"source {path.value} changed after planning: expected "
                f"{edit.expected_sha256}, found {before_sha}"
            ),
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
        )
    requested = edit.content.encode("utf-8")
    requested_sha = hashlib.sha256(requested).hexdigest()
    if requested_sha == before_sha:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=f"planned source edit for {path.value} is a byte no-op",
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
        )

    result = await tools.write_text(path, edit.content, controls)
    state, evidence_ids = record_operation(
        state,
        attempt_id=attempt_id,
        operation_id=operation_id,
        result=result,
        now=now,
    )
    expected_scope = OperationScope.partial((ResourceRef.from_source_path(path),))
    safety = result_scope_safety(
        result,
        expected_scope,
        expected_operation=CapabilityName.WRITE_TEXT,
    )
    if safety is not None:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=safety,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
            blocked=True,
            blocker_evidence=evidence_ids,
        )
    if not result.succeeded:
        return await finish_tool_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            result=result,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
            evidence_ids=evidence_ids,
        )
    try:
        after = await workspace_read_bytes(workspace, WorkspacePath(path.value))
        current_diff = await workspace_diff(
            workspace,
            attempt_snapshot,
            max_patch_chars=MAX_DIFF_PATCH_CHARS,
        )
    except WorkspaceError as exc:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=f"workspace post-write verification failed: {exc}",
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
        )
    after_sha = hashlib.sha256(after).hexdigest()
    if after != requested:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=(
                f"write_text did not publish the exact requested bytes for {path.value}: "
                f"expected {requested_sha}, found {after_sha}"
            ),
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=previous_mutations,
            rollback=True,
            blocked=True,
        )
    mutation = SourceMutation(path, before_sha, after_sha)
    all_mutations = (*previous_mutations, mutation)
    state = record_source_mutation_evidence(
        state,
        attempt_id=attempt_id,
        operation_id=operation_id,
        mutation=mutation,
        diff=current_diff,
        authorized_paths=authorized_paths,
        now=now,
    )
    unexpected = unexpected_diff_paths(current_diff, authorized_paths)
    if unexpected:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason="write changed unauthorized workspace paths: " + ", ".join(unexpected),
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=all_mutations,
            rollback=True,
            blocked=True,
        )
    return WriteSuccess(state, mutation)


async def execute_load(
    tools: OneCTools,
    workspace: Workspace,
    state: TaskState,
    *,
    plan: Plan,
    paths: tuple[SourcePath, ...],
    scope: OperationScope,
    attempt_id: str,
    operation_id: str,
    now: str,
    controls: OperationControls,
    task_baseline: WorkspaceSnapshot,
    attempt_snapshot: WorkspaceSnapshot,
    mutations: tuple[SourceMutation, ...],
    before_load_review: BeforeLoadReview | None = None,
) -> TaskState | ExecutionResult:
    if before_load_review is not None:
        try:
            review_diff = await workspace_diff(
                workspace,
                attempt_snapshot,
                max_patch_chars=MAX_DIFF_PATCH_CHARS,
            )
        except WorkspaceError as exc:
            return await finish_failure(
                workspace,
                state,
                attempt_id=attempt_id,
                now=now,
                reason=f"pre-verification workspace diff failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=mutations,
                rollback=True,
                blocked=True,
            )
        state = record_diff_evidence(
            state,
            attempt_id=attempt_id,
            diff=review_diff,
            now=now,
        )
        try:
            reviewed = await before_load_review(state, plan, now=now, controls=controls)
        except asyncio.CancelledError:
            return await finish_failure(
                workspace,
                state,
                attempt_id=attempt_id,
                now=now,
                reason=(
                    "pre-load adversarial review cancelled before load_changes; "
                    "no 1C mutation was started by the executor"
                ),
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=mutations,
                rollback=True,
                cancelled=True,
            )
        state = reviewed.state
        if not reviewed.passed:
            review_diagnostic = (
                reviewed.reason
                if reviewed.blocked
                else (
                    "final adversarial review found blocking correctness defects; "
                    f"detail={reviewed.reason}"
                )
            )
            reason = (
                f"failure_signature={reviewed.failure_signature}; final_review={review_diagnostic}"
            )
            return await finish_failure(
                workspace,
                state,
                attempt_id=attempt_id,
                now=now,
                reason=reason,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=mutations,
                rollback=reviewed.blocked,
                blocked=reviewed.blocked,
            )
    result = await tools.load_changes(paths, scope, controls)
    state, evidence_ids = record_operation(
        state,
        attempt_id=attempt_id,
        operation_id=operation_id,
        result=result,
        now=now,
    )
    safety = result_scope_safety(
        result,
        scope,
        expected_operation=CapabilityName.LOAD_CHANGES,
    )
    if safety is not None:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=safety,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=mutations,
            rollback=False,
            blocked=True,
            blocker_evidence=evidence_ids,
        )
    if not result.succeeded:
        return await finish_tool_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            result=result,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=mutations,
            rollback=load_failure_can_restore_source(result),
            evidence_ids=evidence_ids,
        )
    return state


async def execute_check(
    tools: OneCTools,
    workspace: Workspace,
    state: TaskState,
    *,
    attempt_id: str,
    operation_id: str,
    now: str,
    controls: OperationControls,
    task_baseline: WorkspaceSnapshot,
    attempt_snapshot: WorkspaceSnapshot,
    mutations: tuple[SourceMutation, ...],
) -> TaskState | ExecutionResult:
    try:
        actual_diff = await workspace_diff(
            workspace,
            attempt_snapshot,
            max_patch_chars=MAX_DIFF_PATCH_CHARS,
        )
    except WorkspaceError as exc:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=f"mutation classification diff failed before Designer check: {exc}",
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=mutations,
            rollback=False,
            blocked=True,
        )
    classification = classify_mutation(actual_diff)
    state, classification_evidence_ids = record_mutation_classification(
        state,
        classification,
        attempt_id=attempt_id,
        operation_id=f"{operation_id}:mutation-classification",
        now=now,
    )
    if (
        classification.mutation_class is not MutationClass.CODE_ONLY
        or classification.database_update_required is not DatabaseUpdateRequirement.NO
    ):
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=(
                "first code-only executor actual diff no longer classifies as code-only/no-update: "
                f"{classification.mutation_class.value}/"
                f"{classification.database_update_required.value}"
            ),
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=mutations,
            rollback=False,
            blocked=True,
            blocker_evidence=classification_evidence_ids,
            blocker_kind=BlockerKind.SAFETY_BOUNDARY,
        )

    result = await tools.check_configuration(controls)
    state, evidence_ids = record_operation(
        state,
        attempt_id=attempt_id,
        operation_id=operation_id,
        result=result,
        now=now,
    )
    safety = result_scope_safety(
        result,
        OperationScope.full(),
        expected_operation=CapabilityName.CHECK_CONFIGURATION,
        require_affected_on_mutation=False,
    )
    if safety is not None:
        return await finish_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            reason=safety,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=mutations,
            rollback=False,
            blocked=True,
            blocker_evidence=evidence_ids,
            blocker_kind=BlockerKind.SAFETY_BOUNDARY,
        )
    if not result.succeeded:
        return await finish_tool_failure(
            workspace,
            state,
            attempt_id=attempt_id,
            now=now,
            result=result,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=mutations,
            rollback=False,
            evidence_ids=evidence_ids,
        )
    return state
