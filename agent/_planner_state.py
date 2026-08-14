from __future__ import annotations

from dataclasses import replace

from ._planner_identity import canonical_plan_digest
from ._planner_types import (
    MAX_PLAN_TEXT_CHARS,
    Plan,
    PlannerValidationError,
    PlanningDecision,
)
from .state import (
    Blocker,
    BlockerKind,
    EvidenceKind,
    EvidenceRef,
    MutationState,
    PlanRevision,
    TaskState,
    TaskStatus,
)

_PLANNABLE_STATUSES = frozenset(
    {
        TaskStatus.CREATED,
        TaskStatus.DISCOVERING,
        TaskStatus.PLANNING,
        TaskStatus.NEEDS_HUMAN,
    }
)
_PLAN_DIGEST_SOURCE = "planner.plan-digest"


def enter_planning(state: TaskState, *, now: str) -> TaskState:
    if state.attempts:
        if state.status is not TaskStatus.PLANNING or state.current_attempt is not None:
            raise PlannerValidationError(
                "attempt-bearing tasks can replan only from the explicit retry-stage planning state"
            )
        resolved = {(item.attempt_id, item.operation_id) for item in state.mutation_resolutions}
        if any(
            outcome.mutation_state is MutationState.UNKNOWN
            and (attempt.attempt_id, outcome.operation_id) not in resolved
            for attempt in state.attempts
            for outcome in attempt.tool_outcomes
        ):
            raise PlannerValidationError(
                "retry-stage replanning requires authoritative unknown-mutation reconciliation"
            )
        return state
    if state.status not in _PLANNABLE_STATUSES:
        raise PlannerValidationError(f"task status {state.status.value!r} cannot enter planning")
    if state.status is TaskStatus.PLANNING:
        return state
    return state.transition(TaskStatus.PLANNING, updated_at=now)


def apply_plan(state: TaskState, plan: Plan, *, now: str) -> TaskState:
    if state.status is not TaskStatus.PLANNING:
        raise PlannerValidationError("plan can enter TaskState only from planning status")
    updated = state
    if not updated.acceptance_criteria:
        updated = replace(
            updated,
            acceptance_criteria=plan.acceptance_criteria,
            updated_at=now,
        )
    else:
        current_ids = {item.criterion_id for item in updated.acceptance_criteria}
        plan_ids = {item.criterion_id for item in plan.acceptance_criteria}
        if current_ids != plan_ids:
            raise PlannerValidationError("plan criteria do not match durable TaskState criteria")
        for criterion in plan.acceptance_criteria:
            updated = updated.revise_criterion(criterion, updated_at=now)

    plan_digest = canonical_plan_digest(plan)
    digest_evidence = EvidenceRef(
        evidence_id=f"{plan.plan_id}:canonical-digest",
        kind=EvidenceKind.IMPLEMENTATION,
        source=_PLAN_DIGEST_SOURCE,
        recorded_at=now,
        summary=f"canonical executable plan sha256={plan_digest}",
        artifact_ref=f"plan-digest:sha256:{plan_digest}",
    )
    updated = updated.add_evidence(digest_evidence, updated_at=now)

    durable_evidence_ids = {item.evidence_id for item in updated.evidence}
    revision_evidence_ids = tuple(
        item for item in plan.provenance_ids if item in durable_evidence_ids
    )
    revision_evidence_ids = (*revision_evidence_ids, digest_evidence.evidence_id)
    updated = updated.add_plan_revision(
        PlanRevision(
            revision=plan.revision,
            plan_id=plan.plan_id,
            created_at=now,
            summary=plan.rationale,
            evidence_ids=revision_evidence_ids,
        ),
        updated_at=now,
    )
    return updated.transition(TaskStatus.EXECUTING, updated_at=now)


def apply_non_plan_decision(
    state: TaskState,
    decision: PlanningDecision,
    reason: str,
    *,
    now: str,
) -> TaskState:
    if state.status is not TaskStatus.PLANNING:
        raise PlannerValidationError(
            "planning decision can enter TaskState only from planning status"
        )
    if decision is PlanningDecision.CANCELLED:
        return state.transition(TaskStatus.CANCELLED, updated_at=now)
    if decision is PlanningDecision.NEEDS_HUMAN:
        status = TaskStatus.NEEDS_HUMAN
        kind = BlockerKind.AMBIGUOUS_REQUIREMENT
    elif decision is PlanningDecision.UNSUPPORTED:
        status = TaskStatus.UNSUPPORTED
        kind = BlockerKind.UNSUPPORTED_CAPABILITY
    elif decision is PlanningDecision.BLOCKED:
        status = TaskStatus.BLOCKED
        kind = BlockerKind.SAFETY_BOUNDARY
    else:
        raise PlannerValidationError("plan decision must use apply_plan")
    return state.transition(
        status,
        updated_at=now,
        blocker=Blocker(kind, bound_reason(reason)),
    )


def bound_reason(reason: str) -> str:
    if not isinstance(reason, str):
        raise TypeError("planning reason must be a string")
    normalized = reason.strip() or "planning could not produce a safe plan"
    return normalized[:MAX_PLAN_TEXT_CHARS]
