from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from ._state_common import (
    _BLOCKING_STATUSES,
    _TERMINAL_STATUSES,
    TASK_STATE_SCHEMA_VERSION,
    AttemptStatus,
    CriterionResult,
    EvidenceKind,
    MutationState,
    TaskStateError,
    TaskStatus,
    _require_text,
    _require_unique,
    _validate_timestamp,
)
from ._state_evidence import CriterionVerification, EvidenceRef
from ._state_outcomes import MutationResolution, ToolOutcome

if TYPE_CHECKING:
    from .state import TaskState


def validate_task_state(state: TaskState) -> None:
    if state.schema_version != TASK_STATE_SCHEMA_VERSION:
        raise TaskStateError(
            f"unsupported task state schema version: {state.schema_version}; "
            f"expected {TASK_STATE_SCHEMA_VERSION}"
        )
    _require_text(state.task_id, "task_id")
    _require_text(state.goal, "goal")
    created = _validate_timestamp(state.created_at, "created_at")
    updated = _validate_timestamp(state.updated_at, "updated_at")
    if updated < created:
        raise TaskStateError("updated_at cannot precede created_at")
    if state.max_attempts < 1:
        raise TaskStateError("max_attempts must be positive")
    if len(state.attempts) > state.max_attempts:
        raise TaskStateError("attempt history exceeds max_attempts")

    evidence_ids = tuple(item.evidence_id for item in state.evidence)
    _require_unique(evidence_ids, "evidence IDs")
    evidence_by_id = {item.evidence_id: item for item in state.evidence}
    _validate_criteria(state, evidence_by_id)

    plan_revisions = tuple(item.revision for item in state.plan_revisions)
    if plan_revisions != tuple(range(1, len(state.plan_revisions) + 1)):
        raise TaskStateError("plan revisions must be contiguous and ordered from 1")
    plan_ids = tuple(item.plan_id for item in state.plan_revisions)
    _require_unique(plan_ids, "plan IDs")
    for plan in state.plan_revisions:
        _require_evidence_refs(plan.evidence_ids, evidence_by_id, "plan")

    outcome_by_key = _validate_attempts(state, evidence_by_id)
    _validate_mutation_resolutions(state, evidence_by_id, outcome_by_key)
    _validate_terminal_details(state, evidence_by_id)
    if state.status in _TERMINAL_STATUSES and state.current_attempt is not None:
        raise TaskStateError("terminal task cannot retain an in-progress attempt")
    if state.status is TaskStatus.COMPLETED:
        _validate_completion(state, evidence_by_id, outcome_by_key)


def _validate_criteria(state: TaskState, evidence_by_id: Mapping[str, EvidenceRef]) -> None:
    current_ids = tuple(item.criterion_id for item in state.acceptance_criteria)
    _require_unique(current_ids, "acceptance criterion IDs")
    history_keys = tuple(f"{item.criterion_id}@{item.revision}" for item in state.criterion_history)
    _require_unique(history_keys, "criterion history revisions")
    current_by_id = {item.criterion_id: item for item in state.acceptance_criteria}
    for historical in state.criterion_history:
        current = current_by_id.get(historical.criterion_id)
        if current is None:
            raise TaskStateError(
                "criterion history references a criterion with no current revision"
            )
        if historical.revision >= current.revision:
            raise TaskStateError("criterion history must contain only superseded revisions")
    for current in state.acceptance_criteria:
        revisions = sorted(
            item.revision
            for item in state.criterion_history
            if item.criterion_id == current.criterion_id
        )
        if revisions != list(range(1, current.revision)):
            raise TaskStateError(
                f"criterion {current.criterion_id} revision history must be contiguous"
            )
    for criterion in (*state.criterion_history, *state.acceptance_criteria):
        _require_evidence_refs(criterion.evidence_ids, evidence_by_id, "criterion")
        if criterion.result is CriterionResult.PASSED:
            _require_authoritative_acceptance_evidence(
                criterion.criterion_id,
                criterion.revision,
                criterion.evidence_ids,
                evidence_by_id,
                owner=f"passed criterion {criterion.criterion_id}",
            )


def _validate_attempts(
    state: TaskState,
    evidence_by_id: Mapping[str, EvidenceRef],
) -> dict[tuple[str, str], ToolOutcome]:
    criterion_by_revision = {
        (item.criterion_id, item.revision): item
        for item in (*state.criterion_history, *state.acceptance_criteria)
    }
    attempt_ids = tuple(item.attempt_id for item in state.attempts)
    _require_unique(attempt_ids, "attempt IDs")
    outcome_by_key: dict[tuple[str, str], ToolOutcome] = {}
    for index, attempt in enumerate(state.attempts, start=1):
        if attempt.attempt_number != index:
            raise TaskStateError("attempt numbers must be contiguous and ordered from 1")
        if attempt.plan_revision > len(state.plan_revisions):
            raise TaskStateError(
                f"attempt {attempt.attempt_id} references unknown plan revision "
                f"{attempt.plan_revision}"
            )
        if attempt.status is AttemptStatus.IN_PROGRESS and index != len(state.attempts):
            raise TaskStateError("only the latest attempt may be in progress")
        _require_evidence_refs(attempt.diff_evidence_ids, evidence_by_id, "attempt diff")
        for outcome in attempt.tool_outcomes:
            _require_evidence_refs(
                outcome.evidence_ids,
                evidence_by_id,
                f"tool outcome {outcome.operation_id}",
            )
            outcome_by_key[(attempt.attempt_id, outcome.operation_id)] = outcome
        for verification in attempt.verification_results:
            key = (verification.criterion_id, verification.criterion_revision)
            if key not in criterion_by_revision:
                raise TaskStateError(
                    "attempt verification references unknown criterion revision "
                    f"{verification.criterion_id}@{verification.criterion_revision}"
                )
            _require_verification_evidence(verification, evidence_by_id)
    return outcome_by_key


def _validate_mutation_resolutions(
    state: TaskState,
    evidence_by_id: Mapping[str, EvidenceRef],
    outcome_by_key: Mapping[tuple[str, str], ToolOutcome],
) -> None:
    resolution_ids = tuple(item.resolution_id for item in state.mutation_resolutions)
    _require_unique(resolution_ids, "mutation resolution IDs")
    target_keys = tuple(
        f"{item.attempt_id}/{item.operation_id}" for item in state.mutation_resolutions
    )
    _require_unique(target_keys, "mutation resolution targets")
    for resolution in state.mutation_resolutions:
        _require_evidence_refs(
            resolution.evidence_ids,
            evidence_by_id,
            f"mutation resolution {resolution.resolution_id}",
        )
        key = (resolution.attempt_id, resolution.operation_id)
        outcome = outcome_by_key.get(key)
        if outcome is None or outcome.mutation_state is not MutationState.UNKNOWN:
            raise TaskStateError("mutation resolution must reference an unknown tool mutation")
        if _validate_timestamp(
            resolution.recorded_at,
            "mutation resolution recorded_at",
        ) < _validate_timestamp(outcome.recorded_at, "tool outcome recorded_at"):
            raise TaskStateError("mutation resolution cannot precede the unknown operation")


def _validate_terminal_details(state: TaskState, evidence_by_id: Mapping[str, EvidenceRef]) -> None:
    if state.status in _BLOCKING_STATUSES:
        if state.blocker is None:
            raise TaskStateError(f"{state.status.value} task requires blocker details")
    elif state.blocker is not None:
        raise TaskStateError("blocker details are allowed only for blocked task states")
    if state.blocker is not None:
        _require_evidence_refs(state.blocker.evidence_ids, evidence_by_id, "blocker")

    if state.status is TaskStatus.FAILED:
        if state.failure is None:
            raise TaskStateError("failed task requires structured failure details")
    elif state.failure is not None:
        raise TaskStateError("task failure details are allowed only for failed tasks")
    if state.failure is not None:
        _require_evidence_refs(state.failure.evidence_ids, evidence_by_id, "task failure")


def _validate_completion(
    state: TaskState,
    evidence_by_id: Mapping[str, EvidenceRef],
    outcome_by_key: Mapping[tuple[str, str], ToolOutcome],
) -> None:
    required = tuple(item for item in state.acceptance_criteria if item.required)
    if not required:
        raise TaskStateError("completed task requires at least one required acceptance criterion")
    incomplete = [
        item.criterion_id for item in required if item.result is not CriterionResult.PASSED
    ]
    if incomplete:
        raise TaskStateError(
            "completed task has required criteria without PASS: " + ", ".join(incomplete)
        )
    resolved = {(item.attempt_id, item.operation_id): item for item in state.mutation_resolutions}
    unresolved = [
        f"{attempt_id}/{operation_id}"
        for (attempt_id, operation_id), outcome in outcome_by_key.items()
        if outcome.mutation_state is MutationState.UNKNOWN
        and (attempt_id, operation_id) not in resolved
    ]
    if unresolved:
        raise TaskStateError(
            "completed task cannot contain unresolved unknown mutation state: "
            + ", ".join(unresolved)
        )

    latest_mutation = _latest_effective_mutation_time(state, resolved)
    if latest_mutation is None:
        return
    stale: list[str] = []
    for criterion in required:
        current_evidence = [
            evidence_by_id[item]
            for item in criterion.evidence_ids
            if evidence_by_id[item].kind is EvidenceKind.ACCEPTANCE
            and evidence_by_id[item].criterion_id == criterion.criterion_id
            and evidence_by_id[item].criterion_revision == criterion.revision
            and evidence_by_id[item].authoritative
        ]
        if (
            not current_evidence
            or max(
                _validate_timestamp(item.recorded_at, "evidence recorded_at")
                for item in current_evidence
            )
            < latest_mutation
        ):
            stale.append(criterion.criterion_id)
    if stale:
        raise TaskStateError(
            "completed task requires authoritative PASS evidence for the final mutated state: "
            + ", ".join(stale)
        )


def _latest_effective_mutation_time(
    state: TaskState,
    resolved: Mapping[tuple[str, str], MutationResolution],
) -> datetime | None:
    candidates: list[datetime] = []
    for attempt in state.attempts:
        for outcome in attempt.tool_outcomes:
            mutation_state = outcome.mutation_state
            if mutation_state is MutationState.UNKNOWN:
                resolution = resolved.get((attempt.attempt_id, outcome.operation_id))
                if resolution is not None:
                    mutation_state = resolution.resolved_state
            if mutation_state is MutationState.KNOWN_SUCCEEDED or (
                mutation_state is MutationState.KNOWN_FAILED and attempt.changed_resources
            ):
                candidates.append(
                    _validate_timestamp(outcome.recorded_at, "tool outcome recorded_at")
                )
    return max(candidates) if candidates else None


def _require_evidence_refs(
    evidence_ids: tuple[str, ...],
    evidence_by_id: Mapping[str, EvidenceRef],
    owner: str,
) -> None:
    missing = [item for item in evidence_ids if item not in evidence_by_id]
    if missing:
        raise TaskStateError(f"{owner} references unknown evidence: {', '.join(missing)}")


def _require_authoritative_acceptance_evidence(
    criterion_id: str,
    criterion_revision: int,
    evidence_ids: tuple[str, ...],
    evidence_by_id: Mapping[str, EvidenceRef],
    *,
    owner: str,
) -> None:
    matching = [
        evidence_by_id[item]
        for item in evidence_ids
        if evidence_by_id[item].kind is EvidenceKind.ACCEPTANCE
        and evidence_by_id[item].criterion_id == criterion_id
        and evidence_by_id[item].criterion_revision == criterion_revision
        and evidence_by_id[item].authoritative
    ]
    if not matching:
        raise TaskStateError(f"{owner} requires authoritative acceptance evidence")


def _require_verification_evidence(
    verification: CriterionVerification,
    evidence_by_id: Mapping[str, EvidenceRef],
) -> None:
    _require_evidence_refs(
        verification.evidence_ids,
        evidence_by_id,
        f"verification {verification.criterion_id}",
    )
    items = [evidence_by_id[item] for item in verification.evidence_ids]
    if any(
        item.kind is not EvidenceKind.ACCEPTANCE
        or item.criterion_id != verification.criterion_id
        or item.criterion_revision != verification.criterion_revision
        for item in items
    ):
        raise TaskStateError(
            f"verification {verification.criterion_id} requires "
            "criterion-matching acceptance evidence"
        )
    if verification.result is CriterionResult.PASSED and not any(
        item.authoritative for item in items
    ):
        raise TaskStateError(
            f"passed verification {verification.criterion_id} requires authoritative evidence"
        )
