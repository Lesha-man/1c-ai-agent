from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataCapabilityManifest,
    MetadataOperationName,
    MetadataScalarKind,
)
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    SourcePath,
)

from ._planner_decode_items import (
    decode_criteria,
    decode_resources,
    decode_steps,
    decode_verifications,
)
from ._planner_identity import expected_plan_id
from ._planner_types import (
    PLAN_SCHEMA_VERSION,
    ExpectedMutationClass,
    MetadataPlanRequest,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerUnsupportedError,
    PlannerValidationError,
    PlanStep,
    VerificationStep,
)
from .discovery import DiscoveryBundle, resolve_source_resource
from .form_intent import form_evidence_reference
from .state import TaskState

EvidenceRefs = Mapping[str, frozenset[str]]


def decode_plan(
    value: dict[str, Any],
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
    follow_up_evidence: EvidenceRefs,
    initial_evidence_ids: frozenset[str] | None = None,
    metadata_manifest: MetadataCapabilityManifest | None = None,
) -> Plan:
    revision = len(state.plan_revisions) + 1
    if value["schema_version"] != PLAN_SCHEMA_VERSION:
        raise PlannerValidationError("unsupported model plan schema version")
    if value["plan_id"] != expected_plan_id(state.task_id, revision):
        raise PlannerValidationError("model plan_id does not match the expected revision ID")
    if value["revision"] != revision:
        raise PlannerValidationError("model plan revision does not match the next state revision")
    if value["task_id"] != state.task_id or value["task_goal"] != state.goal:
        raise PlannerValidationError("model plan task identity does not match TaskState")

    resources = decode_resources(value["resources"])
    _validate_resource_references(resources)
    implementation_steps = decode_steps(value["implementation_steps"])
    verification_steps = decode_verifications(
        value["verification_steps"],
        plan_revision=revision,
    )
    required = _derived_required_capabilities(implementation_steps, verification_steps)
    unavailable = sorted(item.value for item in required if item not in available_capabilities)
    if unavailable:
        raise PlannerUnsupportedError(
            f"plan requires unavailable semantic capabilities: {unavailable}"
        )

    metadata_requests = tuple(
        _decode_metadata_request(item) for item in value.get("metadata_requests", [])
    )
    _validate_metadata_capabilities(metadata_requests, metadata_manifest)

    evidence_refs = _discovery_evidence_refs(discovery, initial_evidence_ids)
    evidence_refs.update(follow_up_evidence)
    provenance_ids = tuple(value["provenance_ids"])
    _validate_provenance(
        resources,
        provenance_ids,
        evidence_refs,
    )

    return Plan(
        schema_version=value["schema_version"],
        plan_id=value["plan_id"],
        revision=revision,
        task_id=value["task_id"],
        task_goal=value["task_goal"],
        rationale=value["rationale"],
        change_class=PlanChangeClass(value["change_class"]),
        expected_mutation=ExpectedMutationClass(value["expected_mutation"]),
        resources=resources,
        implementation_steps=implementation_steps,
        required_capabilities=required,
        preconditions=tuple(value["preconditions"]),
        risks=tuple(value["risks"]),
        unknowns=tuple(value["unknowns"]),
        verification_steps=verification_steps,
        acceptance_criteria=decode_criteria(
            value["acceptance_criteria"],
            state,
        ),
        provenance_ids=provenance_ids,
        metadata_requests=metadata_requests,
        broad_change_justification=value.get("broad_change_justification"),
    )


def _derived_required_capabilities(
    implementation_steps: tuple[PlanStep, ...],
    verification_steps: tuple[VerificationStep, ...],
) -> tuple[CapabilityName, ...]:
    """Canonicalize the capability summary from the executable plan itself.

    The model-provided required_capabilities field is redundant structured-output metadata.
    It must never authorize, hide, or block a capability independently of the steps that
    actually execute. Preserve deterministic first-use ordering while deduplicating.
    """

    result: list[CapabilityName] = []
    seen: set[CapabilityName] = set()
    for step in implementation_steps:
        for capability in step.capabilities:
            if capability in seen:
                continue
            seen.add(capability)
            result.append(capability)
    for verification in verification_steps:
        verification_capability = verification.capability
        if verification_capability is None or verification_capability in seen:
            continue
        seen.add(verification_capability)
        result.append(verification_capability)
    return tuple(result)


def _decode_metadata_request(value: dict[str, Any]) -> MetadataPlanRequest:
    operation = MetadataOperationName(value["operation"])
    target_data = value["target"]
    attribute = value["attribute"]
    value_type = attribute["value_type"]
    target = ConfigurationTarget(target_data["object_type"], target_data["name"])
    definition = MetadataAttributeDefinition(
        attribute["name"],
        MetadataAttributeType(
            MetadataScalarKind(value_type["kind"]),
            string_length=value_type.get("string_length"),
            number_digits=value_type.get("number_digits"),
            number_fraction_digits=value_type.get("number_fraction_digits"),
        ),
    )
    tabular_section = value.get("tabular_section")
    if operation is MetadataOperationName.ADD_ATTRIBUTE:
        if tabular_section is not None:
            raise PlannerValidationError(
                "add_attribute metadata request must not specify tabular_section"
            )
        return MetadataPlanRequest(operation, AddAttributeRequest(target, definition))
    if operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE:
        if not isinstance(tabular_section, str) or not tabular_section.strip():
            raise PlannerValidationError(
                "add_tabular_section_attribute metadata request requires tabular_section"
            )
        return MetadataPlanRequest(
            operation,
            AddTabularSectionAttributeRequest(target, tabular_section, definition),
        )
    raise PlannerValidationError(f"unsupported metadata operation: {operation.value}")


def _validate_metadata_capabilities(
    requests: tuple[MetadataPlanRequest, ...],
    manifest: MetadataCapabilityManifest | None,
) -> None:
    if not requests:
        return
    if manifest is None:
        raise PlannerUnsupportedError(
            "plan requires metadata authoring but no metadata tools are configured"
        )
    for planned in requests:
        capability = manifest.get(planned.operation)
        if capability is None or not capability.available:
            reason = (
                "not declared"
                if capability is None
                else capability.unavailable_reason or "unavailable"
            )
            raise PlannerUnsupportedError(
                f"metadata operation {planned.operation.value!r} is unavailable: {reason}"
            )
        request = planned.request
        if request.target.object_type not in capability.supported_object_types:
            raise PlannerUnsupportedError(
                f"metadata object type {request.target.object_type!r} is unsupported"
            )
        if request.attribute.value_type.kind not in capability.supported_scalar_types:
            raise PlannerUnsupportedError(
                f"metadata scalar type {request.attribute.value_type.kind.value!r} is unsupported"
            )


def _discovery_evidence_refs(
    discovery: DiscoveryBundle,
    initial_evidence_ids: frozenset[str] | None = None,
) -> dict[str, frozenset[str]]:
    allowed_ids = (
        frozenset(item.snippet_id for item in discovery.snippets)
        if initial_evidence_ids is None
        else initial_evidence_ids
    )
    result: dict[str, frozenset[str]] = {}
    for snippet in discovery.snippets:
        if snippet.snippet_id not in allowed_ids:
            continue
        refs: set[str] = set()
        if snippet.source_path is not None:
            refs.add(snippet.source_path.value)
            _, resolved = resolve_source_resource(snippet.source_path)
            if resolved is not None:
                refs.add(resolved.reference)
        if snippet.target is not None:
            refs.add(snippet.target.reference)
        result[snippet.snippet_id] = frozenset(refs)
    return result


def _validate_resource_references(
    resources: tuple[PlannedResource, ...],
) -> None:
    for resource in resources:
        if resource.kind is PlannedResourceKind.SOURCE_PATH:
            canonical = SourcePath(resource.reference).value
            if canonical != resource.reference:
                raise PlannerValidationError("planned source path must use canonical portable form")
            continue
        segments = resource.reference.split(".")
        if len(segments) < 2:
            raise PlannerValidationError("configuration target requires object type and name")
        target = ConfigurationTarget(
            segments[0],
            segments[1],
            tuple(segments[2:]),
        )
        if target.reference != resource.reference:
            raise PlannerValidationError("configuration target reference is not canonical")


def _validate_provenance(
    resources: tuple[PlannedResource, ...],
    plan_ids: tuple[str, ...],
    evidence_refs: Mapping[str, frozenset[str]],
) -> None:
    known_ids = set(evidence_refs)
    unknown_plan = sorted(set(plan_ids) - known_ids)
    if unknown_plan:
        raise PlannerValidationError(f"plan references unknown evidence: {unknown_plan}")
    for resource in resources:
        unknown = sorted(set(resource.evidence_ids) - known_ids)
        if unknown:
            raise PlannerValidationError(
                f"resource {resource.resource_id!r} references unknown evidence: {unknown}"
            )
        if not resource.mutating or not resource.evidence_ids:
            continue
        linked_refs = {
            ref for evidence_id in resource.evidence_ids for ref in evidence_refs[evidence_id]
        }
        form_parent = form_evidence_reference(resource)
        if resource.reference not in linked_refs and form_parent not in linked_refs:
            raise PlannerValidationError(
                f"mutating resource {resource.resource_id!r} is not "
                "linked to its cited discovery evidence"
            )
