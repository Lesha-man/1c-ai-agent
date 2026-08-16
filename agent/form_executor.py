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
    FormTools,
    form_source_path,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace

from ._executor_types import ExecutionResult
from ._executor_validate import result_scope_safety
from ._form_executor_core import FormExecutor as _CoreFormExecutor
from ._planner_types import Plan, PlanChangeClass
from .form_intent import validate_form_plan
from .state import TaskState


class _ObservedFormTools:
    """Retain structured semantic failure classification for orchestrator retry gates."""

    def __init__(self, tools: FormTools) -> None:
        self._tools = tools
        self.last_failure: FormFailure | None = None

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

    def __init__(self, form_tools: FormTools, tools: OneCTools, workspace: Workspace) -> None:
        self._form_tools = form_tools
        self._tools = tools
        self._workspace = workspace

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
        ).execute(
            state,
            plan,
            attempt_id=attempt_id,
            now=now,
            controls=controls,
        )
        if observed.last_failure is not None:
            return replace(result, retryability=observed.last_failure.retryability)
        return result


__all__ = ["FormExecutor"]
