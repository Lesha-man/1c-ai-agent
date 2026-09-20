from __future__ import annotations

from typing import Any

from tools.onec import CapabilityName

from ._planner_types import (
    PlannedResource,
    PlannedResourceKind,
    PlannerValidationError,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from .planned_acceptance import decode_planned_enterprise_verification
from .state import AcceptanceCriterion, TaskState, VerificationKind


def decode_resources(
    values: list[dict[str, Any]],
) -> tuple[PlannedResource, ...]:
    return tuple(
        PlannedResource(
            resource_id=item["resource_id"],
            kind=PlannedResourceKind(item["kind"]),
            reference=item["reference"],
            mutating=item["mutating"],
            justification=item["justification"],
            evidence_ids=tuple(item["evidence_ids"]),
            discovery_step_id=item.get("discovery_step_id"),
        )
        for item in values
    )


def decode_steps(values: list[dict[str, Any]]) -> tuple[PlanStep, ...]:
    return tuple(
        PlanStep(
            step_id=item["step_id"],
            kind=PlanStepKind(item["kind"]),
            summary=item["summary"],
            resource_ids=tuple(item["resource_ids"]),
            capabilities=tuple(CapabilityName(name) for name in item["capabilities"]),
            depends_on=tuple(item["depends_on"]),
            mutates=item["mutates"],
        )
        for item in values
    )


def decode_verifications(
    values: list[dict[str, Any]],
    *,
    plan_revision: int = 1,
) -> tuple[VerificationStep, ...]:
    result: list[VerificationStep] = []
    for item in values:
        kind = VerificationKind(item["kind"])
        if "acceptance" in item:
            result.append(
                decode_planned_enterprise_verification(item, plan_revision=plan_revision)
            )
            continue
        raw_capability = item.get("capability")
        result.append(
            VerificationStep(
                verification_id=item["verification_id"],
                kind=kind,
                summary=item["summary"],
                resource_ids=tuple(item["resource_ids"]),
                criterion_ids=tuple(item["criterion_ids"]),
                capability=(None if raw_capability is None else CapabilityName(raw_capability)),
            )
        )
    return tuple(result)


def decode_criteria(
    values: list[dict[str, Any]],
    state: TaskState,
) -> tuple[AcceptanceCriterion, ...]:
    existing = {item.criterion_id: item for item in state.acceptance_criteria}
    incoming_ids = {item["criterion_id"] for item in values}
    if existing and incoming_ids != set(existing):
        raise PlannerValidationError("replanning must preserve existing acceptance criterion IDs")
    return tuple(
        AcceptanceCriterion(
            criterion_id=item["criterion_id"],
            revision=(1 if not existing else existing[item["criterion_id"]].revision + 1),
            requirement=item["requirement"],
            verification_kind=VerificationKind(item["verification_kind"]),
            required=(True if not existing else existing[item["criterion_id"]].required),
        )
        for item in values
    )
