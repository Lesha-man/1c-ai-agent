from __future__ import annotations

from typing import Any

from tools.onec import (
    CapabilityManifest,
    CapabilityName,
    OperationResult,
    OperationScope,
    ResourceRef,
    SourcePath,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import WorkspaceDiff

from ._executor_types import ExecutorValidationError, SourceEdit
from ._planner_identity import canonical_plan_digest
from ._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResourceKind,
    PlanStepKind,
)
from ._planner_validate import validate_plan_semantics
from .discovery import resolve_source_resource
from .state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind

_SUPPORTED_IMPLEMENTATION_CAPABILITIES = frozenset(
    {CapabilityName.WRITE_TEXT, CapabilityName.LOAD_CHANGES}
)
_SUPPORTED_VERIFICATION_CAPABILITIES = frozenset(
    {
        None,
        CapabilityName.READ_TEXT,
        CapabilityName.CHECK_CONFIGURATION,
        CapabilityName.RUN_TEST,
    }
)
_PLAN_DIGEST_SOURCE = "planner.plan-digest"
_MAX_UNAVAILABLE_REASON_CHARS = 512


def validate_plan_identity(state: TaskState, plan: Plan) -> None:
    if not state.plan_revisions:
        raise ExecutorValidationError("executor requires a durable current plan revision")
    current_plan = state.plan_revisions[-1]
    if (
        plan.task_id != state.task_id
        or plan.task_goal != state.goal
        or plan.revision != current_plan.revision
        or plan.plan_id != current_plan.plan_id
    ):
        raise ExecutorValidationError("executor plan is not the current TaskState plan")
    if tuple(_criterion_contract(item) for item in plan.acceptance_criteria) != tuple(
        _criterion_contract(item) for item in state.acceptance_criteria
    ):
        raise ExecutorValidationError(
            "executor plan criteria contracts do not match current TaskState criteria"
        )

    revision_ids = set(current_plan.evidence_ids)
    digest_items = tuple(
        item
        for item in state.evidence
        if item.evidence_id in revision_ids and item.source == _PLAN_DIGEST_SOURCE
    )
    if len(digest_items) != 1:
        raise ExecutorValidationError(
            "current durable plan revision lacks one canonical executable-plan digest"
        )
    digest = canonical_plan_digest(plan)
    expected_id = f"{plan.plan_id}:canonical-digest"
    expected_ref = f"plan-digest:sha256:{digest}"
    expected_summary = f"canonical executable plan sha256={digest}"
    item = digest_items[0]
    if (
        item.evidence_id != expected_id
        or item.artifact_ref != expected_ref
        or item.summary != expected_summary
    ):
        raise ExecutorValidationError(
            "supplied executable plan does not match the durable plan revision digest"
        )


def _criterion_contract(
    criterion: AcceptanceCriterion,
) -> tuple[str, int, str, VerificationKind, bool]:
    return (
        criterion.criterion_id,
        criterion.revision,
        criterion.requirement,
        criterion.verification_kind,
        criterion.required,
    )


def validate_preflight(
    state: TaskState,
    plan: Plan,
    edits: tuple[SourceEdit, ...],
    manifest: CapabilityManifest,
) -> tuple[tuple[SourcePath, ...], OperationScope]:
    if state.status is not TaskStatus.EXECUTING:
        raise ExecutorValidationError("code-only attempt requires executing TaskState")
    validate_plan_identity(state, plan)
    if plan.change_class is not PlanChangeClass.CODE_ONLY:
        raise ExecutorValidationError("code-only executor supports only code-only plans")
    if plan.expected_mutation is not ExpectedMutationClass.SOURCE_EDIT:
        raise ExecutorValidationError("code-only executor supports only source-edit mutation plans")

    effects = {item.name: item.mutation_effect for item in manifest.capabilities}
    validate_plan_semantics(plan, effects)

    for step in plan.implementation_steps:
        if step.kind is PlanStepKind.DISCOVERY:
            raise ExecutorValidationError("executor cannot run unresolved discovery plan steps")
        unsupported = set(step.capabilities) - _SUPPORTED_IMPLEMENTATION_CAPABILITIES
        if unsupported:
            raise ExecutorValidationError(
                "code-only executor does not support implementation capabilities: "
                + ", ".join(sorted(item.value for item in unsupported))
            )
    for verification in plan.verification_steps:
        if verification.capability not in _SUPPORTED_VERIFICATION_CAPABILITIES:
            value = "none" if verification.capability is None else verification.capability.value
            raise ExecutorValidationError(
                f"code-only executor cannot defer verification capability: {value}"
            )
    if CapabilityName.UPDATE_DATABASE in plan.required_capabilities:
        raise ExecutorValidationError("code-only executor must not run update_database")

    write_resource_ids = {
        resource_id
        for step in plan.implementation_steps
        if CapabilityName.WRITE_TEXT in step.capabilities
        for resource_id in step.resource_ids
    }
    write_occurrences = [
        resource_id
        for step in plan.implementation_steps
        if CapabilityName.WRITE_TEXT in step.capabilities
        for resource_id in step.resource_ids
    ]
    load_steps = [
        step
        for step in plan.implementation_steps
        if CapabilityName.LOAD_CHANGES in step.capabilities
    ]
    if len(load_steps) != 1:
        raise ExecutorValidationError("code-only executor requires exactly one partial load step")
    load_seen = False
    for step in plan.implementation_steps:
        for capability in step.capabilities:
            if capability is CapabilityName.LOAD_CHANGES:
                load_seen = True
            elif capability is CapabilityName.WRITE_TEXT and load_seen:
                raise ExecutorValidationError(
                    "all planned source writes must precede the partial load/review boundary"
                )
    mutating = tuple(item for item in plan.resources if item.mutating)
    if not mutating or any(item.kind is not PlannedResourceKind.SOURCE_PATH for item in mutating):
        raise ExecutorValidationError("code-only executor requires mutating source-path resources")
    source_paths = tuple(SourcePath(item.reference) for item in mutating)
    if len(source_paths) != len(set(source_paths)):
        raise ExecutorValidationError("plan contains duplicate mutating source references")
    if any(not path.value.casefold().endswith(".bsl") for path in source_paths):
        raise ExecutorValidationError("code-only executor supports BSL sources only")
    mutating_ids = {item.resource_id for item in mutating}
    if mutating_ids != write_resource_ids or len(write_occurrences) != len(mutating_ids):
        raise ExecutorValidationError(
            "every mutating source resource requires exactly one planned write"
        )
    if set(load_steps[0].resource_ids) != mutating_ids:
        raise ExecutorValidationError(
            "partial load step must exactly cover the planned source resources"
        )
    edit_paths = tuple(item.path for item in edits)
    if not edit_paths:
        raise ExecutorValidationError("code-only attempt requires at least one source edit")
    if len(edit_paths) != len(set(edit_paths)):
        raise ExecutorValidationError("source edits contain duplicate paths")
    planned_paths = set(source_paths)
    edited_paths = set(edit_paths)
    if not state.attempts:
        if edited_paths != planned_paths:
            raise ExecutorValidationError(
                "first-attempt source edits must exactly match plan-authorized mutating paths"
            )
    elif not edited_paths.issubset(planned_paths):
        raise ExecutorValidationError(
            "retry source edits must stay within plan-authorized mutating paths"
        )
    runtime_paths = tuple(path for path in source_paths if path in edited_paths)

    targets = []
    for path in runtime_paths:
        layer, target = resolve_source_resource(path)
        if layer != "main":
            raise ExecutorValidationError(
                "code-only executor does not support extension source edits"
            )
        if target is None:
            raise ExecutorValidationError(f"cannot derive metadata load scope for {path.value}")
        targets.append(target)
    load_resources = tuple(dict.fromkeys(ResourceRef.from_target(target) for target in targets))
    return runtime_paths, OperationScope.partial(load_resources)


def missing_capabilities(plan: Plan, manifest: CapabilityManifest) -> tuple[str, ...]:
    missing: list[str] = []
    for name in plan.required_capabilities:
        item = manifest.get(name)
        if item is None:
            missing.append(f"{name.value}: not declared")
            continue
        if not item.available:
            reason = (item.unavailable_reason or "unavailable")[:_MAX_UNAVAILABLE_REASON_CHARS]
            missing.append(f"{name.value}: {reason}")
            continue
        if name is CapabilityName.LOAD_CHANGES and not item.supports_partial:
            missing.append(f"{name.value}(partial): partial scope unsupported")
    return tuple(sorted(missing))


def resource_reference(plan: Plan, resource_id: str) -> str:
    for resource in plan.resources:
        if resource.resource_id == resource_id:
            return resource.reference
    raise ExecutorValidationError(f"plan step references unknown resource: {resource_id}")


def result_scope_safety(
    result: OperationResult[Any],
    expected_scope: OperationScope,
    *,
    expected_operation: CapabilityName,
    require_affected_on_mutation: bool = True,
) -> str | None:
    if result.operation is not expected_operation:
        return (
            f"tool returned operation {result.operation.value!r} for invoked capability "
            f"{expected_operation.value!r}"
        )
    if result.scope != expected_scope:
        return (
            f"tool returned {result.scope.kind.value} scope that differs from the requested "
            f"{expected_scope.kind.value} scope"
        )
    authorized = set(expected_scope.resources)
    actual = set(result.affected_resources)
    unexpected = tuple(item for item in result.affected_resources if item not in authorized)
    if unexpected:
        return "tool reported mutations outside the authorized scope: " + ", ".join(
            f"{item.kind.value}:{item.identifier}" for item in unexpected
        )
    known_mutated_failure = (
        result.failure is not None and result.failure.mutation_state is ToolMutationState.MUTATED
    )
    if (
        require_affected_on_mutation
        and (result.succeeded or known_mutated_failure)
        and actual != authorized
    ):
        return "mutating tool did not report the exact authorized affected resources"
    return None


def unexpected_diff_paths(
    diff: WorkspaceDiff,
    authorized: tuple[SourcePath, ...],
) -> tuple[str, ...]:
    allowed = {item.value for item in authorized}
    return tuple(item.path.value for item in diff.stats if item.path.value not in allowed)
