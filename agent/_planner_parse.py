from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast

from tools.metadata import MetadataCapabilityManifest
from tools.onec import CapabilityName, MutationEffect

from ._planner_decode import EvidenceRefs, decode_plan
from ._planner_schema import planner_output_schema
from ._planner_types import (
    Plan,
    PlannerAmbiguityError,
    PlannerValidationError,
    PlanningDecision,
)
from ._planner_validate import validate_plan_semantics
from .discovery import DiscoveryBundle
from .form_intent import validate_form_plan
from .planned_acceptance import PlannedEnterpriseVerification
from .state import TaskState, VerificationKind

_AMBIGUITY_MARKERS = (
    "ambiguous",
    "multiple plausible",
    "several plausible",
    "similarly named",
    "неоднознач",
    "несколько возмож",
)


def parse_planning_output(
    payload: str,
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
    capability_effects: Mapping[CapabilityName, MutationEffect],
    follow_up_evidence: EvidenceRefs,
    initial_evidence_ids: frozenset[str] | None = None,
    metadata_manifest: MetadataCapabilityManifest | None = None,
) -> tuple[PlanningDecision, str, Plan | None]:
    canonical = planner_output_schema().validate_json(
        payload,
        max_chars=262_144,
    )
    root = cast(dict[str, Any], json.loads(canonical))
    try:
        decision = PlanningDecision(root["decision"])
    except ValueError as exc:
        raise PlannerValidationError(
            "documentation requests must be handled before final planning output parsing"
        ) from exc
    reason = cast(str, root["reason"])
    if not reason.strip():
        raise PlannerValidationError("planning decision reason must be non-empty")
    raw_plan = root.get("plan")
    if root.get("documentation_request") is not None:
        raise PlannerValidationError(
            "final planning decision cannot include a documentation request"
        )

    if decision is not PlanningDecision.PLAN:
        if raw_plan is not None:
            raise PlannerValidationError("non-plan decision cannot include a plan")
        return decision, reason, None
    if raw_plan is None:
        raise PlannerValidationError("plan decision requires plan payload")

    ambiguous = _has_unresolved_ambiguity(discovery)
    if ambiguous and not follow_up_evidence:
        raise PlannerAmbiguityError(
            "discovery remains ambiguous; planner must perform bounded "
            "follow-up discovery or ask a human"
        )

    plan = decode_plan(
        cast(dict[str, Any], raw_plan),
        state=state,
        discovery=discovery,
        available_capabilities=available_capabilities,
        initial_evidence_ids=initial_evidence_ids,
        follow_up_evidence=follow_up_evidence,
        metadata_manifest=metadata_manifest,
    )
    validate_plan_semantics(plan, capability_effects)
    _validate_model_acceptance_contract(plan)
    validate_form_plan(plan)

    if ambiguous:
        _validate_ambiguity_resolution(plan, discovery, follow_up_evidence)
    return decision, reason, plan


def _validate_model_acceptance_contract(plan: Plan) -> None:
    for step in plan.verification_steps:
        if step.kind is not VerificationKind.ENTERPRISE:
            continue
        if not isinstance(step, PlannedEnterpriseVerification):
            raise PlannerValidationError(
                "model-planned Enterprise verification requires structured acceptance"
            )


def _validate_ambiguity_resolution(
    plan: Plan,
    discovery: DiscoveryBundle,
    follow_up_evidence: EvidenceRefs,
) -> None:
    used = {
        evidence_id
        for resource in plan.resources
        if resource.mutating
        for evidence_id in resource.evidence_ids
    }
    cited_follow_ups = used.intersection(follow_up_evidence)
    if not cited_follow_ups:
        raise PlannerAmbiguityError(
            "plan does not cite follow-up evidence that resolves the ambiguous target"
        )

    ambiguous_candidates = tuple(item for item in discovery.candidates if item.ambiguous)
    if len(ambiguous_candidates) < 2:
        return
    ambiguous_refs: set[str] = set()
    for candidate in ambiguous_candidates:
        ambiguous_refs.add(candidate.source_path.value)
        if candidate.target is not None:
            ambiguous_refs.add(candidate.target.reference)
    if not any(
        follow_up_evidence[evidence_id].intersection(ambiguous_refs)
        for evidence_id in cited_follow_ups
    ):
        raise PlannerAmbiguityError(
            "cited follow-up evidence is unrelated to the competing ambiguous candidates"
        )


def _has_unresolved_ambiguity(discovery: DiscoveryBundle) -> bool:
    if any(item.ambiguous for item in discovery.candidates):
        return True
    return any(
        any(marker in question.casefold() for marker in _AMBIGUITY_MARKERS)
        for question in discovery.unresolved_questions
    )
