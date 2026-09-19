from __future__ import annotations

from collections.abc import Mapping

from tools.onec import CapabilityName, MutationEffect

from ._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerValidationError,
    PlanStepKind,
)
from .state import VerificationKind

_BROAD_REFERENCES = frozenset(
    {
        "*",
        "configuration",
        "configuration.xml",
        "configuration.configuration",
        "full configuration",
        "вся конфигурация",
    }
)
_EXPLICIT_STATIC_TASK_MARKERS = (
    "comment only",
    "comments only",
    "format only",
    "formatting only",
    "whitespace only",
    "documentation only",
    "docstring only",
    "lint only",
    "lint-only",
    "static analysis only",
    "source only",
    "source-only",
    "только комментар",
    "только формат",
    "только пробел",
    "только документац",
    "только статическ",
    "только исходн",
)
_NATIVE_TOOL_MARKERS = (
    "call_tool",
    "mcp.",
    "mcp_",
    "1c_mcp",
    "provider sdk",
    "files_search",
    "files_read",
    "load_objects",
)
_PLATFORM_VERIFICATION_KINDS = frozenset(
    {
        VerificationKind.DESIGNER,
        VerificationKind.DATABASE,
        VerificationKind.ENTERPRISE,
    }
)
_STATIC_VERIFICATION_CAPABILITIES = frozenset(
    {
        None,
        CapabilityName.READ_TEXT,
        CapabilityName.CHECK_CONFIGURATION,
    }
)
_PLANNING_FOLLOW_UP_ONLY_CAPABILITIES = frozenset(
    {
        CapabilityName.READ_ONLY_QUERY,
        CapabilityName.READ_EVENT_LOG,
    }
)
_RESOURCE_CAPABILITY_KINDS: dict[CapabilityName, frozenset[PlannedResourceKind]] = {
    CapabilityName.READ_TEXT: frozenset({PlannedResourceKind.SOURCE_PATH}),
    CapabilityName.WRITE_TEXT: frozenset({PlannedResourceKind.SOURCE_PATH}),
    CapabilityName.LOAD_CHANGES: frozenset(
        {
            PlannedResourceKind.SOURCE_PATH,
            PlannedResourceKind.CONFIGURATION_TARGET,
        }
    ),
    CapabilityName.DUMP_OBJECTS: frozenset({PlannedResourceKind.CONFIGURATION_TARGET}),
}


def validate_plan_semantics(
    plan: Plan,
    capability_effects: Mapping[CapabilityName, MutationEffect],
    *,
    allow_required_source_static: bool = True,
) -> None:
    _validate_scope(plan)
    _validate_step_effects(plan, capability_effects)
    _validate_planning_follow_up_only_capabilities(plan)
    _validate_resource_capability_kinds(plan)
    _validate_verification(
        plan,
        allow_required_source_static=allow_required_source_static,
    )
    _validate_source_edit_sequence(plan)
    _validate_no_native_tool_names(plan)


def _validate_scope(plan: Plan) -> None:
    mutating = tuple(item for item in plan.resources if item.mutating)
    if not mutating:
        raise PlannerValidationError("executable plan requires at least one mutating resource")
    if any(_is_broad(item.reference) for item in mutating) and not plan.broad_change_justification:
        raise PlannerValidationError(
            "broad/full configuration change requires explicit evidence-based justification"
        )

    observed = {_resource_class(item) for item in mutating}
    observed.discard(PlanChangeClass.UNKNOWN)
    if len(observed) > 1:
        expected = PlanChangeClass.MIXED
    elif observed:
        expected = next(iter(observed))
    else:
        expected = PlanChangeClass.UNKNOWN

    if plan.change_class is not expected:
        raise PlannerValidationError(
            f"change_class {plan.change_class.value!r} does not match "
            f"resource class {expected.value!r}"
        )
    if expected is PlanChangeClass.UNKNOWN and any(
        item.discovery_step_id is None for item in mutating
    ):
        raise PlannerValidationError(
            "unknown mutating resource classification requires an explicit discovery step"
        )
    if (
        expected is PlanChangeClass.CODE_ONLY
        and plan.expected_mutation is not ExpectedMutationClass.SOURCE_EDIT
    ):
        raise PlannerValidationError("code-only plan must use source-edit mutation class")
    if (
        expected
        in {
            PlanChangeClass.METADATA,
            PlanChangeClass.FORM,
            PlanChangeClass.MIXED,
        }
        and plan.expected_mutation is ExpectedMutationClass.SOURCE_EDIT
    ):
        raise PlannerValidationError("metadata/form plan cannot be source-edit-only")


def _validate_step_effects(
    plan: Plan,
    capability_effects: Mapping[CapabilityName, MutationEffect],
) -> None:
    for step in plan.implementation_steps:
        if step.kind is not PlanStepKind.IMPLEMENTATION:
            continue
        effects: list[MutationEffect] = []
        for capability in step.capabilities:
            effect = capability_effects.get(capability)
            if effect is None:
                raise PlannerValidationError(
                    f"plan capability {capability.value!r} has no runtime mutation-effect contract"
                )
            effects.append(effect)
        expected_mutates = any(effect is not MutationEffect.READ_ONLY for effect in effects)
        if step.mutates is not expected_mutates:
            raise PlannerValidationError(
                f"step {step.step_id!r} mutates flag contradicts semantic capability effects"
            )


def _validate_planning_follow_up_only_capabilities(plan: Plan) -> None:
    for step in plan.implementation_steps:
        planning_only = tuple(
            capability
            for capability in step.capabilities
            if capability in _PLANNING_FOLLOW_UP_ONLY_CAPABILITIES
        )
        if planning_only:
            values = ", ".join(item.value for item in planning_only)
            raise PlannerValidationError(
                "runtime diagnostics are planning follow-up evidence only and cannot appear "
                f"in executable implementation steps: {values}"
            )


def _validate_resource_capability_kinds(plan: Plan) -> None:
    resources = {item.resource_id: item for item in plan.resources}
    for step in plan.implementation_steps:
        for capability in step.capabilities:
            accepted_kinds = _RESOURCE_CAPABILITY_KINDS.get(capability)
            if accepted_kinds is None:
                continue
            for resource_id in step.resource_ids:
                resource = resources[resource_id]
                if resource.kind not in accepted_kinds:
                    raise PlannerValidationError(
                        f"step {step.step_id!r} capability {capability.value!r} "
                        f"does not accept resource kind {resource.kind.value!r}"
                    )


def _validate_verification(
    plan: Plan,
    *,
    allow_required_source_static: bool,
) -> None:
    criteria = {item.criterion_id: item for item in plan.acceptance_criteria}
    by_criterion: dict[str, set[VerificationKind]] = {}
    for step in plan.verification_steps:
        _validate_verification_capability(step.kind, step.capability)
        for criterion_id in step.criterion_ids:
            criterion = criteria[criterion_id]
            if criterion.verification_kind is not step.kind:
                raise PlannerValidationError(
                    f"verification {step.verification_id!r} kind does not match "
                    f"criterion {criterion_id!r} verification kind"
                )
            by_criterion.setdefault(criterion_id, set()).add(step.kind)

    for criterion in plan.acceptance_criteria:
        if criterion.verification_kind not in by_criterion.get(criterion.criterion_id, set()):
            raise PlannerValidationError(
                f"criterion {criterion.criterion_id!r} lacks matching verification"
            )

    required_kinds = {item.verification_kind for item in plan.acceptance_criteria if item.required}
    if (
        plan.change_class
        in {
            PlanChangeClass.METADATA,
            PlanChangeClass.FORM,
            PlanChangeClass.MIXED,
        }
        and VerificationKind.DESIGNER not in required_kinds
    ):
        raise PlannerValidationError(
            "metadata/form change requires a required Designer acceptance criterion"
        )
    if (
        plan.change_class in {PlanChangeClass.FORM, PlanChangeClass.MIXED}
        and VerificationKind.ENTERPRISE not in required_kinds
    ):
        raise PlannerValidationError(
            "form/mixed change requires a required Enterprise acceptance criterion"
        )
    if (
        plan.change_class is PlanChangeClass.CODE_ONLY
        and not _task_is_explicitly_static(plan.task_goal)
        and VerificationKind.ENTERPRISE not in required_kinds
    ):
        raise PlannerValidationError(
            "code change without explicit source-only intent requires "
            "a required Enterprise acceptance criterion"
        )
    if not allow_required_source_static and required_kinds.intersection(
        {VerificationKind.SOURCE, VerificationKind.STATIC}
    ):
        raise PlannerValidationError(
            "required source/static acceptance needs an application-owned deterministic "
            "assertion that the standard planner runtime does not provide"
        )


def _validate_verification_capability(
    kind: VerificationKind,
    capability: CapabilityName | None,
) -> None:
    required = {
        VerificationKind.DESIGNER: CapabilityName.CHECK_CONFIGURATION,
        VerificationKind.ENTERPRISE: CapabilityName.RUN_TEST,
        VerificationKind.DATABASE: CapabilityName.UPDATE_DATABASE,
    }.get(kind)
    if required is not None and capability is not required:
        raise PlannerValidationError(
            f"{kind.value} verification requires semantic capability {required.value}"
        )
    if (
        kind in {VerificationKind.SOURCE, VerificationKind.STATIC}
        and capability not in _STATIC_VERIFICATION_CAPABILITIES
    ):
        value = "none" if capability is None else capability.value
        raise PlannerValidationError(
            f"{kind.value} verification cannot use mutating or platform capability {value}"
        )


def _validate_source_edit_sequence(plan: Plan) -> None:
    if plan.expected_mutation is ExpectedMutationClass.SOURCE_EDIT:
        source_resources = {
            item.resource_id
            for item in plan.resources
            if item.mutating and item.kind is PlannedResourceKind.SOURCE_PATH
        }
        written_resources = {
            resource_id
            for step in plan.implementation_steps
            if CapabilityName.WRITE_TEXT in step.capabilities
            for resource_id in step.resource_ids
        }
        missing_writes = sorted(source_resources - written_resources)
        if missing_writes:
            raise PlannerValidationError(
                "source-edit plan requires write_text for every mutating source resource: "
                f"{missing_writes}"
            )

    if not any(item.kind in _PLATFORM_VERIFICATION_KINDS for item in plan.verification_steps):
        return
    steps = plan.implementation_steps
    for write_index, write_step in enumerate(steps):
        if CapabilityName.WRITE_TEXT not in write_step.capabilities:
            continue
        for resource_id in write_step.resource_ids:
            if any(
                index > write_index
                and CapabilityName.LOAD_CHANGES in step.capabilities
                and resource_id in step.resource_ids
                for index, step in enumerate(steps)
            ):
                continue
            raise PlannerValidationError(
                "platform verification after source edits requires each written resource "
                "to be loaded by a later load_changes implementation step"
            )


def _validate_no_native_tool_names(plan: Plan) -> None:
    values = [
        plan.rationale,
        *plan.preconditions,
        *plan.risks,
        *plan.unknowns,
        *(item.requirement for item in plan.acceptance_criteria),
    ]
    if plan.broad_change_justification is not None:
        values.append(plan.broad_change_justification)
    values.extend(item.reference for item in plan.resources)
    values.extend(item.justification for item in plan.resources)
    values.extend(item.summary for item in plan.implementation_steps)
    values.extend(item.summary for item in plan.verification_steps)
    for value in values:
        lowered = value.casefold()
        if any(marker in lowered for marker in _NATIVE_TOOL_MARKERS):
            raise PlannerValidationError(
                "plan references a native provider/MCP tool outside the "
                "semantic capability contract"
            )


def _resource_class(resource: PlannedResource) -> PlanChangeClass:
    reference = resource.reference.casefold().replace("\\", "/")
    if resource.kind is PlannedResourceKind.CONFIGURATION_TARGET:
        object_type = reference.split(".", 1)[0]
        if object_type in {"form", "forms", "commonform", "commonforms"}:
            return PlanChangeClass.FORM
    if (
        "/forms/" in f"/{reference}/"
        or "/commonforms/" in f"/{reference}/"
        or reference.endswith("/form.xml")
        or ".form." in reference
        or ".commonform." in reference
    ):
        return PlanChangeClass.FORM
    if reference.endswith(".bsl"):
        return PlanChangeClass.CODE_ONLY
    if resource.kind is PlannedResourceKind.CONFIGURATION_TARGET or reference.endswith(".xml"):
        return PlanChangeClass.METADATA
    return PlanChangeClass.UNKNOWN


def _is_broad(reference: str) -> bool:
    lowered = reference.strip().casefold().replace("\\", "/")
    normalized = lowered.strip("/")
    return (
        lowered in _BROAD_REFERENCES
        or normalized.endswith("/configuration.xml")
        or "full configuration" in lowered
        or "вся конфигурация" in lowered
    )


def _task_is_explicitly_static(goal: str) -> bool:
    lowered = goal.casefold()
    return any(marker in lowered for marker in _EXPLICIT_STATIC_TASK_MARKERS)
