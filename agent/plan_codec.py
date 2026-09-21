from __future__ import annotations

from typing import TypeAlias, cast

from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataMutationRequest,
    MetadataOperationName,
    MetadataScalarKind,
)
from tools.onec import CapabilityName, ConfigurationTarget, SourcePath

from ._planner_types import (
    PLAN_SCHEMA_VERSION,
    ExpectedMutationClass,
    MetadataPlanRequest,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from .planned_acceptance import (
    PlannedEnterpriseVerification,
    acceptance_to_dict,
    decode_acceptance_scenario,
)
from .state import AcceptanceCriterion, CriterionResult, VerificationKind

JsonScalar: TypeAlias = str | int | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]


class PlanCodecError(ValueError):
    """A persisted executable plan cannot be decoded safely."""


def plan_to_dict(plan: Plan) -> JsonObject:
    return {
        "schema_version": plan.schema_version,
        "plan_id": plan.plan_id,
        "revision": plan.revision,
        "task_id": plan.task_id,
        "task_goal": plan.task_goal,
        "rationale": plan.rationale,
        "change_class": plan.change_class.value,
        "expected_mutation": plan.expected_mutation.value,
        "resources": [
            {
                "resource_id": item.resource_id,
                "kind": item.kind.value,
                "reference": item.reference,
                "mutating": item.mutating,
                "justification": item.justification,
                "evidence_ids": list(item.evidence_ids),
                "discovery_step_id": item.discovery_step_id,
            }
            for item in plan.resources
        ],
        "implementation_steps": [
            {
                "step_id": item.step_id,
                "kind": item.kind.value,
                "summary": item.summary,
                "resource_ids": list(item.resource_ids),
                "capabilities": [capability.value for capability in item.capabilities],
                "depends_on": list(item.depends_on),
                "mutates": item.mutates,
            }
            for item in plan.implementation_steps
        ],
        "required_capabilities": [item.value for item in plan.required_capabilities],
        "preconditions": list(plan.preconditions),
        "risks": list(plan.risks),
        "unknowns": list(plan.unknowns),
        "verification_steps": [_verification_to_dict(item) for item in plan.verification_steps],
        "acceptance_criteria": [
            {
                "criterion_id": item.criterion_id,
                "revision": item.revision,
                "requirement": item.requirement,
                "verification_kind": item.verification_kind.value,
                "required": item.required,
                "result": item.result.value,
                "evidence_ids": list(item.evidence_ids),
            }
            for item in plan.acceptance_criteria
        ],
        "provenance_ids": list(plan.provenance_ids),
        "broad_change_justification": plan.broad_change_justification,
        "metadata_requests": [_metadata_request_to_dict(item) for item in plan.metadata_requests],
    }


def plan_from_dict(value: object) -> Plan:
    try:
        payload = _object(value, "plan")
        _exact_keys(
            payload,
            {
                "schema_version",
                "plan_id",
                "revision",
                "task_id",
                "task_goal",
                "rationale",
                "change_class",
                "expected_mutation",
                "resources",
                "implementation_steps",
                "required_capabilities",
                "preconditions",
                "risks",
                "unknowns",
                "verification_steps",
                "acceptance_criteria",
                "provenance_ids",
                "broad_change_justification",
                "metadata_requests",
            },
            "plan",
        )
        schema_version = _integer(payload, "schema_version")
        if schema_version != PLAN_SCHEMA_VERSION:
            raise PlanCodecError(f"unsupported persisted plan schema version: {schema_version}")
        revision = _integer(payload, "revision")
        resources = tuple(_resource(item) for item in _array(payload, "resources"))
        steps = tuple(_step(item) for item in _array(payload, "implementation_steps"))
        verification = tuple(
            _verification(item, plan_revision=revision)
            for item in _array(payload, "verification_steps")
        )
        criteria = tuple(_criterion(item) for item in _array(payload, "acceptance_criteria"))
        metadata_requests = tuple(
            _metadata_request(item) for item in _array(payload, "metadata_requests")
        )
        broad = payload.get("broad_change_justification")
        if broad is not None and not isinstance(broad, str):
            raise PlanCodecError("broad_change_justification must be a string or null")
        return Plan(
            plan_id=_string(payload, "plan_id"),
            revision=revision,
            task_id=_string(payload, "task_id"),
            task_goal=_string(payload, "task_goal"),
            rationale=_string(payload, "rationale"),
            change_class=PlanChangeClass(_string(payload, "change_class")),
            expected_mutation=ExpectedMutationClass(_string(payload, "expected_mutation")),
            resources=resources,
            implementation_steps=steps,
            required_capabilities=tuple(
                CapabilityName(item) for item in _string_array(payload, "required_capabilities")
            ),
            preconditions=_string_array(payload, "preconditions"),
            risks=_string_array(payload, "risks"),
            unknowns=_string_array(payload, "unknowns"),
            verification_steps=verification,
            acceptance_criteria=criteria,
            provenance_ids=_string_array(payload, "provenance_ids"),
            broad_change_justification=broad,
            schema_version=schema_version,
            metadata_requests=metadata_requests,
        )
    except PlanCodecError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanCodecError(f"invalid persisted plan: {exc}") from exc


def _verification_to_dict(item: VerificationStep) -> JsonObject:
    payload: JsonObject = {
        "verification_id": item.verification_id,
        "kind": item.kind.value,
        "summary": item.summary,
        "resource_ids": list(item.resource_ids),
        "criterion_ids": list(item.criterion_ids),
        "capability": None if item.capability is None else item.capability.value,
    }
    if isinstance(item, PlannedEnterpriseVerification) and item.acceptance is not None:
        payload["acceptance"] = cast(JsonObject, acceptance_to_dict(item.acceptance))
    return payload


def _metadata_request_to_dict(item: MetadataPlanRequest) -> JsonObject:
    value_type = item.request.attribute.value_type
    payload: JsonObject = {
        "operation": item.operation.value,
        "target": {
            "object_type": item.request.target.object_type,
            "name": item.request.target.name,
            "child_path": list(item.request.target.child_path),
        },
        "attribute": {
            "name": item.request.attribute.name,
            "type": {
                "kind": value_type.kind.value,
                "string_length": value_type.string_length,
                "number_digits": value_type.number_digits,
                "number_fraction_digits": value_type.number_fraction_digits,
            },
        },
    }
    if isinstance(item.request, AddTabularSectionAttributeRequest):
        payload["tabular_section"] = item.request.tabular_section
    return payload


def _resource(value: object) -> PlannedResource:
    item = _object(value, "resource")
    _exact_keys(
        item,
        {
            "resource_id",
            "kind",
            "reference",
            "mutating",
            "justification",
            "evidence_ids",
            "discovery_step_id",
        },
        "resource",
    )
    discovery = item.get("discovery_step_id")
    if discovery is not None and not isinstance(discovery, str):
        raise PlanCodecError("resource discovery_step_id must be a string or null")
    kind = PlannedResourceKind(_string(item, "kind"))
    reference = _validated_resource_reference(kind, _string(item, "reference"))
    return PlannedResource(
        resource_id=_string(item, "resource_id"),
        kind=kind,
        reference=reference,
        mutating=_boolean(item, "mutating"),
        justification=_string(item, "justification"),
        evidence_ids=_string_array(item, "evidence_ids"),
        discovery_step_id=discovery,
    )


def _validated_resource_reference(kind: PlannedResourceKind, reference: str) -> str:
    if kind is PlannedResourceKind.SOURCE_PATH:
        return SourcePath(reference).value
    segments = reference.split(".")
    if len(segments) < 2:
        raise ValueError("configuration target reference requires object type and name")
    return ConfigurationTarget(
        segments[0],
        segments[1],
        tuple(segments[2:]),
    ).reference


def _step(value: object) -> PlanStep:
    item = _object(value, "implementation step")
    _exact_keys(
        item,
        {
            "step_id",
            "kind",
            "summary",
            "resource_ids",
            "capabilities",
            "depends_on",
            "mutates",
        },
        "implementation step",
    )
    return PlanStep(
        step_id=_string(item, "step_id"),
        kind=PlanStepKind(_string(item, "kind")),
        summary=_string(item, "summary"),
        resource_ids=_string_array(item, "resource_ids"),
        capabilities=tuple(CapabilityName(value) for value in _string_array(item, "capabilities")),
        depends_on=_string_array(item, "depends_on"),
        mutates=_boolean(item, "mutates"),
    )


def _verification(value: object, *, plan_revision: int) -> VerificationStep:
    item = _object(value, "verification step")
    legacy_keys = {
        "verification_id",
        "kind",
        "summary",
        "resource_ids",
        "criterion_ids",
        "capability",
    }
    actual = set(item)
    allowed_keysets = (legacy_keys, legacy_keys | {"acceptance"})
    if actual not in allowed_keysets:
        missing = sorted(legacy_keys - actual)
        extra = sorted(actual - legacy_keys - {"acceptance"})
        raise PlanCodecError(f"verification step keys mismatch; missing={missing}; extra={extra}")
    capability = item.get("capability")
    if capability is not None and not isinstance(capability, str):
        raise PlanCodecError("verification capability must be a string or null")
    verification_id = _string(item, "verification_id")
    kind = VerificationKind(_string(item, "kind"))
    raw_acceptance = item.get("acceptance")
    if raw_acceptance is not None:
        if kind is not VerificationKind.ENTERPRISE:
            raise PlanCodecError("structured acceptance requires enterprise verification kind")
        scenario = decode_acceptance_scenario(
            verification_id,
            raw_acceptance,
            plan_revision=plan_revision,
        )
        return PlannedEnterpriseVerification(
            verification_id=verification_id,
            kind=kind,
            summary=_string(item, "summary"),
            resource_ids=_string_array(item, "resource_ids"),
            criterion_ids=_string_array(item, "criterion_ids"),
            capability=None if capability is None else CapabilityName(capability),
            acceptance=scenario,
        )
    return VerificationStep(
        verification_id=verification_id,
        kind=kind,
        summary=_string(item, "summary"),
        resource_ids=_string_array(item, "resource_ids"),
        criterion_ids=_string_array(item, "criterion_ids"),
        capability=None if capability is None else CapabilityName(capability),
    )


def _criterion(value: object) -> AcceptanceCriterion:
    item = _object(value, "acceptance criterion")
    _exact_keys(
        item,
        {
            "criterion_id",
            "revision",
            "requirement",
            "verification_kind",
            "required",
            "result",
            "evidence_ids",
        },
        "acceptance criterion",
    )
    return AcceptanceCriterion(
        criterion_id=_string(item, "criterion_id"),
        revision=_integer(item, "revision"),
        requirement=_string(item, "requirement"),
        verification_kind=VerificationKind(_string(item, "verification_kind")),
        required=_boolean(item, "required"),
        result=CriterionResult(_string(item, "result")),
        evidence_ids=_string_array(item, "evidence_ids"),
    )


def _metadata_request(value: object) -> MetadataPlanRequest:
    item = _object(value, "metadata request")
    base_keys = {"operation", "target", "attribute"}
    actual = set(item)
    if actual not in (base_keys, base_keys | {"tabular_section"}):
        missing = sorted(base_keys - actual)
        extra = sorted(actual - base_keys - {"tabular_section"})
        raise PlanCodecError(f"metadata request keys mismatch; missing={missing}; extra={extra}")
    target_data = _object(item.get("target"), "metadata target")
    _exact_keys(target_data, {"object_type", "name", "child_path"}, "metadata target")
    attribute_data = _object(item.get("attribute"), "metadata attribute")
    _exact_keys(attribute_data, {"name", "type"}, "metadata attribute")
    type_data = _object(attribute_data.get("type"), "metadata attribute type")
    _exact_keys(
        type_data,
        {"kind", "string_length", "number_digits", "number_fraction_digits"},
        "metadata attribute type",
    )
    child_path = _string_array(target_data, "child_path")
    scalar = MetadataScalarKind(_string(type_data, "kind"))
    value_type = MetadataAttributeType(
        scalar,
        string_length=_optional_integer(type_data, "string_length"),
        number_digits=_optional_integer(type_data, "number_digits"),
        number_fraction_digits=_optional_integer(type_data, "number_fraction_digits"),
    )
    target = ConfigurationTarget(
        _string(target_data, "object_type"),
        _string(target_data, "name"),
        child_path,
    )
    definition = MetadataAttributeDefinition(_string(attribute_data, "name"), value_type)
    operation = MetadataOperationName(_string(item, "operation"))
    request: MetadataMutationRequest
    if operation is MetadataOperationName.ADD_ATTRIBUTE:
        if "tabular_section" in item:
            raise PlanCodecError("add_attribute metadata request cannot contain tabular_section")
        request = AddAttributeRequest(target, definition)
    elif operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE:
        if "tabular_section" not in item:
            raise PlanCodecError(
                "add_tabular_section_attribute metadata request requires tabular_section"
            )
        request = AddTabularSectionAttributeRequest(
            target,
            _string(item, "tabular_section"),
            definition,
        )
    else:
        raise PlanCodecError(f"unsupported persisted metadata operation: {operation.value}")
    return MetadataPlanRequest(operation, request)


def _object(value: object, label: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise PlanCodecError(f"{label} must be an object with string keys")
    return value


def _exact_keys(
    payload: dict[str, JsonValue],
    expected: set[str],
    label: str,
) -> None:
    actual = set(payload)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise PlanCodecError(f"{label} keys mismatch; missing={missing}; extra={extra}")


def _array(payload: dict[str, JsonValue], key: str) -> list[JsonValue]:
    value = payload.get(key)
    if not isinstance(value, list):
        raise PlanCodecError(f"{key} must be an array")
    return value


def _string(payload: dict[str, JsonValue], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise PlanCodecError(f"{key} must be a string")
    return value


def _string_array(payload: dict[str, JsonValue], key: str) -> tuple[str, ...]:
    values = _array(payload, key)
    if any(not isinstance(item, str) for item in values):
        raise PlanCodecError(f"{key} must contain only strings")
    return tuple(item for item in values if isinstance(item, str))


def _integer(payload: dict[str, JsonValue], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlanCodecError(f"{key} must be an integer")
    return value


def _optional_integer(payload: dict[str, JsonValue], key: str) -> int | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlanCodecError(f"{key} must be an integer or null")
    return value


def _boolean(payload: dict[str, JsonValue], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise PlanCodecError(f"{key} must be a boolean")
    return value


__all__ = ["JsonObject", "PlanCodecError", "plan_from_dict", "plan_to_dict"]
