from __future__ import annotations

from collections.abc import Mapping
from typing import Any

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
    ExpectedMutationClass,
    PLAN_SCHEMA_VERSION,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlannerUnsupportedError,
    PlannerValidationError,
)
from .discovery import DiscoveryBundle, resolve_source_resource
from .state import TaskState

EvidenceRefs = Mapping[str, frozenset[str]]


def decode_plan(
    value: dict[str, Any],
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
    follow_up_evidence: EvidenceRefs,
) -> Plan:
    revision = len(state.plan_revisions) + 1
    if value["schema_version"] != PLAN_SCHEMA_VERSION:
        raise PlannerValidationError("unsupported model plan schema version")
    if value["plan_id"] != expected_plan_id(state.task_id, revision):
        raise PlannerValidationError(
            "model plan_id does not match the expected revision ID"
        )
    if value["revision"] != revision:
        raise PlannerValidationError(
            "model plan revision does not match the next state revision"
        )
    if value["task_id"] != state.task_id or value["task_goal"] != state.goal:
        raise PlannerValidationError(
            "model plan task identity does not match TaskState"
        )

    resources = decode_resources(value["resources"])
    _validate_resource_references(resources)

    required = tuple(
        CapabilityName(item) for item in value["required_capabilities"]
    )
    unavailable = sorted(
        item.value
        for item in required
        if item not in available_capabilities
    )
    if unavailable:
        raise PlannerUnsupportedError(
            "plan requires unavailable semantic capabilities: "
            f"{unavailable}"
        )

    evidence_refs = _discovery_evidence_refs(discovery)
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
        expected_mutation=ExpectedMutationClass(
            value["expected_mutation"]
        ),
        resources=resources,
        implementation_steps=decode_steps(
            value["implementation_steps"]
        ),
        required_capabilities=required,
        preconditions=tuple(value["preconditions"]),
        risks=tuple(value["risks"]),
        unknowns=tuple(value["unknowns"]),
        verification_steps=decode_verifications(
            value["verification_steps"]
        ),
        acceptance_criteria=decode_criteria(
            value["acceptance_criteria"],
            state,
        ),
        provenance_ids=provenance_ids,
        broad_change_justification=value.get(
            "broad_change_justification"
        ),
    )


def _discovery_evidence_refs(
    discovery: DiscoveryBundle,
) -> dict[str, frozenset[str]]:
    result: dict[str, frozenset[str]] = {}
    for snippet in discovery.snippets:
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
                raise PlannerValidationError(
                    "planned source path must use canonical portable form"
                )
            continue
        segments = resource.reference.split(".")
        if len(segments) < 2:
            raise PlannerValidationError(
                "configuration target requires object type and name"
            )
        target = ConfigurationTarget(
            segments[0],
            segments[1],
            tuple(segments[2:]),
        )
        if target.reference != resource.reference:
            raise PlannerValidationError(
                "configuration target reference is not canonical"
            )


def _validate_provenance(
    resources: tuple[PlannedResource, ...],
    plan_ids: tuple[str, ...],
    evidence_refs: Mapping[str, frozenset[str]],
) -> None:
    known_ids = set(evidence_refs)
    unknown_plan = sorted(set(plan_ids) - known_ids)
    if unknown_plan:
        raise PlannerValidationError(
            f"plan references unknown evidence: {unknown_plan}"
        )
    for resource in resources:
        unknown = sorted(set(resource.evidence_ids) - known_ids)
        if unknown:
            raise PlannerValidationError(
                f"resource {resource.resource_id!r} references "
                f"unknown evidence: {unknown}"
            )
        if not resource.mutating or not resource.evidence_ids:
            continue
        linked_refs = {
            ref
            for evidence_id in resource.evidence_ids
            for ref in evidence_refs[evidence_id]
        }
        if resource.reference not in linked_refs:
            raise PlannerValidationError(
                f"mutating resource {resource.resource_id!r} is not "
                "linked to its cited discovery evidence"
            )
