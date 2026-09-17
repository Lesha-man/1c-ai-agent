from __future__ import annotations

import hashlib
from collections.abc import Callable

from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttestationResult,
    MetadataEditResult,
    MetadataFailureKind,
    MetadataMutationRequest,
    MetadataOperationName,
    MetadataTools,
    metadata_root_source_path,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace, WorkspaceError, WorkspacePath, WorkspaceSnapshot

from ._executor_ops import BeforeLoadReview, execute_load
from ._executor_record import (
    MAX_DIFF_PATCH_CHARS,
    add_snapshot_evidence,
    finish_failure,
    finish_tool_failure,
    record_diff_evidence,
    record_operation,
    record_source_mutation_evidence,
    result_has_unknown_mutation,
)
from ._executor_types import (
    ExecutionDecision,
    ExecutionResult,
    ExecutorValidationError,
    SourceMutation,
)
from ._executor_validate import result_scope_safety, validate_plan_identity
from ._executor_workspace import create_attempt_snapshot, create_task_baseline
from ._executor_workspace import diff as workspace_diff
from ._executor_workspace import read_bytes as workspace_read_bytes
from ._planner_types import ExpectedMutationClass, Plan, PlanChangeClass, PlannedResourceKind
from .mutation import MutationUpdateDecision, enforce_database_update_policy
from .state import (
    AttemptStatus,
    Blocker,
    BlockerKind,
    EvidenceKind,
    EvidenceRef,
    MutationState,
    TaskState,
    TaskStateError,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)

InitialDumpAdditionalPaths = Callable[
    [MetadataMutationRequest, OperationResult[tuple[SourcePath, ...]]],
    tuple[WorkspacePath, ...],
]


_REQUIRED_RUNTIME_CAPABILITIES = frozenset(
    {
        CapabilityName.DUMP_OBJECTS,
        CapabilityName.LOAD_CHANGES,
        CapabilityName.CHECK_CONFIGURATION,
        CapabilityName.UPDATE_DATABASE,
    }
)


class MetadataExecutor:
    """Mechanical executor for one typed structural metadata edit on an existing object."""

    def __init__(
        self,
        metadata_tools: MetadataTools,
        tools: OneCTools,
        workspace: Workspace,
        *,
        before_load_review: BeforeLoadReview | None = None,
        initial_dump_additional_paths: InitialDumpAdditionalPaths | None = None,
    ) -> None:
        self._metadata_tools = metadata_tools
        self._tools = tools
        self._workspace = workspace
        self._before_load_review = before_load_review
        self._initial_dump_additional_paths = initial_dump_additional_paths

    async def execute(
        self,
        state: TaskState,
        plan: Plan,
        request: MetadataMutationRequest,
        *,
        attempt_id: str,
        now: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExecutionResult:
        operation = _request_operation(request)
        preflight_error = _validate_preflight(
            state,
            plan,
            request,
            self._metadata_tools,
            self._tools,
        )
        if preflight_error is not None:
            return _blocked_before_attempt(state, preflight_error, now=now)

        try:
            task_baseline = await create_task_baseline(self._workspace)
            pre_dump_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return _blocked_before_attempt(
                state,
                f"workspace baseline failed before metadata attempt: {exc}",
                now=now,
            )

        scope = OperationScope.partial((ResourceRef.from_target(request.target),))
        try:
            working = state.start_attempt(
                attempt_id=attempt_id,
                plan_revision=plan.revision,
                started_at=now,
                intended_scope=(request.target.reference,),
            )
        except TaskStateError as exc:
            return _blocked_before_attempt(state, f"attempt metadata is invalid: {exc}", now=now)

        dump_operation_id = f"{attempt_id}:1:dump_objects"
        dump = await self._tools.dump_objects((request.target,), scope, controls)
        working, dump_evidence = record_operation(
            working,
            attempt_id=attempt_id,
            operation_id=dump_operation_id,
            now=now,
            result=dump,
        )
        dump_safety = result_scope_safety(
            dump,
            scope,
            expected_operation=CapabilityName.DUMP_OBJECTS,
        )
        if not dump.succeeded or dump_safety is not None:
            dump_unknown = result_has_unknown_mutation(dump)
            if dump_safety is not None:
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason=dump_safety,
                    task_baseline=task_baseline,
                    attempt_snapshot=pre_dump_snapshot,
                    mutations=(),
                    rollback=not dump_unknown,
                    blocked=True,
                    unknown=dump_unknown,
                    blocker_evidence=dump_evidence,
                )
            return await finish_tool_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                result=dump,
                task_baseline=task_baseline,
                attempt_snapshot=pre_dump_snapshot,
                mutations=(),
                rollback=not dump_unknown,
                evidence_ids=dump_evidence,
            )
        dump_paths = tuple(dump.value or ())
        additional_paths = (
            ()
            if self._initial_dump_additional_paths is None
            else self._initial_dump_additional_paths(request, dump)
        )
        dump_materialization_error = await _target_dump_error(
            self._workspace,
            pre_dump_snapshot,
            dump_paths,
            request,
            allowed_additional_paths=additional_paths,
        )
        if dump_materialization_error is not None:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=dump_materialization_error,
                task_baseline=task_baseline,
                attempt_snapshot=pre_dump_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=dump_evidence,
            )

        try:
            attempt_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"post-dump workspace snapshot failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=pre_dump_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=dump_evidence,
            )
        working = add_snapshot_evidence(
            working,
            attempt_id=attempt_id,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            now=now,
        )

        metadata_result = await _execute_metadata_edit(self._metadata_tools, request, controls)
        metadata_operation_id = f"{attempt_id}:2:{operation.value}"
        working, metadata_evidence = _record_metadata_operation(
            working,
            attempt_id=attempt_id,
            operation_id=metadata_operation_id,
            result=metadata_result,
            now=now,
        )
        edit_safety = _metadata_edit_safety(metadata_result, request)
        if not metadata_result.succeeded or edit_safety is not None:
            unknown = metadata_result.status is OperationStatus.UNKNOWN or (
                metadata_result.failure is not None
                and metadata_result.failure.mutation_state is ToolMutationState.UNKNOWN
            )
            cancelled = metadata_result.status is OperationStatus.CANCELLED
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=edit_safety or _metadata_failure_reason(metadata_result),
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=not unknown,
                unknown=unknown,
                cancelled=cancelled,
                blocked=unknown or edit_safety is not None,
                blocker_evidence=metadata_evidence,
            )

        receipt = metadata_result.receipt
        assert receipt is not None
        try:
            current = await workspace_read_bytes(self._workspace, receipt.source_path)
            diff = await workspace_diff(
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
                reason=f"metadata source attestation failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=metadata_evidence,
            )

        snapshot_file = attempt_snapshot.by_path().get(receipt.source_path)
        current_sha = hashlib.sha256(current).hexdigest()
        if (
            snapshot_file is None
            or snapshot_file.sha256 != receipt.before_sha256
            or current_sha != receipt.after_sha256
        ):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="metadata editor receipt does not attest the exact snapshotted source bytes",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=metadata_evidence,
            )
        changed_paths = tuple(item.path for item in diff.stats)
        if changed_paths != (receipt.source_path,):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=(
                    "metadata editor changed paths outside the exact requested object source: "
                    + ", ".join(path.value for path in changed_paths)
                ),
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=metadata_evidence,
            )

        mutation = SourceMutation(
            SourcePath(receipt.source_path.value),
            receipt.before_sha256,
            receipt.after_sha256,
        )
        working = record_source_mutation_evidence(
            working,
            attempt_id=attempt_id,
            operation_id=metadata_operation_id,
            mutation=mutation,
            diff=diff,
            authorized_paths=(mutation.path,),
            now=now,
        )
        working = record_diff_evidence(working, attempt_id=attempt_id, diff=diff, now=now)

        load = await execute_load(
            self._tools,
            self._workspace,
            working,
            plan=plan,
            paths=(mutation.path,),
            scope=scope,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:3:load_changes",
            now=now,
            controls=controls,
            task_baseline=task_baseline,
            attempt_snapshot=attempt_snapshot,
            mutations=(mutation,),
            before_load_review=self._before_load_review,
        )
        if isinstance(load, ExecutionResult):
            return load
        working = load

        check = await self._tools.check_configuration(controls)
        working, check_evidence = record_operation(
            working,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:4:check_configuration",
            now=now,
            result=check,
        )
        check_safety = result_scope_safety(
            check,
            OperationScope.full(),
            expected_operation=CapabilityName.CHECK_CONFIGURATION,
        )
        if not check.succeeded or check_safety is not None:
            if check_safety is not None:
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason=check_safety,
                    task_baseline=task_baseline,
                    attempt_snapshot=attempt_snapshot,
                    mutations=(mutation,),
                    rollback=False,
                    blocked=True,
                    blocker_evidence=check_evidence,
                )
            return await finish_tool_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                result=check,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                evidence_ids=check_evidence,
            )

        try:
            post_check_diff = await workspace_diff(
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
                reason=f"post-check metadata diff failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )
        if tuple(item.path for item in post_check_diff.stats) != (receipt.source_path,):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="load/check introduced workspace mutations outside the requested metadata XML",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )

        policy = await enforce_database_update_policy(
            self._tools,
            working,
            post_check_diff,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:5:update_database",
            planned_change_class=PlanChangeClass.METADATA,
            now=now,
            controls=controls,
        )
        working = policy.state
        if policy.decision is not MutationUpdateDecision.UPDATED:
            blocked = policy.decision in {
                MutationUpdateDecision.BLOCKED,
                MutationUpdateDecision.UNKNOWN,
                MutationUpdateDecision.SKIPPED,
            }
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=(
                    "metadata database-update policy did not prove completion: "
                    f"{policy.decision.value}: {policy.reason}"
                ),
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                unknown=policy.decision is MutationUpdateDecision.UNKNOWN,
                blocked=blocked,
            )

        try:
            pre_verify_dump_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"pre-verification workspace snapshot failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )
        verify_dump = await self._tools.dump_objects((request.target,), scope, controls)
        working, verify_dump_evidence = record_operation(
            working,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:6:dump_objects",
            now=now,
            result=verify_dump,
        )
        verify_dump_safety = result_scope_safety(
            verify_dump,
            scope,
            expected_operation=CapabilityName.DUMP_OBJECTS,
        )
        if not verify_dump.succeeded or verify_dump_safety is not None:
            if verify_dump_safety is not None:
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason=verify_dump_safety,
                    task_baseline=task_baseline,
                    attempt_snapshot=attempt_snapshot,
                    mutations=(mutation,),
                    rollback=False,
                    blocked=True,
                    blocker_evidence=verify_dump_evidence,
                )
            return await finish_tool_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                result=verify_dump,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                evidence_ids=verify_dump_evidence,
            )
        verify_materialization_error = await _target_dump_error(
            self._workspace,
            pre_verify_dump_snapshot,
            tuple(verify_dump.value or ()),
            request,
        )
        if verify_materialization_error is not None:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"post-update verification {verify_materialization_error}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=verify_dump_evidence,
            )
        try:
            post_verify_dump_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"post-verification dump snapshot failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=verify_dump_evidence,
            )

        attestation = await _attest_metadata(self._metadata_tools, request, controls)
        attestation_operation_id = f"{attempt_id}:7:{_attestation_operation_name(operation)}"
        working, attestation_evidence = _record_metadata_attestation(
            working,
            attempt_id=attempt_id,
            operation_id=attestation_operation_id,
            result=attestation,
            now=now,
        )
        attestation_safety = _metadata_attestation_safety(
            attestation,
            request,
            self._metadata_tools,
        )
        if not attestation.succeeded or attestation_safety is not None:
            cancelled = attestation.status is OperationStatus.CANCELLED
            reason = attestation_safety or _metadata_attestation_failure_reason(attestation)
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=reason,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                cancelled=cancelled,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )

        try:
            final_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"post-attestation workspace snapshot failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )
        if final_snapshot.snapshot_id != post_verify_dump_snapshot.snapshot_id:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="workspace changed while semantic metadata attestation was running",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )

        attested = attestation.attestation
        assert attested is not None
        try:
            final_root_bytes = await workspace_read_bytes(self._workspace, receipt.source_path)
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
                reason=f"final metadata workspace attestation failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )
        final_sha = hashlib.sha256(final_root_bytes).hexdigest()
        if final_sha != attested.source_sha256:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="final workspace bytes changed after semantic metadata attestation",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )
        final_paths = tuple(item.path for item in final_diff.stats)
        if receipt.source_path not in final_paths or any(
            not _is_target_metadata_path(path.value, receipt.source_path) for path in final_paths
        ):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="final re-dumped workspace diff is outside the requested metadata object",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )
        final_mutation = SourceMutation(
            SourcePath(receipt.source_path.value),
            receipt.before_sha256,
            final_sha,
        )
        working = record_source_mutation_evidence(
            working,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:7:final-source",
            mutation=final_mutation,
            diff=final_diff,
            authorized_paths=tuple(SourcePath(path.value) for path in final_paths),
            now=now,
        )
        working = record_diff_evidence(
            working,
            attempt_id=attempt_id,
            diff=final_diff,
            now=now,
        )
        working = working.add_evidence(
            EvidenceRef(
                evidence_id=f"{attempt_id}:7:final-snapshot",
                kind=EvidenceKind.IMPLEMENTATION,
                source="workspace.metadata-final-snapshot",
                recorded_at=now,
                summary=(
                    f"snapshot_sha256={final_snapshot.snapshot_id.value}; "
                    f"source={receipt.source_path.value}; source_sha256={final_sha}"
                ),
                artifact_ref=f"workspace-snapshot:sha256:{final_snapshot.snapshot_id.value}",
                attempt_id=attempt_id,
                operation_id=f"{attempt_id}:7:final-snapshot",
            ),
            updated_at=now,
        )

        current_attempt = working.current_attempt
        assert current_attempt is not None
        working = working.finish_attempt(
            attempt_id=attempt_id,
            finished_at=now,
            status=AttemptStatus.SUCCEEDED,
            changed_resources=tuple(path.value for path in final_paths),
            tool_outcomes=current_attempt.tool_outcomes,
            diff_evidence_ids=current_attempt.diff_evidence_ids,
        )
        working = working.transition(TaskStatus.VERIFYING, updated_at=now)
        return ExecutionResult(
            ExecutionDecision.SUCCEEDED,
            working,
            attempt_id,
            (
                "typed metadata edit passed structural validation, partial load, Designer check, "
                "database update, fresh targeted re-dump and semantic metadata attestation"
            ),
            task_baseline,
            attempt_snapshot,
            final_diff,
            (final_mutation,),
            False,
        )


async def _target_dump_error(
    workspace: Workspace,
    before: WorkspaceSnapshot,
    returned_paths: tuple[SourcePath, ...],
    request: MetadataMutationRequest,
    *,
    allowed_additional_paths: tuple[WorkspacePath, ...] = (),
) -> str | None:
    expected_root = metadata_root_source_path(request.target)
    if SourcePath(expected_root.value) not in returned_paths:
        return "dump did not return the exact requested metadata root source"
    invalid_returned = tuple(
        path for path in returned_paths if not _is_target_metadata_path(path.value, expected_root)
    )
    if invalid_returned:
        return "dump returned sources outside the requested metadata object: " + ", ".join(
            path.value for path in invalid_returned
        )
    try:
        await workspace_read_bytes(workspace, expected_root)
        materialization_diff = await workspace_diff(
            workspace,
            before,
            max_patch_chars=MAX_DIFF_PATCH_CHARS,
        )
    except WorkspaceError as exc:
        return f"dumped metadata root could not be attested: {exc}"
    allowed = set(allowed_additional_paths)
    invalid_delta = tuple(
        item.path
        for item in materialization_diff.stats
        if not _is_target_metadata_path(item.path.value, expected_root) and item.path not in allowed
    )
    if invalid_delta:
        return "dump changed workspace paths outside the requested metadata object: " + ", ".join(
            path.value for path in invalid_delta
        )
    return None


def _is_target_metadata_path(value: str, expected_root: WorkspacePath) -> bool:
    if value == expected_root.value:
        return True
    subtree = expected_root.value.removesuffix(".xml") + "/"
    return value.startswith(subtree)


def _validate_preflight(
    state: TaskState,
    plan: Plan,
    request: MetadataMutationRequest,
    metadata_tools: MetadataTools,
    tools: OneCTools,
) -> str | None:
    if state.status is not TaskStatus.EXECUTING:
        return "metadata attempt requires executing TaskState"
    try:
        validate_plan_identity(state, plan)
    except (ExecutorValidationError, ValueError, TypeError) as exc:
        return str(exc)
    if plan.change_class is not PlanChangeClass.METADATA:
        return "metadata executor requires a metadata plan"
    if plan.expected_mutation is not ExpectedMutationClass.CONFIGURATION_CHANGE:
        return "metadata executor requires configuration-change mutation intent"
    operation = _request_operation(request)
    if (
        len(plan.metadata_requests) != 1
        or plan.metadata_requests[0].request != request
        or plan.metadata_requests[0].operation is not operation
    ):
        return "metadata executor requires the exact digest-bound typed metadata request"

    manifest = tools.capabilities()
    unavailable_runtime: list[str] = []
    for name in _REQUIRED_RUNTIME_CAPABILITIES:
        runtime_capability = manifest.get(name)
        if runtime_capability is None:
            unavailable_runtime.append(f"{name.value}: not declared")
        elif not runtime_capability.available:
            unavailable_runtime.append(
                f"{name.value}: {runtime_capability.unavailable_reason or 'unavailable'}"
            )
        elif name is CapabilityName.LOAD_CHANGES and not runtime_capability.supports_partial:
            unavailable_runtime.append(f"{name.value}(partial): partial scope unsupported")
    if unavailable_runtime:
        return "required metadata runtime capabilities are unavailable: " + "; ".join(
            sorted(unavailable_runtime)
        )

    mutating_resources = tuple(item for item in plan.resources if item.mutating)
    if (
        len(mutating_resources) != 1
        or mutating_resources[0].kind is not PlannedResourceKind.CONFIGURATION_TARGET
        or mutating_resources[0].reference != request.target.reference
    ):
        return "metadata plan must authorize exactly the requested existing configuration target"
    target_resource = mutating_resources[0]
    if not target_resource.evidence_ids or target_resource.discovery_step_id is not None:
        return (
            "metadata target must be fully resolved by durable discovery evidence before execution"
        )
    if CapabilityName.LOAD_CHANGES not in plan.required_capabilities:
        return "metadata plan does not durably authorize the required partial load"
    required_kinds = {item.verification_kind for item in plan.acceptance_criteria if item.required}
    if (
        VerificationKind.DESIGNER not in required_kinds
        or VerificationKind.DATABASE not in required_kinds
    ):
        return "metadata plan requires authoritative Designer and database acceptance criteria"
    metadata_capability = metadata_tools.capabilities().get(operation)
    if metadata_capability is None or not metadata_capability.available:
        return f"typed {operation.value} metadata capability is unavailable"
    if request.target.object_type not in metadata_capability.supported_object_types:
        return f"metadata object type is unsupported: {request.target.object_type}"
    if request.attribute.value_type.kind not in metadata_capability.supported_scalar_types:
        return f"metadata attribute type is unsupported: {request.attribute.value_type.kind.value}"
    if metadata_capability.provenance is None:
        return "typed metadata capability is missing its tool attestation"
    return None


def _request_operation(request: MetadataMutationRequest) -> MetadataOperationName:
    if isinstance(request, AddAttributeRequest):
        return MetadataOperationName.ADD_ATTRIBUTE
    if isinstance(request, AddTabularSectionAttributeRequest):
        return MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
    raise TypeError(f"unsupported repository metadata request: {type(request).__name__}")


def _request_tabular_section(request: MetadataMutationRequest) -> str | None:
    return (
        request.tabular_section if isinstance(request, AddTabularSectionAttributeRequest) else None
    )


async def _execute_metadata_edit(
    metadata_tools: MetadataTools,
    request: MetadataMutationRequest,
    controls: OperationControls,
) -> MetadataEditResult:
    if isinstance(request, AddAttributeRequest):
        return await metadata_tools.add_attribute(request, controls)
    if isinstance(request, AddTabularSectionAttributeRequest):
        return await metadata_tools.add_tabular_section_attribute(request, controls)
    raise TypeError(f"unsupported repository metadata request: {type(request).__name__}")


async def _attest_metadata(
    metadata_tools: MetadataTools,
    request: MetadataMutationRequest,
    controls: OperationControls,
) -> MetadataAttestationResult:
    if isinstance(request, AddAttributeRequest):
        return await metadata_tools.attest_attribute(request, controls)
    if isinstance(request, AddTabularSectionAttributeRequest):
        return await metadata_tools.attest_tabular_section_attribute(request, controls)
    raise TypeError(f"unsupported repository metadata request: {type(request).__name__}")


def _metadata_edit_safety(
    result: MetadataEditResult,
    request: MetadataMutationRequest,
) -> str | None:
    operation = _request_operation(request)
    if result.operation is not operation or result.request != request:
        return "metadata editor returned a mismatched semantic request"
    if not result.succeeded:
        return None
    receipt = result.receipt
    assert receipt is not None
    expected_root = metadata_root_source_path(request.target)
    if (
        receipt.target != request.target
        or receipt.attribute != request.attribute
        or receipt.source_path != expected_root
        or receipt.tabular_section != _request_tabular_section(request)
    ):
        return "metadata editor receipt does not describe the exact requested target/source"
    return None


def _attestation_operation_name(operation: MetadataOperationName) -> str:
    if operation is MetadataOperationName.ADD_ATTRIBUTE:
        return "attest_attribute"
    if operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE:
        return "attest_tabular_section_attribute"
    raise ValueError(f"unsupported metadata operation: {operation.value}")


def _record_metadata_operation(
    state: TaskState,
    *,
    attempt_id: str,
    operation_id: str,
    result: MetadataEditResult,
    now: str,
) -> tuple[TaskState, tuple[str, ...]]:
    evidence_ids: list[str] = []
    summary = [
        f"operation={result.operation.value}",
        f"status={result.status.value}",
        f"target={result.request.target.reference}",
        f"attribute={result.request.attribute.name}",
        f"type={result.request.attribute.value_type.upstream_spec}",
    ]
    tabular_section = _request_tabular_section(result.request)
    if tabular_section is not None:
        summary.append(f"tabular_section={tabular_section}")
    artifact_ref = None
    if result.receipt is not None:
        receipt = result.receipt
        summary.extend(
            (
                f"source={receipt.source_path.value}",
                f"before_sha256={receipt.before_sha256}",
                f"after_sha256={receipt.after_sha256}",
                f"tool_attestation={receipt.provenance.attestation_id}",
            )
        )
        artifact_ref = f"workspace:{receipt.source_path.value}"
    if result.failure is not None:
        summary.extend(
            (
                f"failure={result.failure.kind.value}",
                f"mutation_state={result.failure.mutation_state.value}",
                f"retryability={result.failure.retryability.value}",
            )
        )
    source = (
        "MetadataTools.add_attribute"
        if result.operation is MetadataOperationName.ADD_ATTRIBUTE
        else "MetadataTools.add_tabular_section_attribute"
    )
    evidence_id = f"{operation_id}:metadata"
    state = state.add_evidence(
        EvidenceRef(
            evidence_id=evidence_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source=source,
            recorded_at=now,
            summary="; ".join(summary)[:1800],
            artifact_ref=artifact_ref,
            attempt_id=attempt_id,
            operation_id=operation_id,
        ),
        updated_at=now,
    )
    evidence_ids.append(evidence_id)
    for index, diagnostic in enumerate(result.diagnostics, start=1):
        diagnostic_id = f"{operation_id}:diagnostic:{index}"
        state = state.add_evidence(
            EvidenceRef(
                evidence_id=diagnostic_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source=f"{source}.diagnostic",
                recorded_at=now,
                summary=f"{diagnostic.code}: {diagnostic.message}"[:1800],
                attempt_id=attempt_id,
                operation_id=operation_id,
            ),
            updated_at=now,
        )
        evidence_ids.append(diagnostic_id)
    outcome = ToolOutcome.bounded(
        operation_id=operation_id,
        capability=CapabilityName.WRITE_TEXT,
        status=_metadata_outcome_status(result.status),
        mutation_state=_metadata_mutation_state(result),
        recorded_at=now,
        evidence_ids=tuple(evidence_ids),
        failure_kind=_metadata_failure_kind(result),
        retryability=None if result.failure is None else result.failure.retryability,
        diagnostic=None if result.failure is None else result.failure.message,
    )
    state = state.record_attempt_progress(
        attempt_id=attempt_id,
        updated_at=now,
        tool_outcome=outcome,
    )
    return state, tuple(evidence_ids)


def _record_metadata_attestation(
    state: TaskState,
    *,
    attempt_id: str,
    operation_id: str,
    result: MetadataAttestationResult,
    now: str,
) -> tuple[TaskState, tuple[str, ...]]:
    evidence_ids: list[str] = []
    summary = [
        f"operation={result.operation.value}",
        f"status={result.status.value}",
        f"target={result.request.target.reference}",
        f"attribute={result.request.attribute.name}",
        f"type={result.request.attribute.value_type.upstream_spec}",
    ]
    tabular_section = _request_tabular_section(result.request)
    if tabular_section is not None:
        summary.append(f"tabular_section={tabular_section}")
    artifact_ref = None
    if result.attestation is not None:
        item = result.attestation
        summary.extend(
            (
                f"source={item.source_path.value}",
                f"source_sha256={item.source_sha256}",
                f"tool_attestation={item.tool_attestation}",
            )
        )
        artifact_ref = f"workspace:{item.source_path.value}"
    if result.failure is not None:
        summary.extend(
            (
                f"failure={result.failure.kind.value}",
                f"retryability={result.failure.retryability.value}",
            )
        )
    source = (
        "MetadataTools.attest_attribute"
        if result.operation is MetadataOperationName.ADD_ATTRIBUTE
        else "MetadataTools.attest_tabular_section_attribute"
    )
    evidence_id = f"{operation_id}:metadata-attestation"
    state = state.add_evidence(
        EvidenceRef(
            evidence_id=evidence_id,
            kind=EvidenceKind.IMPLEMENTATION,
            source=source,
            recorded_at=now,
            summary="; ".join(summary)[:1800],
            artifact_ref=artifact_ref,
            attempt_id=attempt_id,
            operation_id=operation_id,
        ),
        updated_at=now,
    )
    evidence_ids.append(evidence_id)
    for index, diagnostic in enumerate(result.diagnostics, start=1):
        diagnostic_id = f"{operation_id}:diagnostic:{index}"
        state = state.add_evidence(
            EvidenceRef(
                evidence_id=diagnostic_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source=f"{source}.diagnostic",
                recorded_at=now,
                summary=f"{diagnostic.code}: {diagnostic.message}"[:1800],
                attempt_id=attempt_id,
                operation_id=operation_id,
            ),
            updated_at=now,
        )
        evidence_ids.append(diagnostic_id)
    return state, tuple(evidence_ids)


def _metadata_outcome_status(status: OperationStatus) -> ToolOutcomeStatus:
    return {
        OperationStatus.SUCCEEDED: ToolOutcomeStatus.SUCCEEDED,
        OperationStatus.FAILED: ToolOutcomeStatus.FAILED,
        OperationStatus.UNAVAILABLE: ToolOutcomeStatus.UNAVAILABLE,
        OperationStatus.CANCELLED: ToolOutcomeStatus.CANCELLED,
        OperationStatus.UNKNOWN: ToolOutcomeStatus.UNKNOWN,
    }[status]


def _metadata_mutation_state(result: MetadataEditResult) -> MutationState:
    if result.succeeded:
        return MutationState.KNOWN_SUCCEEDED
    failure = result.failure
    assert failure is not None
    if failure.mutation_state is ToolMutationState.UNKNOWN:
        return MutationState.UNKNOWN
    if failure.mutation_state is ToolMutationState.MUTATED:
        return MutationState.KNOWN_SUCCEEDED
    if failure.kind in {
        MetadataFailureKind.INVALID_REQUEST,
        MetadataFailureKind.TARGET_NOT_FOUND,
        MetadataFailureKind.DUPLICATE_ATTRIBUTE,
        MetadataFailureKind.SOURCE_VALIDATION,
        MetadataFailureKind.EDITOR_STARTUP,
        MetadataFailureKind.CANCELLED,
    }:
        return MutationState.NOT_RUN
    return MutationState.KNOWN_FAILED


def _metadata_failure_kind(result: MetadataEditResult) -> FailureKind | None:
    failure = result.failure
    if failure is None:
        return None
    if failure.kind in {
        MetadataFailureKind.INVALID_REQUEST,
        MetadataFailureKind.TARGET_NOT_FOUND,
        MetadataFailureKind.DUPLICATE_ATTRIBUTE,
    }:
        return FailureKind.INVALID_INPUT
    if failure.kind is MetadataFailureKind.SOURCE_VALIDATION:
        return (
            FailureKind.SOURCE_VALIDATION
            if failure.mutation_state is ToolMutationState.NOT_MUTATED
            else FailureKind.INTERNAL
        )
    if failure.kind is MetadataFailureKind.EDITOR_STARTUP:
        return FailureKind.TOOL_STARTUP
    if failure.kind is MetadataFailureKind.TIMEOUT:
        return FailureKind.TIMEOUT
    if failure.kind is MetadataFailureKind.CANCELLED:
        return FailureKind.CANCELLED
    if failure.kind is MetadataFailureKind.UNKNOWN_STATE:
        return FailureKind.UNKNOWN_STATE
    return FailureKind.INTERNAL


def _metadata_attestation_safety(
    result: MetadataAttestationResult,
    request: MetadataMutationRequest,
    metadata_tools: MetadataTools,
) -> str | None:
    operation = _request_operation(request)
    if result.operation is not operation or result.request != request:
        return "metadata attestation returned a mismatched semantic request"
    if not result.succeeded:
        return None
    item = result.attestation
    assert item is not None
    expected_root = metadata_root_source_path(request.target)
    if (
        item.target != request.target
        or item.attribute != request.attribute
        or item.source_path != expected_root
        or item.tabular_section != _request_tabular_section(request)
    ):
        return "metadata attestation does not describe the exact requested target/source"
    capability = metadata_tools.capabilities().get(operation)
    expected_attestation = (
        None
        if capability is None or capability.provenance is None
        else capability.provenance.attestation_id
    )
    if expected_attestation is None or item.tool_attestation != expected_attestation:
        return "metadata attestation does not match the declared repository tool attestation"
    return None


def _metadata_failure_reason(result: MetadataEditResult) -> str:
    if result.failure is None:
        return f"metadata operation ended as {result.status.value} without structured failure"
    prefix = "typed metadata edit failed"
    if result.failure.kind is MetadataFailureKind.UNKNOWN_STATE:
        prefix = "typed metadata edit mutation state is unknown"
    return f"{prefix}: {result.failure.kind.value}: {result.failure.message}"


def _metadata_attestation_failure_reason(result: MetadataAttestationResult) -> str:
    if result.failure is None:
        return f"metadata attestation ended as {result.status.value} without structured failure"
    return (
        "post-update typed metadata attestation failed: "
        f"{result.failure.kind.value}: {result.failure.message}"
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


__all__ = ["MetadataExecutor"]
