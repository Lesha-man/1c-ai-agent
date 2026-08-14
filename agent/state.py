from __future__ import annotations

import json
from dataclasses import dataclass, replace

from tools.onec import FailureKind, Retryability

from ._state_common import (
    _ALLOWED_TRANSITIONS,
    _TERMINAL_STATUSES,
    MAX_EVIDENCE_SUMMARY_CHARS,
    MAX_FAILURE_DIAGNOSIS_CHARS,
    MAX_TASK_FAILURE_SUMMARY_CHARS,
    MAX_TOOL_DIAGNOSTIC_CHARS,
    TASK_STATE_SCHEMA_VERSION,
    AttemptStatus,
    BlockerKind,
    CriterionResult,
    EvidenceKind,
    MutationState,
    TaskFailureKind,
    TaskStateError,
    TaskStatus,
    ToolOutcomeStatus,
    VerificationKind,
)
from ._state_evidence import (
    AcceptanceCriterion,
    CriterionVerification,
    EvidenceRef,
    PlanRevision,
)
from ._state_outcomes import (
    AttemptRecord,
    Blocker,
    MutationResolution,
    TaskFailure,
    ToolOutcome,
)


@dataclass(frozen=True, slots=True)
class TaskState:
    task_id: str
    goal: str
    created_at: str
    updated_at: str
    status: TaskStatus = TaskStatus.CREATED
    schema_version: int = TASK_STATE_SCHEMA_VERSION
    max_attempts: int = 3
    acceptance_criteria: tuple[AcceptanceCriterion, ...] = ()
    criterion_history: tuple[AcceptanceCriterion, ...] = ()
    plan_revisions: tuple[PlanRevision, ...] = ()
    attempts: tuple[AttemptRecord, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    mutation_resolutions: tuple[MutationResolution, ...] = ()
    blocker: Blocker | None = None
    failure: TaskFailure | None = None

    def __post_init__(self) -> None:
        from ._state_validation import validate_task_state

        validate_task_state(self)

    @classmethod
    def create(
        cls,
        *,
        task_id: str,
        goal: str,
        created_at: str,
        acceptance_criteria: tuple[AcceptanceCriterion, ...] = (),
        max_attempts: int = 3,
    ) -> TaskState:
        return cls(
            task_id=task_id,
            goal=goal,
            created_at=created_at,
            updated_at=created_at,
            acceptance_criteria=acceptance_criteria,
            max_attempts=max_attempts,
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL_STATUSES

    @property
    def current_attempt(self) -> AttemptRecord | None:
        if self.attempts and self.attempts[-1].status is AttemptStatus.IN_PROGRESS:
            return self.attempts[-1]
        return None

    def _require_non_terminal(self) -> None:
        if self.is_terminal:
            raise TaskStateError("terminal task state cannot be modified")

    def transition(
        self,
        status: TaskStatus,
        *,
        updated_at: str,
        blocker: Blocker | None = None,
        failure: TaskFailure | None = None,
    ) -> TaskState:
        if status is self.status:
            raise TaskStateError(f"task is already in {status.value}")
        if status not in _ALLOWED_TRANSITIONS[self.status]:
            raise TaskStateError(f"illegal task transition: {self.status.value} -> {status.value}")
        if status in _TERMINAL_STATUSES and self.current_attempt is not None:
            raise TaskStateError(
                "active attempt must be finished before a terminal task transition"
            )
        return replace(
            self,
            status=status,
            updated_at=updated_at,
            blocker=blocker,
            failure=failure,
        )

    def add_evidence(self, item: EvidenceRef, *, updated_at: str) -> TaskState:
        self._require_non_terminal()
        return replace(self, evidence=(*self.evidence, item), updated_at=updated_at)

    def add_plan_revision(self, item: PlanRevision, *, updated_at: str) -> TaskState:
        self._require_non_terminal()
        return replace(self, plan_revisions=(*self.plan_revisions, item), updated_at=updated_at)

    def revise_criterion(
        self,
        item: AcceptanceCriterion,
        *,
        updated_at: str,
    ) -> TaskState:
        self._require_non_terminal()
        current: AcceptanceCriterion | None = None
        revised: list[AcceptanceCriterion] = []
        for criterion in self.acceptance_criteria:
            if criterion.criterion_id == item.criterion_id:
                current = criterion
                revised.append(item)
            else:
                revised.append(criterion)
        if current is None:
            raise TaskStateError(f"unknown acceptance criterion: {item.criterion_id}")
        if item.revision != current.revision + 1:
            raise TaskStateError("criterion revisions must increment by exactly one")
        if item.result is not CriterionResult.UNKNOWN or item.evidence_ids:
            raise TaskStateError("new criterion revision must start unverified")
        return replace(
            self,
            acceptance_criteria=tuple(revised),
            criterion_history=(*self.criterion_history, current),
            updated_at=updated_at,
        )

    def set_criterion_result(
        self,
        criterion_id: str,
        result: CriterionResult,
        *,
        evidence_ids: tuple[str, ...],
        updated_at: str,
    ) -> TaskState:
        self._require_non_terminal()
        replacement: AcceptanceCriterion | None = None
        items: list[AcceptanceCriterion] = []
        for criterion in self.acceptance_criteria:
            if criterion.criterion_id == criterion_id:
                replacement = replace(criterion, result=result, evidence_ids=evidence_ids)
                items.append(replacement)
            else:
                items.append(criterion)
        if replacement is None:
            raise TaskStateError(f"unknown acceptance criterion: {criterion_id}")
        return replace(self, acceptance_criteria=tuple(items), updated_at=updated_at)

    def start_attempt(
        self,
        *,
        attempt_id: str,
        plan_revision: int,
        started_at: str,
        intended_scope: tuple[str, ...] = (),
    ) -> TaskState:
        self._require_non_terminal()
        if self.status is not TaskStatus.EXECUTING:
            raise TaskStateError("attempts can start only while task is executing")
        if self.current_attempt is not None:
            raise TaskStateError("cannot start a new attempt while another is in progress")
        if len(self.attempts) >= self.max_attempts:
            raise TaskStateError("starting another attempt exceeds max_attempts")
        attempt = AttemptRecord(
            attempt_number=len(self.attempts) + 1,
            attempt_id=attempt_id,
            plan_revision=plan_revision,
            started_at=started_at,
            finished_at=None,
            status=AttemptStatus.IN_PROGRESS,
            intended_scope=intended_scope,
        )
        return replace(self, attempts=(*self.attempts, attempt), updated_at=started_at)

    def record_attempt_progress(
        self,
        *,
        attempt_id: str,
        updated_at: str,
        tool_outcome: ToolOutcome | None = None,
        changed_resources: tuple[str, ...] = (),
        diff_evidence_ids: tuple[str, ...] = (),
    ) -> TaskState:
        """Append durable progress to the current attempt without finishing it."""
        self._require_non_terminal()
        current = self.current_attempt
        if current is None or current.attempt_id != attempt_id:
            raise TaskStateError("only the current in-progress attempt can record progress")
        outcomes = current.tool_outcomes
        if tool_outcome is not None:
            outcomes = (*outcomes, tool_outcome)
        changed = tuple(dict.fromkeys((*current.changed_resources, *changed_resources)))
        diff_ids = tuple(dict.fromkeys((*current.diff_evidence_ids, *diff_evidence_ids)))
        progressed = replace(
            current,
            changed_resources=changed,
            tool_outcomes=outcomes,
            diff_evidence_ids=diff_ids,
        )
        return replace(
            self,
            attempts=(*self.attempts[:-1], progressed),
            updated_at=updated_at,
        )

    def finish_attempt(
        self,
        *,
        attempt_id: str,
        finished_at: str,
        status: AttemptStatus,
        changed_resources: tuple[str, ...] = (),
        tool_outcomes: tuple[ToolOutcome, ...] = (),
        diff_evidence_ids: tuple[str, ...] = (),
        verification_results: tuple[CriterionVerification, ...] = (),
        failure_diagnosis: str | None = None,
    ) -> TaskState:
        self._require_non_terminal()
        current = self.current_attempt
        if current is None or current.attempt_id != attempt_id:
            raise TaskStateError("only the current in-progress attempt can be finished")
        if status is AttemptStatus.IN_PROGRESS:
            raise TaskStateError("finished attempt requires a terminal attempt status")
        finished = replace(
            current,
            finished_at=finished_at,
            status=status,
            changed_resources=changed_resources,
            tool_outcomes=tool_outcomes,
            diff_evidence_ids=diff_evidence_ids,
            verification_results=verification_results,
            failure_diagnosis=failure_diagnosis,
        )
        return replace(self, attempts=(*self.attempts[:-1], finished), updated_at=finished_at)

    def add_mutation_resolution(
        self,
        item: MutationResolution,
        *,
        updated_at: str,
    ) -> TaskState:
        self._require_non_terminal()
        return replace(
            self,
            mutation_resolutions=(*self.mutation_resolutions, item),
            updated_at=updated_at,
        )

    def to_dict(self) -> dict[str, object]:
        from ._state_codec import task_state_to_dict

        return task_state_to_dict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, value: object) -> TaskState:
        from ._state_codec import task_state_from_dict

        return task_state_from_dict(value)

    @classmethod
    def from_json(cls, payload: str) -> TaskState:
        try:
            value: object = json.loads(payload)
        except (json.JSONDecodeError, TypeError) as exc:
            raise TaskStateError("task state is not valid JSON") from exc
        return cls.from_dict(value)


__all__ = [
    "MAX_EVIDENCE_SUMMARY_CHARS",
    "MAX_FAILURE_DIAGNOSIS_CHARS",
    "MAX_TASK_FAILURE_SUMMARY_CHARS",
    "MAX_TOOL_DIAGNOSTIC_CHARS",
    "TASK_STATE_SCHEMA_VERSION",
    "AcceptanceCriterion",
    "AttemptRecord",
    "AttemptStatus",
    "Blocker",
    "BlockerKind",
    "CriterionResult",
    "CriterionVerification",
    "EvidenceKind",
    "EvidenceRef",
    "FailureKind",
    "MutationResolution",
    "MutationState",
    "PlanRevision",
    "Retryability",
    "TaskFailure",
    "TaskFailureKind",
    "TaskState",
    "TaskStateError",
    "TaskStatus",
    "ToolOutcome",
    "ToolOutcomeStatus",
    "VerificationKind",
]
