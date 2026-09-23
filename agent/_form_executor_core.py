from __future__ import annotations

import hashlib
from typing import TypeAlias

from tools.forms import (
    FormAnalysisResult,
    FormAttestationResult,
    FormEditResult,
    FormOperationName,
    FormTools,
    form_source_path,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace, WorkspaceError, WorkspaceSnapshot

from ._executor_ops import BeforeLoadReview, execute_load
from ._executor_record import (
    MAX_DIFF_PATCH_CHARS,
    add_snapshot_evidence,
    finish_failure,
    finish_tool_failure,
    record_diff_evidence,
    record_operation,
    record_source_mutation_evidence,
)
from ._executor_types import (
    ExecutionDecision,
    ExecutionResult,
    ExecutorValidationError,
    SourceMutation,
)
from ._executor_validate import missing_capabilities, result_scope_safety, validate_plan_identity
from ._executor_workspace import create_attempt_snapshot, create_task_baseline
from ._executor_workspace import diff as workspace_diff
from ._executor_workspace import public_diff_path as workspace_public_diff_path
from ._executor_workspace import read_bytes as workspace_read_bytes
from ._planner_types import Plan, PlanStepKind
from ._planner_validate import validate_plan_semantics
from .form_intent import FormPlanIntent, validate_form_plan
from .mutation import (
    DatabaseUpdateRequirement,
    MutationClass,
    MutationUpdateDecision,
    enforce_database_update_policy,
)
from .state import (
    MAX_EVIDENCE_SUMMARY_CHARS,
    AttemptStatus,
    Blocker,
    BlockerKind,
    EvidenceKind,
    EvidenceRef,
    TaskState,
    TaskStateError,
    TaskStatus,
)

FormResult: TypeAlias = FormAnalysisResult | FormEditResult | FormAttestationResult


class FormExecutor:
    """Mechanical executor for one semantic managed-form InputField edit."""

    def __init__(
        self,
        form_tools: FormTools,
        tools: OneCTools,
        workspace: Workspace,
        *,
        before_load_review: BeforeLoadReview | None = None,
    ) -> None:
        self._form_tools = form_tools
        self._tools = tools
        self._workspace = workspace
        self._before_load_review = before_load_review

    async def execute(
        self,
        state: TaskState,
        plan: Plan,
        *,
        attempt_id: str,
        now: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExecutionResult:
        try:
            intent = _validate_preflight(state, plan, self._form_tools, self._tools)
        except (ExecutorValidationError, ValueError, TypeError) as exc:
            return _blocked_before_attempt(state, str(exc), now=now)

        request = intent.request
        form_workspace_path = form_source_path(request.target, request.form_name)
        try:
            form_diff_path = workspace_public_diff_path(self._workspace, form_workspace_path)
        except WorkspaceError as exc:
            return _blocked_before_attempt(
                state,
                f"managed-form public diff path resolution failed: {exc}",
                now=now,
            )
        form_path = SourcePath(form_workspace_path.value)
        form_diff_source_path = SourcePath(form_diff_path.value)
        scope = OperationScope.partial((ResourceRef.from_target(request.target),))
        try:
            task_baseline = await create_task_baseline(self._workspace)
            pre_dump_snapshot = await create_attempt_snapshot(self._workspace)
        except WorkspaceError as exc:
            return _blocked_before_attempt(
                state,
                f"workspace baseline failed before form attempt: {exc}",
                now=now,
            )

        try:
            working = state.start_attempt(
                attempt_id=attempt_id,
                plan_revision=plan.revision,
                started_at=now,
                intended_scope=(intent.reference,),
            )
        except TaskStateError as exc:
            return _blocked_before_attempt(
                state,
                f"attempt metadata is invalid: {exc}",
                now=now,
            )

        dump = await self._tools.dump_objects((request.target,), scope, controls)
        working, dump_evidence = record_operation(
            working,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:1:dump_objects",
            result=dump,
            now=now,
        )
        dump_safety = result_scope_safety(
            dump,
            scope,
            expected_operation=CapabilityName.DUMP_OBJECTS,
        )
        if not dump.succeeded or dump_safety is not None:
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
                    rollback=True,
                    blocked=True,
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
                rollback=True,
                evidence_ids=dump_evidence,
            )
        try:
            post_dump_bytes = await workspace_read_bytes(self._workspace, form_workspace_path)
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=(
                    "targeted dump did not materialize the discovered managed-form source "
                    f"{form_path.value}: {exc}"
                ),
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
        try:
            snapshotted_form = await workspace_read_bytes(self._workspace, form_workspace_path)
            snapshot_drift = await workspace_diff(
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
                reason=f"post-dump form baseline attestation failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=dump_evidence,
            )
        post_dump_sha = hashlib.sha256(post_dump_bytes).hexdigest()
        baseline_sha = hashlib.sha256(snapshotted_form).hexdigest()
        if post_dump_sha != baseline_sha or not snapshot_drift.is_empty:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="workspace changed while establishing the post-dump form baseline",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=dump_evidence,
            )

        analysis = await self._form_tools.analyze_form(request, controls)
        working, analysis_evidence = _record_form_result(
            working,
            analysis,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:2:analyze_form",
            now=now,
        )
        if not analysis.succeeded:
            return await _finish_form_failure(
                self._workspace,
                working,
                analysis,
                attempt_id=attempt_id,
                now=now,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                evidence_ids=analysis_evidence,
            )
        form_analysis = analysis.analysis
        assert form_analysis is not None
        if form_analysis.source_path != form_workspace_path:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="form analysis attested a source path outside the planned managed form",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=analysis_evidence,
            )
        if baseline_sha != form_analysis.source_sha256:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="form analysis does not attest the exact post-dump baseline bytes",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=analysis_evidence,
            )

        edit = (
            await self._form_tools.add_bound_input_group(request, controls)
            if request.group_name is not None
            else await self._form_tools.add_bound_input_field(request, controls)
        )
        edit_operation_id = f"{attempt_id}:3:{request.edit_operation.value}"
        working, edit_evidence = _record_form_result(
            working,
            edit,
            attempt_id=attempt_id,
            operation_id=edit_operation_id,
            now=now,
        )
        if not edit.succeeded:
            unknown = edit.status is OperationStatus.UNKNOWN or (
                edit.failure is not None
                and edit.failure.mutation_state is ToolMutationState.UNKNOWN
            )
            return await _finish_form_failure(
                self._workspace,
                working,
                edit,
                attempt_id=attempt_id,
                now=now,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=not unknown,
                evidence_ids=edit_evidence,
            )
        receipt = edit.receipt
        assert receipt is not None
        if (
            receipt.target != request.target
            or receipt.form_name != request.form_name
            or receipt.control_name != request.control_name
            or receipt.data_path != request.data_path
            or receipt.group_name != request.group_name
            or receipt.source_path != form_workspace_path
        ):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="form editor receipt does not match the exact semantic plan intent",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=edit_evidence,
            )

        try:
            current = await workspace_read_bytes(self._workspace, form_workspace_path)
            current_diff = await workspace_diff(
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
                reason=f"form source attestation failed after edit: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=edit_evidence,
            )
        current_sha = hashlib.sha256(current).hexdigest()
        if baseline_sha != receipt.before_sha256 or current_sha != receipt.after_sha256:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="form editor receipt does not attest the exact snapshotted source bytes",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=edit_evidence,
            )
        changed_paths = tuple(item.path for item in current_diff.stats)
        if changed_paths != (form_diff_path,):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=(
                    "form editor changed paths outside the exact managed Form.xml: "
                    + ", ".join(path.value for path in changed_paths)
                ),
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(),
                rollback=True,
                blocked=True,
                blocker_evidence=edit_evidence,
            )
        mutation = SourceMutation(form_path, receipt.before_sha256, receipt.after_sha256)
        working = record_source_mutation_evidence(
            working,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:3:{request.edit_operation.value}",
            mutation=mutation,
            diff=current_diff,
            authorized_paths=(form_diff_source_path,),
            now=now,
        )
        working = record_diff_evidence(
            working,
            attempt_id=attempt_id,
            diff=current_diff,
            now=now,
        )

        load = await execute_load(
            self._tools,
            self._workspace,
            working,
            plan=plan,
            paths=(form_path,),
            scope=scope,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:4:load_changes",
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
            operation_id=f"{attempt_id}:5:check_configuration",
            result=check,
            now=now,
        )
        check_safety = result_scope_safety(
            check,
            OperationScope.full(),
            expected_operation=CapabilityName.CHECK_CONFIGURATION,
            require_affected_on_mutation=False,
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
                reason=f"post-check form diff failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )
        if tuple(item.path for item in post_check_diff.stats) != (form_diff_path,):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="load/check introduced workspace mutations outside the managed Form.xml",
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
            operation_id=f"{attempt_id}:6:update_database_policy",
            planned_change_class=plan.change_class,
            now=now,
            controls=controls,
        )
        working = policy.state
        policy_shape_valid = (
            policy.classification.mutation_class is MutationClass.FORM_INTERFACE_ONLY
            and policy.classification.database_update_required is DatabaseUpdateRequirement.YES
            and policy.update_called
        )
        if policy.decision is not MutationUpdateDecision.UPDATED or not policy_shape_valid:
            blocked = (
                policy.decision
                in {
                    MutationUpdateDecision.BLOCKED,
                    MutationUpdateDecision.UNKNOWN,
                    MutationUpdateDecision.SKIPPED,
                }
                or not policy_shape_valid
            )
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=(
                    "form database-update policy did not prove completion: "
                    f"{policy.decision.value}: {policy.reason}; "
                    f"class={policy.classification.mutation_class.value}; "
                    f"database_update_required="
                    f"{policy.classification.database_update_required.value}; "
                    f"update_called={policy.update_called}"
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
                reason=f"pre-verification form snapshot failed: {exc}",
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
            operation_id=f"{attempt_id}:7:dump_objects",
            result=verify_dump,
            now=now,
        )
        verify_safety = result_scope_safety(
            verify_dump,
            scope,
            expected_operation=CapabilityName.DUMP_OBJECTS,
        )
        if not verify_dump.succeeded or verify_safety is not None:
            if verify_safety is not None:
                return await finish_failure(
                    self._workspace,
                    working,
                    attempt_id=attempt_id,
                    now=now,
                    reason=verify_safety,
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
        try:
            redumped = await workspace_read_bytes(self._workspace, form_workspace_path)
            verify_dump_diff = await workspace_diff(
                self._workspace,
                pre_verify_dump_snapshot,
                max_patch_chars=MAX_DIFF_PATCH_CHARS,
            )
        except WorkspaceError as exc:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason=f"post-load form dump attestation failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )
        if verify_dump_diff.stats or hashlib.sha256(redumped).hexdigest() != receipt.after_sha256:
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="post-load dump does not reproduce the exact edited managed-form bytes",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )

        attestation = await self._form_tools.attest_bound_input_field(request, controls)
        working, attestation_evidence = _record_form_result(
            working,
            attestation,
            attempt_id=attempt_id,
            operation_id=f"{attempt_id}:8:attest_bound_input_field",
            now=now,
        )
        if not attestation.succeeded:
            return await _finish_form_failure(
                self._workspace,
                working,
                attestation,
                attempt_id=attempt_id,
                now=now,
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                evidence_ids=attestation_evidence,
            )
        proof = attestation.attestation
        assert proof is not None
        if (
            proof.target != request.target
            or proof.form_name != request.form_name
            or proof.control_name != request.control_name
            or proof.data_path != request.data_path
            or proof.group_name != request.group_name
            or proof.source_path != form_workspace_path
            or proof.source_sha256 != receipt.after_sha256
            or proof.tool_attestation != receipt.provenance.attestation_id
        ):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="form attestation does not prove the exact loaded semantic edit",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
                blocker_evidence=attestation_evidence,
            )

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
                reason=f"final form diff failed: {exc}",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )
        if tuple(item.path for item in final_diff.stats) != (form_diff_path,):
            return await finish_failure(
                self._workspace,
                working,
                attempt_id=attempt_id,
                now=now,
                reason="final workspace contains mutations outside the managed Form.xml",
                task_baseline=task_baseline,
                attempt_snapshot=attempt_snapshot,
                mutations=(mutation,),
                rollback=False,
                blocked=True,
            )
        working = record_diff_evidence(
            working,
            attempt_id=attempt_id,
            diff=final_diff,
            now=now,
        )
        current_attempt = working.current_attempt
        assert current_attempt is not None
        working = working.finish_attempt(
            attempt_id=attempt_id,
            finished_at=now,
            status=AttemptStatus.SUCCEEDED,
            changed_resources=(form_diff_path.value,),
            tool_outcomes=current_attempt.tool_outcomes,
            diff_evidence_ids=current_attempt.diff_evidence_ids,
        )
        working = working.transition(TaskStatus.VERIFYING, updated_at=now)
        return ExecutionResult(
            ExecutionDecision.SUCCEEDED,
            working,
            attempt_id,
            (
                "semantic managed-form edit loaded, synchronized database configuration, "
                "passed Designer, and was re-attested"
            ),
            task_baseline,
            attempt_snapshot,
            final_diff,
            (mutation,),
            False,
        )


def _validate_preflight(
    state: TaskState,
    plan: Plan,
    form_tools: FormTools,
    tools: OneCTools,
) -> FormPlanIntent:
    if state.status is not TaskStatus.EXECUTING:
        raise ExecutorValidationError("form attempt requires executing TaskState")
    validate_plan_identity(state, plan)
    manifest = tools.capabilities()
    effects = {item.name: item.mutation_effect for item in manifest.capabilities}
    validate_plan_semantics(plan, effects)
    intent = validate_form_plan(plan)
    if intent is None:
        raise ExecutorValidationError("form executor requires a semantic form plan")
    for step in plan.implementation_steps:
        if step.kind is PlanStepKind.DISCOVERY:
            raise ExecutorValidationError("form executor cannot run unresolved discovery steps")
    missing = missing_capabilities(plan, manifest)
    if missing:
        raise ExecutorValidationError(
            "required semantic capabilities are unavailable: " + "; ".join(missing)
        )
    form_manifest = form_tools.capabilities()
    required_form_operations = (
        FormOperationName.ANALYZE_FORM,
        intent.request.edit_operation,
        FormOperationName.ATTEST_BOUND_INPUT_FIELD,
    )
    for operation in required_form_operations:
        capability = form_manifest.get(operation)
        if capability is None or not capability.available:
            reason = (
                "not declared"
                if capability is None
                else capability.unavailable_reason or "unavailable"
            )
            raise ExecutorValidationError(
                f"form operation {operation.value!r} is unavailable: {reason}"
            )
        if intent.request.target.object_type not in capability.supported_object_types:
            raise ExecutorValidationError(
                f"form operation {operation.value!r} does not support "
                f"{intent.request.target.object_type}"
            )
    return intent


def _record_form_result(
    state: TaskState,
    result: FormResult,
    *,
    attempt_id: str,
    operation_id: str,
    now: str,
) -> tuple[TaskState, tuple[str, ...]]:
    summary = f"status={result.status.value}; operation={result.operation.value}"
    artifact_ref: str | None = None
    if isinstance(result, FormAnalysisResult) and result.analysis is not None:
        summary += (
            f"; source={result.analysis.source_path.value}; "
            f"sha256={result.analysis.source_sha256}; controls={len(result.analysis.controls)}"
        )
        artifact_ref = f"workspace-path:{result.analysis.source_path.value}"
    elif isinstance(result, FormEditResult) and result.receipt is not None:
        summary += (
            f"; source={result.receipt.source_path.value}; "
            f"before={result.receipt.before_sha256}; after={result.receipt.after_sha256}; "
            f"control={result.receipt.control_name}; data_path={result.receipt.data_path}; "
            f"group={result.receipt.group_name}; "
            f"tool={result.receipt.provenance.attestation_id}"
        )
        artifact_ref = f"workspace-path:{result.receipt.source_path.value}"
    elif isinstance(result, FormAttestationResult) and result.attestation is not None:
        summary += (
            f"; source={result.attestation.source_path.value}; "
            f"sha256={result.attestation.source_sha256}; "
            f"control={result.attestation.control_name}; "
            f"data_path={result.attestation.data_path}; "
            f"group={result.attestation.group_name}; "
            f"tool={result.attestation.tool_attestation}"
        )
        artifact_ref = f"workspace-path:{result.attestation.source_path.value}"
    if result.failure is not None:
        summary += (
            f"; failure={result.failure.kind.value}; "
            f"mutation_state={result.failure.mutation_state.value}; "
            f"message={result.failure.message}"
        )
    if result.diagnostics:
        summary += "; diagnostics=" + " | ".join(
            f"{item.code}: {item.message}" for item in result.diagnostics[:4]
        )
    evidence_id = f"{attempt_id}:{operation_id}:form"
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.IMPLEMENTATION,
        source=f"FormTools.{result.operation.value}",
        recorded_at=now,
        summary=summary[:MAX_EVIDENCE_SUMMARY_CHARS],
        artifact_ref=artifact_ref,
        attempt_id=attempt_id,
        operation_id=operation_id,
    )
    return state.add_evidence(evidence, updated_at=now), (evidence_id,)


async def _finish_form_failure(
    workspace: Workspace,
    state: TaskState,
    result: FormResult,
    *,
    attempt_id: str,
    now: str,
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
    unknown = result.status is OperationStatus.UNKNOWN or (
        failure is not None and failure.mutation_state is ToolMutationState.UNKNOWN
    )
    cancelled = result.status is OperationStatus.CANCELLED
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
        blocked=unknown,
        cancelled=cancelled,
        unknown=unknown,
        blocker_evidence=evidence_ids,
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


__all__ = ["FormExecutor"]
