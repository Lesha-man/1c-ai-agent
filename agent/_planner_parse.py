from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast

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
from .state import TaskState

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
) -> tuple[PlanningDecision, str, Plan | None]:
    canonical = planner_output_schema().validate_json(
        payload,
        max_chars=262_144,
    )
    root = cast(dict[str, Any], json.loads(canonical))
    decision = PlanningDecision(root["decision"])
    reason = cast(str, root["reason"])
    if not reason.strip():
        raise PlannerValidationError("planning decision reason must be non-empty")
    raw_plan = root.get("plan")

    if decision is not PlanningDecision.PLAN:
        if raw_plan is not None:
            raise PlannerValidationError(
                "non-plan decision cannot include a plan"
            )
        return decision, reason, None
    if raw_plan is None:
        raise PlannerValidationError(
            "plan decision requires plan payload"
        )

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
        follow_up_evidence=follow_up_evidence,
    )
    validate_plan_semantics(plan, capability_effects)

    if ambiguous:
        used = {
            evidence_id
            for resource in plan.resources
            if resource.mutating
            for evidence_id in resource.evidence_ids
        }
        if not used.intersection(follow_up_evidence):
            raise PlannerAmbiguityError(
                "plan does not cite follow-up evidence that resolves "
                "the ambiguous target"
            )
    return decision, reason, plan


def _has_unresolved_ambiguity(discovery: DiscoveryBundle) -> bool:
    if any(item.ambiguous for item in discovery.candidates):
        return True
    return any(
        any(marker in question.casefold() for marker in _AMBIGUITY_MARKERS)
        for question in discovery.unresolved_questions
    )
