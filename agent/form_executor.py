from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import cast

from tools.forms import (
    AddBoundInputFieldRequest,
    FormAnalysisResult,
    FormAttestationResult,
    FormCapabilityManifest,
    FormEditResult,
    FormFailure,
    FormFailureKind,
    FormTools,
    form_source_path,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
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
from tools.workspace import Workspace

from ._executor_ops import BeforeLoadReview
from ._executor_types import ExecutionResult
from ._executor_validate import result_scope_safety
from ._form_executor_core import FormExecutor as _CoreFormExecutor
from ._planner_types import Plan, PlanChangeClass
from .form_intent import validate_form_plan
from .state import (
    MutationState,
    TaskState,
    ToolOutcome,
    ToolOutcomeStatus,
)


class _ObservedFormTools:
    """Retain structured semantic result classification for retry/recovery gates."""

    def __init__(self, tools: FormTools) -> None:
        self._tools = tools
        self.last_failure: FormFailure | None = None
        self.last_edit_result: FormEditResult | None = None

    def capabilities(self) -> FormCapabilityManifest:
        return self._tools.capabilities()

    async def analyze_form(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAnalysisResult:
        result = await self._tools.analyze_form(request, controls)
        self.last_failure = result.failure
        return result

    async def add_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult:
        result = await self._tools.add_bound_input_field(request, controls)
        self.last_edit_result = result
        self.last_failure = result.failure
        return result

    async def add_bound_input_group(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormEditResult:
        result = await self._tools.add_bound_input_group(request, controls)
        self.last_edit_result = result
        self.last_failure = result.failure
        return result

    async def attest_bound_input_field(
        self,
        request: AddBoundInputFieldRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> FormAttestationResult:
        result = await self._tools.attest_bound_input_field(request, controls)
        self.last_failure = result.failure
        return result


class _FormScopedTools:
    """Translate one semantic form edit to the smallest native metadata scope."""

    def __init__(
        self,
        tools: OneCTools,
        request: AddBoundInputFieldRequest,
    ) -> None:
        self._tools = tools
        self._parent = request.target
        self._form = ConfigurationTarget(
            request.target.object_type,
            request.target.name,
            ("Form", request.form_name),
        )
        self._parent_scope = OperationScope.partial((ResourceRef.from_target(self._parent),))
        self._form_scope = OperationScope.partial((ResourceRef.from_target(self._form),))
        self._form_path = SourcePath(form_source_path(request.target, request.form_name).value)
        self._native_child_scope = False

    def capabilities(self) -> CapabilityManifest:
        return self._tools.capabilities()

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        parent = await self._tools.dump_objects(targets, scope, controls)
        if (
            tuple(targets) != (self._parent,)
            or scope != self._parent_scope
            or not parent.succeeded
            or self._form_path in tuple(parent.value or ())
        ):
            return parent

        child = await self._tools.dump_objects((self._form,), self._form_scope, controls)
        child_safety = result_scope_safety(
            child,
            self._form_scope,
            expected_operation=CapabilityName.DUMP_OBJECTS,
        )
        if child_safety is not None:
            return child
        if child.succeeded:
            self._native_child_scope = True
        evidence = (*parent.evidence, *child.evidence)
        diagnostics = (*parent.diagnostics, *child.diagnostics)
        duration = parent.duration_seconds + child.duration_seconds
        if not child.succeeded:
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                child.status,
                duration,
                self._parent_scope,
                affected_resources=(
                    self._parent_scope.resources if child.affected_resources else ()
                ),
                evidence=evidence,
                diagnostics=diagnostics,
                failure=child.failure,
            )

        value = tuple(dict.fromkeys((*tuple(parent.value or ()), *tuple(child.value or ()))))
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            child.status,
            duration,
            self._parent_scope,
            value=value,
            affected_resources=self._parent_scope.resources,
            evidence=evidence,
            diagnostics=diagnostics,
        )

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if (
            not self._native_child_scope
            or tuple(paths) != (self._form_path,)
            or scope != self._parent_scope
        ):
            return await self._tools.load_changes(paths, scope, controls)

        native = await self._tools.load_changes(paths, self._form_scope, controls)
        native_safety = result_scope_safety(
            native,
            self._form_scope,
            expected_operation=CapabilityName.LOAD_CHANGES,
        )
        if native_safety is not None:
            return native
        return OperationResult(
            CapabilityName.LOAD_CHANGES,
            native.status,
            native.duration_seconds,
            self._parent_scope,
            affected_resources=(self._parent_scope.resources if native.affected_resources else ()),
            evidence=native.evidence,
            diagnostics=native.diagnostics,
            failure=native.failure,
        )

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._tools.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._tools.update_database(controls)


class FormExecutor:
    """Semantic form executor with exact native Form child dump/load translation."""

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
        if plan.change_class is not PlanChangeClass.FORM:
            return await _CoreFormExecutor(
                self._form_tools,
                self._tools,
                self._workspace,
                before_load_review=self._before_load_review,
            ).execute(
                state,
                plan,
                attempt_id=attempt_id,
                now=now,
                controls=controls,
            )

        intent = validate_form_plan(plan)
        if intent is None:
            return await _CoreFormExecutor(
                self._form_tools,
                self._tools,
                self._workspace,
                before_load_review=self._before_load_review,
            ).execute(
                state,
                plan,
                attempt_id=attempt_id,
                now=now,
                controls=controls,
            )
        observed = _ObservedFormTools(self._form_tools)
        scoped = cast(OneCTools, _FormScopedTools(self._tools, intent.request))
        result = await _CoreFormExecutor(
            cast(FormTools, observed),
            scoped,
            self._workspace,
            before_load_review=self._before_load_review,
        ).execute(
            state,
            plan,
            attempt_id=attempt_id,
            now=now,
            controls=controls,
        )
        if observed.last_edit_result is not None:
            result = _persist_form_edit_outcome(
                result,
                observed.last_edit_result,
                attempt_id=attempt_id,
                now=now,
            )
        if observed.last_failure is not None:
            return replace(result, retryability=observed.last_failure.retryability)
        return result


def _persist_form_edit_outcome(
    execution: ExecutionResult,
    edit: FormEditResult,
    *,
    attempt_id: str,
    now: str,
) -> ExecutionResult:
    """Attach the semantic form mutation outcome to the finished attempt durably."""

    if not execution.state.attempts or execution.state.attempts[-1].attempt_id != attempt_id:
        return execution
    operation_id = f"{attempt_id}:3:{edit.operation.value}"
    attempt = execution.state.attempts[-1]
    if any(item.operation_id == operation_id for item in attempt.tool_outcomes):
        return execution
    evidence_ids = tuple(
        item.evidence_id
        for item in execution.state.evidence
        if item.attempt_id == attempt_id and item.operation_id == operation_id
    )
    failure = edit.failure
    outcome = ToolOutcome.bounded(
        operation_id=operation_id,
        capability=CapabilityName.WRITE_TEXT,
        status=_form_outcome_status(edit.status),
        mutation_state=_form_mutation_state(edit),
        recorded_at=now,
        evidence_ids=evidence_ids,
        failure_kind=_form_failure_kind(edit),
        retryability=None if failure is None else failure.retryability,
        diagnostic=None if failure is None else failure.message,
    )
    updated_attempt = replace(
        attempt,
        tool_outcomes=(*attempt.tool_outcomes, outcome),
    )
    updated_state = replace(
        execution.state,
        attempts=(*execution.state.attempts[:-1], updated_attempt),
    )
    return replace(execution, state=updated_state)


def _form_outcome_status(status: OperationStatus) -> ToolOutcomeStatus:
    return {
        OperationStatus.SUCCEEDED: ToolOutcomeStatus.SUCCEEDED,
        OperationStatus.FAILED: ToolOutcomeStatus.FAILED,
        OperationStatus.UNAVAILABLE: ToolOutcomeStatus.UNAVAILABLE,
        OperationStatus.CANCELLED: ToolOutcomeStatus.CANCELLED,
        OperationStatus.UNKNOWN: ToolOutcomeStatus.UNKNOWN,
    }[status]


def _form_mutation_state(result: FormEditResult) -> MutationState:
    if result.succeeded:
        return MutationState.KNOWN_SUCCEEDED
    failure = result.failure
    assert failure is not None
    if failure.mutation_state is ToolMutationState.UNKNOWN:
        return MutationState.UNKNOWN
    if failure.mutation_state is ToolMutationState.MUTATED:
        return MutationState.KNOWN_SUCCEEDED
    if failure.kind in {
        FormFailureKind.INVALID_REQUEST,
        FormFailureKind.TARGET_NOT_FOUND,
        FormFailureKind.METADATA_BINDING_MISSING,
        FormFailureKind.METADATA_BINDING_AMBIGUOUS,
        FormFailureKind.DUPLICATE_CONTROL,
        FormFailureKind.UNSUPPORTED_LAYOUT,
        FormFailureKind.SOURCE_VALIDATION,
        FormFailureKind.ANALYSIS_FAILED,
        FormFailureKind.EDITOR_STARTUP,
        FormFailureKind.CANCELLED,
    }:
        return MutationState.NOT_RUN
    return MutationState.KNOWN_FAILED


def _form_failure_kind(result: FormEditResult) -> FailureKind | None:
    failure = result.failure
    if failure is None:
        return None
    if result.status is OperationStatus.UNAVAILABLE:
        return FailureKind.CAPABILITY_UNAVAILABLE
    if failure.kind is FormFailureKind.UNKNOWN_STATE:
        return FailureKind.UNKNOWN_STATE
    if failure.kind is FormFailureKind.TIMEOUT:
        return FailureKind.TIMEOUT
    if failure.kind is FormFailureKind.CANCELLED:
        return FailureKind.CANCELLED
    if failure.mutation_state is ToolMutationState.MUTATED:
        return FailureKind.INTERNAL
    if failure.kind in {
        FormFailureKind.INVALID_REQUEST,
        FormFailureKind.TARGET_NOT_FOUND,
        FormFailureKind.METADATA_BINDING_MISSING,
        FormFailureKind.METADATA_BINDING_AMBIGUOUS,
        FormFailureKind.DUPLICATE_CONTROL,
        FormFailureKind.UNSUPPORTED_LAYOUT,
    }:
        return FailureKind.INVALID_INPUT
    if failure.kind is FormFailureKind.SOURCE_VALIDATION:
        return FailureKind.SOURCE_VALIDATION
    if failure.kind is FormFailureKind.EDITOR_STARTUP:
        return FailureKind.TOOL_STARTUP
    return FailureKind.INTERNAL


__all__ = ["FormExecutor"]
