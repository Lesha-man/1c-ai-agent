from __future__ import annotations

import json
from typing import Any, cast

from tools.onec import CapabilityName

from ._planner_decode import decode_plan
from ._planner_evidence import EvidenceRefs, discovery_evidence_refs, validate_provenance
from ._planner_schema import planner_output_schema
from ._planner_types import Plan, PlannerAmbiguityError, PlannerValidationError, PlanningDecision
from ._planner_validate import validate_plan_semantics
from .discovery import DiscoveryBundle
from .state import TaskState


def parse_planning_output(
    payload: str,
    *,
    state: TaskState,
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
    follow_up_evidence: EvidenceRefs,
) -> tuple[PlanningDecision, str, Plan | None]:
    canonical = planner_output_schema().validate_json(payload, max_chars=262_144)
    root = cast(dict[str, Any], json.loads(canonical))
    decision = PlanningDecision(root["decision"])
    reason = cast(str, root["reason"])
    raw_plan = root.get("plan")
    if decision is not PlanningDecision.PLAN:
        if raw_plan is not None:
            raise PlannerValidationError("non-plan decision cannot include a plan")
        return decision, reason, None
    if raw_plan is None:
        raise PlannerValidationError("plan decision requires plan payload")

    ambiguous = _has_unresolved_ambiguity(discovery)
    follow_up_ids = frozenset(follow_up_evidence)
    if ambiguous and not follow_up_ids:
        raise PlannerAmbiguityError(
            "discovery remains ambiguous; use bounded follow-up discovery or ask a human"
        )

    plan = decode_plan(
        cast(dict[str, Any], raw_plan),
        state=state,
        discovery=discovery,
        available_capabilities=available_capabilities,
        follow_up_evidence_ids=follow_up_ids,
    )
    evidence_refs = discovery_evidence_refs(discovery)
    evidence_refs.update(follow_up_evidence)
    validate_provenance(plan.resources, plan.provenance_ids, evidence_refs)
    validate_plan_semantics(plan)
    if ambiguous:
        used = {
            evidence_id
            for resource in plan.resources
            if resource.mutating
            for evidence_id in resource.evidence_ids
        }
        if not used.intersection(follow_up_ids):
            raise PlannerAmbiguityError(
                "plan does not cite follow-up evidence that resolves the ambiguous target"
            )
    return decision, reason, plan


def _has_unresolved_ambiguity(discovery: DiscoveryBundle) -> bool:
    if any(item.ambiguous for item in discovery.candidates):
        return True
    markers = (
        "ambiguous",
        "multiple plausible",
        "several plausible",
        "similarly named",
        "неоднознач",
        "несколько подходящих",
    )
    return any(
        any(marker in item.casefold() for marker in markers)
        for item in discovery.unresolved_questions
    )
