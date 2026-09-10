from __future__ import annotations

import hashlib

from tools.onec import DEFAULT_CONTROLS, CapabilityName, OneCTools, OperationControls, SourcePath
from tools.workspace import Workspace, WorkspaceError, WorkspacePath

from ._executor_ops import (
    BeforeLoadReview,
    WriteSuccess,
    execute_check,
    execute_load,
    execute_write,
)
from ._executor_record import (
    MAX_DIFF_PATCH_CHARS,
    add_snapshot_evidence,
    finish_failure,
    record_diff_evidence,
)
from ._executor_types import (
    ExecutionDecision,
    ExecutionResult,
    ExecutorValidationError,
    SourceEdit,
    SourceMutation,
)
from ._executor_validate import (
    missing_capabilities,
    resource_reference,
    unexpected_diff_paths,
    validate_plan_identity,
    validate_preflight,
)
from ._executor_workspace import create_attempt_snapshot, create_task_baseline
from ._executor_workspace import diff as workspace_diff
from ._executor_workspace import read_bytes as workspace_read_bytes
from ._planner_types import Plan, PlannerValidationError, PlanStepKind
from .state import (
    AttemptStatus,
    Blocker,
    BlockerKind,
    TaskState,
    TaskStateError,
    TaskStatus,
)


class CodeExecutor:
    """Mechanical bounded executor for one code-only BSL attempt."""

    def __init__(
        self,
        tools: OneCTools,
        workspace: Workspace,
        *,
        before_load_review: BeforeLoadReview | None = None,
    ) -> None:
        self._tools = tools
        self._workspace = workspace
        self._before_load_review = before_load_review

    async def execute(
        self,
        state: TaskState,
        plan: Plan,
        edits: tuple[SourceEdit, ...],
        *,
        attempt_id: str,
        now: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExecutionResult:
        if state.status is not TaskStatus.EXECUTING:
            return _blocked_before_attempt(
                state,
                "code-only attempt requires executing TaskState",
                now=now,
            )
        try:
            validate_plan_identity(state, plan)
        except (ExecutorValidationError, ValueError, TypeError) as exc:
            return _blocked_before_attempt(state, str(exc), now=now)

        manifest = self._tools.capabilities()
        missing = missing_capabilities(plan, manifest)
        if missing:
            reason = "required semantic capabilities are unavailable: " + "; ".join(missing)
            try:
                blocked = state.transition(
                    TaskStatus.BLOCKED,
                    updated_at=now,
                    blocker=Blocker(BlockerKind.UNSUPPORTED_CAPABILITY, reason[:2048]),
                )
            except TaskStateError:
                blocked = state
            return ExecutionResult(ExecutionDecision.BLOCKED, blocked, None, reason)

        try:
            source_paths, load_scope = validate_preflight(state, plan, edits, manifest)
        except (ExecutorValidationError, PlannerValidationError, TaskStateError, ValueError) as exc:
            return _blocked_before_attempt(state, str(exc), now=now)

        try:
            working = state.start_attempt(
                attempt_id=attempt_id,
                plan_revision=plan.revision,
                started_at=now,
                intended_scope=tuple(path.value for path in source_paths),
            )
        except TaskStateError as exc:
            return _blocked_before_attempt(
                state,
                f"attempt metadata is invalid: {exc}",
                now=now,
            )

        try:
            task_baseline = await create_task_baseline(self._workspace)
            attempt_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return _blocked_before_attempt(
                state,
                f"workspace baseline failed: {exc}",
                now=now,
            )

        working = add_snapshot_evidence(
            working,
            attempt_id=attempt_id,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            now=now,
        )
        edits_by_path = {item.path: item for item in edits}
        authorized_paths = set(source_paths)
        mutations: list[SourceMutation] = []
        loaded = False
        operation_index = 0

        for step in plan.implementation_steps:
            if step.kind is PlanStepKind.DISCOVERY:
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason="execution received a plan with unresolved discovery steps",
                    task_baseline=task_baseline,
                    attempt_snapshot=attempt_snapshot,
                    mutations=tuple(mutations),
                    rollback=not loaded,
                )
            planned_step_paths = tuple(
                SourcePath(resource_reference(plan, resource_id))
                for resource_id in step.resource_ids
            )
            step_paths = tuple(path for path in planned_step_paths if path in authorized_paths)
            for capability in step.capabilities:
                if (
                    capability in {CapabilityName.WRITE_TEXT, CapabilityName.LOAD_CHANGES}
                    and not step_paths
                ):
                    continue
                operation_index += 1
                if capability is CapabilityName.WRITE_TEXT:
                    for path in step_paths:
                        operation_id = (
                            f"{attempt_id}:{operation_index}:{capability.value}:{path.value}"
                        )
                        write_result = await execute_write(
                            self._tools,
                            self._workspace,
                            working,
                            path=path,
                            edit=edits_by_path[path],
                            authorized_paths=source_paths,
                            attempt_id=attempt_id,
                            operation_id=operation_id,
                            now=now,
                            controls=controls,
                            task_baseline=task_baseline,
                            attempt_snapshot=attempt_snapshot,
                            previous_mutations=tuple(mutations),
                        )
                        if isinstance(write_result, ExecutionResult):
                            return write_result
                        assert isinstance(write_result, WriteSuccess)
                        working = write_result.state
                        mutations.append(write_result.mutation)
                elif capability is CapabilityName.LOAD_CHANGES:
                    operation_id = f"{attempt_id}:{operation_index}:{capability.value}"
                    load_result = await execute_load(
                        self._tools,
                        self._workspace,
                        working,
                        plan=plan,
                        paths=step_paths,
                        scope=load_scope,
                        attempt_id=attempt_id,
                        operation_id=operation_id,
                        now=now,
                        controls=controls,
                        task_baseline=task_baseline,
                        attempt_snapshot=attempt_snapshot,
                        mutations=tuple(mutations),
                        before_load_review=self._before_load_review,
                    )
                    if isinstance(load_result, ExecutionResult):
                        return load_result
                    working = load_result
                    loaded = True
                else:
                    return await finish_failure(
                        self._workspace,
                        working,
                        attempt_id=attempt_id,
                        now=now,
                        reason=(
                            f"unsupported code-only implementation capability: {capability.value}"
                        ),
                        task_baseline=task_baseline,
                        attempt_snapshot=attempt_snapshot,
                        mutations=tuple(mutations),
                        rollback=not loaded,
                    )

        if not loaded:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="code-only attempt reached verification without a successful partial load",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=tuple(mutations),
                rollback=True,
            )

        operation_index += 1
        check = await execute_check(
            self._tools,
            self._workspace,
            working,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:{operation_index}:check_configuration",
            now=now,
            controls=controls,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=tuple(mutations),
        )
        if isinstance(check, ExecutionResult):
            return check
        working = check

        try:
            final_diff = await workspace_diff(
                self._workspace,
                attempt_snapshot,
                max_patch_chars=MAX_DIFF_PATCH_CHARS,
            )
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"final workspace diff failed after load/check: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=tuple(mutations),
                rollback=False,
                blocked=True,
            )
        unexpected = unexpected_diff_paths(final_diff, source_paths)
        if unexpected:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="post-check workspace contains unauthorized mutations: "
                + ", ".join(unexpected),
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=tuple(mutations),
                rollback=False,
                blocked=True,
            )

        for edit in edits:
            expected = edit.content.encode("utf-8")
            try:
                actual = await workspace_read_bytes(
                    self._workspace,
                    WorkspacePath(edit.path.value),
                )
            except WorkspaceError as exc:
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason=f"final source attestation failed for {edit.path.value}: {exc}",
                    task_baseline=task_baseline,
                    attempt_snapshot=attempt_snapshot,
                    mutations=tuple(mutations),
                    rollback=False,
                    blocked=True,
                )
            if actual != expected:
                actual_sha = hashlib.sha256(actual).hexdigest()
                expected_sha = hashlib.sha256(expected).hexdigest()
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason=(
                        f"final source bytes changed after authorized write for {edit.path.value}: "
                        f"expected {expected_sha}, found {actual_sha}"
                    ),
                    task_baseline=task_baseline,
                    attempt_snapshot=attempt_snapshot,
                    mutations=tuple(mutations),
                    rollback=False,
                    blocked=True,
                )

        working = record_diff_evidence(
            working,
            attempt_id=attempt_id,
            diff=final_diff,
            now=now,
        )
        changed = tuple(item.path.value for item in final_diff.stats)
        current = working.current_attempt
        assert current is not None
        working = working.finish_attempt(
            attempt_id=attempt_id,
            finished_at=now,
            status=AttemptStatus.SUCCEEDED,
            changed_resources=changed,
            tool_outcomes=current.tool_outcomes,
            diff_evidence_ids=current.diff_evidence_ids,
        )
        working = working.transition(TaskStatus.VERIFYING, updated_at=now)
        return ExecutionResult(
            ExecutionDecision.SUCCEEDED,
            working,
            attempt_id,
            "bounded code-only attempt loaded and passed required Designer checks",
            task_baseline,
            attempt_snapshot,
            final_diff,
            tuple(mutations),
            False,
        )


def _blocked_before_attempt(state: TaskState, reason: str, *, now: str) -> ExecutionResult:
    blocked = state
    if state.status is TaskStatus.EXECUTING:
        try:
            blocked = state.transition(
                TaskStatus.BLOCKED,
                updated_at=now,
                blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, reason[:2048]),
            )
        except TaskStateError:
            blocked = state
    return ExecutionResult(ExecutionDecision.BLOCKED, blocked, None, reason)


__all__ = [
    "CodeExecutor",
    "ExecutionDecision",
    "ExecutionResult",
    "ExecutorValidationError",
    "SourceEdit",
    "SourceMutation",
]
