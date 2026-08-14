from __future__ import annotations

from ._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerValidationError,
)
from .state import VerificationKind

_BROAD_REFERENCES = frozenset(
    {
        "*",
        "configuration",
        "configuration.xml",
        "full configuration",
        "вся конфигурация",
    }
)
_BEHAVIOR_MARKERS = (
    "behavior",
    "behaviour",
    "user-visible",
    "when ",
    "повед",
    "пользователь",
    "форма",
    "при ",
)
_NATIVE_TOOL_MARKERS = (
    "call_tool",
    "mcp.",
    "mcp_",
    "1c_mcp",
    "provider sdk",
)


def validate_plan_semantics(plan: Plan) -> None:
    _validate_scope(plan)
    _validate_verification(plan)
    _validate_no_native_tool_names(plan)


def _validate_scope(plan: Plan) -> None:
    mutating = tuple(item for item in plan.resources if item.mutating)
    if not mutating:
        raise PlannerValidationError(
            "executable plan requires at least one mutating resource"
        )
    if (
        any(_is_broad(item.reference) for item in mutating)
        and not plan.broad_change_justification
    ):
        raise PlannerValidationError(
            "broad/full configuration change requires explicit "
            "evidence-based justification"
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
            "unknown mutating resource classification requires an "
            "explicit discovery step"
        )
    if (
        expected is PlanChangeClass.CODE_ONLY
        and plan.expected_mutation
        is not ExpectedMutationClass.SOURCE_EDIT
    ):
        raise PlannerValidationError(
            "code-only plan must use source-edit mutation class"
        )
    if (
        expected
        in {
            PlanChangeClass.METADATA,
            PlanChangeClass.FORM,
            PlanChangeClass.MIXED,
        }
        and plan.expected_mutation
        is ExpectedMutationClass.SOURCE_EDIT
    ):
        raise PlannerValidationError(
            "metadata/form plan cannot be source-edit-only"
        )


def _validate_verification(plan: Plan) -> None:
    by_criterion: dict[str, set[VerificationKind]] = {}
    for step in plan.verification_steps:
        for criterion_id in step.criterion_ids:
            by_criterion.setdefault(criterion_id, set()).add(step.kind)
    for criterion in plan.acceptance_criteria:
        if criterion.verification_kind not in by_criterion.get(
            criterion.criterion_id, set()
        ):
            raise PlannerValidationError(
                f"criterion {criterion.criterion_id!r} lacks matching "
                "verification"
            )

    kinds = {item.kind for item in plan.verification_steps}
    if (
        plan.change_class
        in {
            PlanChangeClass.METADATA,
            PlanChangeClass.FORM,
            PlanChangeClass.MIXED,
        }
        and VerificationKind.DESIGNER not in kinds
    ):
        raise PlannerValidationError(
            "metadata/form change requires Designer verification"
        )
    if (
        plan.change_class
        in {PlanChangeClass.FORM, PlanChangeClass.MIXED}
        and VerificationKind.ENTERPRISE not in kinds
    ):
        raise PlannerValidationError(
            "form/mixed change requires Enterprise verification"
        )
    if (
        plan.change_class is PlanChangeClass.CODE_ONLY
        and _goal_is_behavioral(plan.task_goal)
        and VerificationKind.ENTERPRISE not in kinds
    ):
        raise PlannerValidationError(
            "behavioral code change requires Enterprise verification"
        )


def _validate_no_native_tool_names(plan: Plan) -> None:
    values = [
        plan.rationale,
        *plan.preconditions,
        *plan.risks,
        *plan.unknowns,
    ]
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
    reference = resource.reference.casefold()
    if (
        "/forms/" in reference
        or ".form." in reference
        or ".commonform." in reference
    ):
        return PlanChangeClass.FORM
    if reference.endswith(".bsl"):
        return PlanChangeClass.CODE_ONLY
    if (
        resource.kind is PlannedResourceKind.CONFIGURATION_TARGET
        or reference.endswith(".xml")
    ):
        return PlanChangeClass.METADATA
    return PlanChangeClass.UNKNOWN


def _is_broad(reference: str) -> bool:
    lowered = reference.strip().casefold()
    return (
        lowered in _BROAD_REFERENCES
        or "full configuration" in lowered
        or "вся конфигурация" in lowered
    )


def _goal_is_behavioral(goal: str) -> bool:
    lowered = goal.casefold()
    return any(marker in lowered for marker in _BEHAVIOR_MARKERS)
