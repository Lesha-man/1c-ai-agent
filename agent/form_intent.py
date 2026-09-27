from __future__ import annotations

from dataclasses import dataclass

from tools.forms import AddBoundInputFieldRequest
from tools.onec import CapabilityName, ConfigurationTarget

from ._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerValidationError,
    PlanStepKind,
)

_SUPPORTED_FORM_OBJECT_TYPES = frozenset({"Catalog", "Document"})
_FORM_MARKER = "Form"
_CONTROL_MARKER = "InputField"
_GROUP_MARKER = "Group"
_ATTRIBUTE_MARKER = "Attribute"


@dataclass(frozen=True, slots=True)
class FormPlanIntent:
    resource_id: str
    request: AddBoundInputFieldRequest
    evidence_reference: str

    @property
    def reference(self) -> str:
        return semantic_form_reference(self.request)


def semantic_form_reference(request: AddBoundInputFieldRequest) -> str:
    target = request.target
    if target.child_path:
        raise PlannerValidationError("form intent requires a top-level metadata object target")
    child_path = (
        (
            _FORM_MARKER,
            request.form_name,
            _CONTROL_MARKER,
            request.control_name,
            _ATTRIBUTE_MARKER,
            request.attribute_name,
        )
        if request.group_name is None
        else (
            _FORM_MARKER,
            request.form_name,
            _GROUP_MARKER,
            request.group_name,
            _CONTROL_MARKER,
            request.control_name,
            _ATTRIBUTE_MARKER,
            request.attribute_name,
        )
    )
    return ConfigurationTarget(target.object_type, target.name, child_path).reference


def parse_form_resource(resource: PlannedResource) -> FormPlanIntent:
    if resource.kind is not PlannedResourceKind.CONFIGURATION_TARGET:
        raise PlannerValidationError(
            "semantic form intent must use a configuration-target resource"
        )
    segments = resource.reference.split(".")
    group_name: str | None = None
    if len(segments) == 8:
        (
            object_type,
            object_name,
            form_marker,
            form_name,
            control_marker,
            control_name,
            attribute_marker,
            attribute_name,
        ) = segments
        markers_valid = (
            form_marker == _FORM_MARKER
            and control_marker == _CONTROL_MARKER
            and attribute_marker == _ATTRIBUTE_MARKER
        )
    elif len(segments) == 10:
        (
            object_type,
            object_name,
            form_marker,
            form_name,
            group_marker,
            group_name,
            control_marker,
            control_name,
            attribute_marker,
            attribute_name,
        ) = segments
        markers_valid = (
            form_marker == _FORM_MARKER
            and group_marker == _GROUP_MARKER
            and control_marker == _CONTROL_MARKER
            and attribute_marker == _ATTRIBUTE_MARKER
        )
    else:
        raise PlannerValidationError(
            "semantic form target must use either "
            "<type>.<object>.Form.<form>.InputField.<control>.Attribute.<attribute> "
            "or <type>.<object>.Form.<form>.Group.<group>.InputField.<control>."
            "Attribute.<attribute>"
        )
    if object_type not in _SUPPORTED_FORM_OBJECT_TYPES:
        raise PlannerValidationError(
            f"semantic form target object type {object_type!r} is unsupported"
        )
    if not markers_valid:
        raise PlannerValidationError(
            "semantic form target markers must be Form/InputField/Attribute "
            "or Form/Group/InputField/Attribute"
        )
    try:
        request = AddBoundInputFieldRequest(
            ConfigurationTarget(object_type, object_name),
            form_name,
            control_name,
            attribute_name,
            group_name=group_name,
        )
    except ValueError as exc:
        raise PlannerValidationError(f"invalid semantic form target: {exc}") from exc
    expected = semantic_form_reference(request)
    if expected != resource.reference:
        raise PlannerValidationError("semantic form target is not canonical")
    evidence_reference = ConfigurationTarget(
        object_type,
        object_name,
        (_FORM_MARKER, form_name),
    ).reference
    return FormPlanIntent(resource.resource_id, request, evidence_reference)


def form_evidence_reference(resource: PlannedResource) -> str | None:
    try:
        return parse_form_resource(resource).evidence_reference
    except PlannerValidationError:
        return None


def validate_form_plan(plan: Plan) -> FormPlanIntent | None:
    if plan.change_class is not PlanChangeClass.FORM:
        return None
    if plan.expected_mutation is not ExpectedMutationClass.CONFIGURATION_CHANGE:
        raise PlannerValidationError(
            "semantic form plan requires configuration-change mutation class"
        )
    mutating = tuple(item for item in plan.resources if item.mutating)
    if len(mutating) != 1:
        raise PlannerValidationError("semantic form plan requires exactly one mutating form target")
    intent = parse_form_resource(mutating[0])
    resource_id = intent.resource_id

    if any(CapabilityName.WRITE_TEXT in step.capabilities for step in plan.implementation_steps):
        raise PlannerValidationError(
            "semantic form plan cannot use generic write_text managed-form editing"
        )
    if CapabilityName.UPDATE_DATABASE in plan.required_capabilities:
        raise PlannerValidationError(
            "form-only plan cannot pre-authorize UpdateDBCfg; actual diff policy decides"
        )

    authoring = tuple(
        step
        for step in plan.implementation_steps
        if step.kind is PlanStepKind.IMPLEMENTATION
        and resource_id in step.resource_ids
        and CapabilityName.DUMP_OBJECTS in step.capabilities
        and CapabilityName.LOAD_CHANGES not in step.capabilities
    )
    if len(authoring) != 1:
        raise PlannerValidationError(
            "semantic form plan requires one exact dump-backed authoring step"
        )
    loading = tuple(
        step
        for step in plan.implementation_steps
        if step.kind is PlanStepKind.IMPLEMENTATION
        and resource_id in step.resource_ids
        and CapabilityName.LOAD_CHANGES in step.capabilities
        and CapabilityName.DUMP_OBJECTS not in step.capabilities
    )
    if len(loading) != 1:
        raise PlannerValidationError("semantic form plan requires one exact partial-load step")
    if authoring[0].step_id not in loading[0].depends_on:
        raise PlannerValidationError(
            "form partial-load step must depend on the dump-backed authoring step"
        )
    return intent


__all__ = [
    "FormPlanIntent",
    "form_evidence_reference",
    "parse_form_resource",
    "semantic_form_reference",
    "validate_form_plan",
]
