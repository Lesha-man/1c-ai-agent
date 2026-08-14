from __future__ import annotations

from collections.abc import Mapping

from tools.onec import ConfigurationTarget, SourcePath

from ._planner_types import PlannedResource, PlannedResourceKind, PlannerValidationError
from .discovery import DiscoveryBundle, resolve_source_resource

EvidenceRefs = Mapping[str, frozenset[str]]


def discovery_evidence_refs(discovery: DiscoveryBundle) -> dict[str, frozenset[str]]:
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


def validate_resource_references(resources: tuple[PlannedResource, ...]) -> None:
    for resource in resources:
        if resource.kind is PlannedResourceKind.SOURCE_PATH:
            canonical = SourcePath(resource.reference).value
            if canonical != resource.reference:
                raise PlannerValidationError("planned source path must use canonical portable form")
            continue
        segments = resource.reference.split(".")
        if len(segments) < 2:
            raise PlannerValidationError("configuration target requires object type and name")
        target = ConfigurationTarget(segments[0], segments[1], tuple(segments[2:]))
        if target.reference != resource.reference:
            raise PlannerValidationError("configuration target reference is not canonical")


def validate_provenance(
    resources: tuple[PlannedResource, ...],
    plan_ids: tuple[str, ...],
    evidence_refs: Mapping[str, frozenset[str]],
) -> None:
    unknown_plan = sorted(set(plan_ids) - set(evidence_refs))
    if unknown_plan:
        raise PlannerValidationError(f"plan references unknown evidence: {unknown_plan}")
    for resource in resources:
        unknown = sorted(set(resource.evidence_ids) - set(evidence_refs))
        if unknown:
            raise PlannerValidationError(
                f"resource {resource.resource_id!r} references unknown evidence: {unknown}"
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
                f"mutating resource {resource.resource_id!r} is not linked to its cited evidence"
            )
