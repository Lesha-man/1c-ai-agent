from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import TypeVar

TASK_STATE_SCHEMA_VERSION = 1


class TaskStateError(ValueError):
    """Task state is malformed or violates a lifecycle invariant."""


class TaskStatus(StrEnum):
    CREATED = "created"
    DISCOVERING = "discovering"
    PLANNING = "planning"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    NEEDS_HUMAN = "needs-human"
    UNSUPPORTED = "unsupported"


class CriterionResult(StrEnum):
    UNKNOWN = "unknown"
    PASSED = "passed"
    FAILED = "failed"
    BLOCKED = "blocked"
    UNSUPPORTED = "unsupported"


class VerificationKind(StrEnum):
    SOURCE = "source"
    STATIC = "static"
    DESIGNER = "designer"
    DATABASE = "database"
    ENTERPRISE = "enterprise"
    CUSTOM = "custom"


class EvidenceKind(StrEnum):
    IMPLEMENTATION = "implementation"
    ACCEPTANCE = "acceptance"


class AttemptStatus(StrEnum):
    IN_PROGRESS = "in-progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ToolOutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class MutationState(StrEnum):
    NOT_APPLICABLE = "not-applicable"
    NOT_RUN = "not-run"
    KNOWN_SUCCEEDED = "known-succeeded"
    KNOWN_FAILED = "known-failed"
    UNKNOWN = "unknown"


class BlockerKind(StrEnum):
    UNSUPPORTED_CAPABILITY = "unsupported-capability"
    MISSING_PREREQUISITE = "missing-prerequisite"
    AMBIGUOUS_REQUIREMENT = "ambiguous-requirement"
    EXTERNAL_DEPENDENCY = "external-dependency"
    REPEATED_FAILURE = "repeated-failure"
    SAFETY_BOUNDARY = "safety-boundary"


_BLOCKING_STATUSES = {
    TaskStatus.BLOCKED,
    TaskStatus.NEEDS_HUMAN,
    TaskStatus.UNSUPPORTED,
}

_TERMINAL_STATUSES = {
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
    TaskStatus.UNSUPPORTED,
}

_ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.DISCOVERING: frozenset(
        {
            TaskStatus.PLANNING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.PLANNING: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.EXECUTING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.EXECUTING: frozenset(
        {
            TaskStatus.VERIFYING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.VERIFYING: frozenset(
        {
            TaskStatus.COMPLETED,
            TaskStatus.RETRYING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.RETRYING: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.EXECUTING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.BLOCKED: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.EXECUTING,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.NEEDS_HUMAN,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.NEEDS_HUMAN: frozenset(
        {
            TaskStatus.DISCOVERING,
            TaskStatus.PLANNING,
            TaskStatus.FAILED,
            TaskStatus.BLOCKED,
            TaskStatus.CANCELLED,
            TaskStatus.UNSUPPORTED,
        }
    ),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.UNSUPPORTED: frozenset(),
}


def _require_text(value: str, field_name: str) -> None:
    if not value or value.isspace():
        raise TaskStateError(f"{field_name} must be a non-empty string")


def _validate_timestamp(value: str, field_name: str) -> datetime:
    _require_text(value, field_name)
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise TaskStateError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise TaskStateError(f"{field_name} must include a timezone")
    return parsed


def _require_unique(values: tuple[str, ...], field_name: str) -> None:
    if len(set(values)) != len(values):
        raise TaskStateError(f"{field_name} must not contain duplicates")
    for value in values:
        _require_text(value, field_name)


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    evidence_id: str
    kind: EvidenceKind
    source: str
    recorded_at: str
    summary: str
    artifact_ref: str | None = None
    criterion_id: str | None = None
    authoritative: bool = False

    def __post_init__(self) -> None:
        _require_text(self.evidence_id, "evidence_id")
        _require_text(self.source, "evidence source")
        _require_text(self.summary, "evidence summary")
        _validate_timestamp(self.recorded_at, "evidence recorded_at")
        if self.artifact_ref is not None:
            _require_text(self.artifact_ref, "evidence artifact_ref")
        if self.kind is EvidenceKind.ACCEPTANCE:
            if self.criterion_id is None:
                raise TaskStateError("acceptance evidence must identify a criterion")
            _require_text(self.criterion_id, "criterion_id")
        elif self.criterion_id is not None:
            raise TaskStateError("implementation evidence cannot be attached to a criterion")
        if self.authoritative and self.kind is not EvidenceKind.ACCEPTANCE:
            raise TaskStateError("only acceptance evidence can be authoritative")


@dataclass(frozen=True, slots=True)
class AcceptanceCriterion:
    criterion_id: str
    revision: int
    requirement: str
    verification_kind: VerificationKind
    required: bool = True
    result: CriterionResult = CriterionResult.UNKNOWN
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.criterion_id, "criterion_id")
        if self.revision < 1:
            raise TaskStateError("criterion revision must be positive")
        _require_text(self.requirement, "criterion requirement")
        _require_unique(self.evidence_ids, "criterion evidence_ids")
        if self.result is CriterionResult.UNKNOWN and self.evidence_ids:
            raise TaskStateError("unknown criteria cannot claim result evidence")
        if self.result is not CriterionResult.UNKNOWN and not self.evidence_ids:
            raise TaskStateError("verified criterion results require evidence")


@dataclass(frozen=True, slots=True)
class CriterionVerification:
    criterion_id: str
    criterion_revision: int
    result: CriterionResult
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_text(self.criterion_id, "verification criterion_id")
        if self.criterion_revision < 1:
            raise TaskStateError("verification criterion_revision must be positive")
        if self.result is CriterionResult.UNKNOWN:
            raise TaskStateError("a recorded verification must have a concrete result")
        _require_unique(self.evidence_ids, "verification evidence_ids")
        if not self.evidence_ids:
            raise TaskStateError("a recorded verification requires evidence")


@dataclass(frozen=True, slots=True)
class PlanRevision:
    revision: int
    plan_id: str
    created_at: str
    summary: str
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise TaskStateError("plan revision must be positive")
        _require_text(self.plan_id, "plan_id")
        _validate_timestamp(self.created_at, "plan created_at")
        _require_text(self.summary, "plan summary")
        _require_unique(self.evidence_ids, "plan evidence_ids")


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    operation_id: str
    capability: str
    status: ToolOutcomeStatus
    mutation_state: MutationState
    recorded_at: str
    evidence_ids: tuple[str, ...] = ()
    diagnostic: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.operation_id, "operation_id")
        _require_text(self.capability, "capability")
        _validate_timestamp(self.recorded_at, "tool outcome recorded_at")
        _require_unique(self.evidence_ids, "tool outcome evidence_ids")
        if self.diagnostic is not None:
            _require_text(self.diagnostic, "tool outcome diagnostic")


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    attempt_number: int
    attempt_id: str
    plan_revision: int
    started_at: str
    finished_at: str | None
    status: AttemptStatus
    intended_scope: tuple[str, ...] = ()
    changed_resources: tuple[str, ...] = ()
    tool_outcomes: tuple[ToolOutcome, ...] = ()
    diff_evidence_ids: tuple[str, ...] = ()
    verification_results: tuple[CriterionVerification, ...] = ()
    failure_diagnosis: str | None = None

    def __post_init__(self) -> None:
        if self.attempt_number < 1:
            raise TaskStateError("attempt_number must be positive")
        _require_text(self.attempt_id, "attempt_id")
        if self.plan_revision < 1:
            raise TaskStateError("attempt plan_revision must be positive")
        started = _validate_timestamp(self.started_at, "attempt started_at")
        if self.finished_at is None:
            if self.status is not AttemptStatus.IN_PROGRESS:
                raise TaskStateError("unfinished attempt must be in-progress")
        else:
            finished = _validate_timestamp(self.finished_at, "attempt finished_at")
            if finished < started:
                raise TaskStateError("attempt finished_at cannot precede started_at")
            if self.status is AttemptStatus.IN_PROGRESS:
                raise TaskStateError("finished attempt cannot remain in-progress")
        _require_unique(self.intended_scope, "attempt intended_scope")
        _require_unique(self.changed_resources, "attempt changed_resources")
        _require_unique(self.diff_evidence_ids, "attempt diff_evidence_ids")
        operation_ids = tuple(item.operation_id for item in self.tool_outcomes)
        _require_unique(operation_ids, "attempt operation IDs")
        criterion_keys = tuple(
            f"{item.criterion_id}@{item.criterion_revision}" for item in self.verification_results
        )
        _require_unique(criterion_keys, "attempt verification results")
        if self.failure_diagnosis is not None:
            _require_text(self.failure_diagnosis, "failure_diagnosis")


@dataclass(frozen=True, slots=True)
class Blocker:
    kind: BlockerKind
    summary: str
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.summary, "blocker summary")
        _require_unique(self.evidence_ids, "blocker evidence_ids")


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
    plan_revisions: tuple[PlanRevision, ...] = ()
    attempts: tuple[AttemptRecord, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    blocker: Blocker | None = None

    def __post_init__(self) -> None:
        self._validate_invariants()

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

    def transition(
        self,
        status: TaskStatus,
        *,
        updated_at: str,
        blocker: Blocker | None = None,
    ) -> TaskState:
        if status is self.status:
            raise TaskStateError(f"task is already in {status.value}")
        if status not in _ALLOWED_TRANSITIONS[self.status]:
            raise TaskStateError(f"illegal task transition: {self.status.value} -> {status.value}")
        return replace(self, status=status, updated_at=updated_at, blocker=blocker)

    def add_evidence(self, item: EvidenceRef, *, updated_at: str) -> TaskState:
        return replace(self, evidence=(*self.evidence, item), updated_at=updated_at)

    def add_plan_revision(self, item: PlanRevision, *, updated_at: str) -> TaskState:
        return replace(self, plan_revisions=(*self.plan_revisions, item), updated_at=updated_at)

    def set_criterion_result(
        self,
        criterion_id: str,
        result: CriterionResult,
        *,
        evidence_ids: tuple[str, ...],
        updated_at: str,
    ) -> TaskState:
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
        if self.status is not TaskStatus.EXECUTING:
            raise TaskStateError("attempts can start only while task is executing")
        if self.current_attempt is not None:
            raise TaskStateError("cannot start a new attempt while another is in progress")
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

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "goal": self.goal,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status.value,
            "max_attempts": self.max_attempts,
            "acceptance_criteria": [_criterion_to_dict(item) for item in self.acceptance_criteria],
            "plan_revisions": [_plan_to_dict(item) for item in self.plan_revisions],
            "attempts": [_attempt_to_dict(item) for item in self.attempts],
            "evidence": [_evidence_to_dict(item) for item in self.evidence],
            "blocker": None if self.blocker is None else _blocker_to_dict(self.blocker),
        }

    def to_json(self) -> str:
        return json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_dict(cls, value: object) -> TaskState:
        data = _mapping(value, "task state")
        _exact_keys(
            data,
            {
                "schema_version",
                "task_id",
                "goal",
                "created_at",
                "updated_at",
                "status",
                "max_attempts",
                "acceptance_criteria",
                "plan_revisions",
                "attempts",
                "evidence",
                "blocker",
            },
            "task state",
        )
        schema_version = _integer(data["schema_version"], "schema_version")
        if schema_version != TASK_STATE_SCHEMA_VERSION:
            raise TaskStateError(
                f"unsupported task state schema version: {schema_version}; "
                f"expected {TASK_STATE_SCHEMA_VERSION}"
            )
        blocker_value = data["blocker"]
        return cls(
            schema_version=schema_version,
            task_id=_string(data["task_id"], "task_id"),
            goal=_string(data["goal"], "goal"),
            created_at=_string(data["created_at"], "created_at"),
            updated_at=_string(data["updated_at"], "updated_at"),
            status=_enum(TaskStatus, data["status"], "status"),
            max_attempts=_integer(data["max_attempts"], "max_attempts"),
            acceptance_criteria=tuple(
                _criterion_from_dict(item)
                for item in _list(data["acceptance_criteria"], "acceptance_criteria")
            ),
            plan_revisions=tuple(
                _plan_from_dict(item) for item in _list(data["plan_revisions"], "plan_revisions")
            ),
            attempts=tuple(
                _attempt_from_dict(item) for item in _list(data["attempts"], "attempts")
            ),
            evidence=tuple(
                _evidence_from_dict(item) for item in _list(data["evidence"], "evidence")
            ),
            blocker=None if blocker_value is None else _blocker_from_dict(blocker_value),
        )

    @classmethod
    def from_json(cls, payload: str) -> TaskState:
        try:
            value: object = json.loads(payload)
        except (json.JSONDecodeError, TypeError) as exc:
            raise TaskStateError("task state is not valid JSON") from exc
        return cls.from_dict(value)

    def _validate_invariants(self) -> None:
        if self.schema_version != TASK_STATE_SCHEMA_VERSION:
            raise TaskStateError(
                f"unsupported task state schema version: {self.schema_version}; "
                f"expected {TASK_STATE_SCHEMA_VERSION}"
            )
        _require_text(self.task_id, "task_id")
        _require_text(self.goal, "goal")
        created = _validate_timestamp(self.created_at, "created_at")
        updated = _validate_timestamp(self.updated_at, "updated_at")
        if updated < created:
            raise TaskStateError("updated_at cannot precede created_at")
        if self.max_attempts < 1:
            raise TaskStateError("max_attempts must be positive")
        if len(self.attempts) > self.max_attempts:
            raise TaskStateError("attempt history exceeds max_attempts")

        criterion_ids = tuple(item.criterion_id for item in self.acceptance_criteria)
        _require_unique(criterion_ids, "acceptance criterion IDs")
        evidence_ids = tuple(item.evidence_id for item in self.evidence)
        _require_unique(evidence_ids, "evidence IDs")
        evidence_by_id = {item.evidence_id: item for item in self.evidence}

        plan_revisions = tuple(item.revision for item in self.plan_revisions)
        if plan_revisions != tuple(range(1, len(self.plan_revisions) + 1)):
            raise TaskStateError("plan revisions must be contiguous and ordered from 1")
        plan_ids = tuple(item.plan_id for item in self.plan_revisions)
        _require_unique(plan_ids, "plan IDs")
        for plan in self.plan_revisions:
            _require_evidence_refs(plan.evidence_ids, evidence_by_id, "plan")

        for criterion in self.acceptance_criteria:
            _require_evidence_refs(criterion.evidence_ids, evidence_by_id, "criterion")
            if criterion.result is CriterionResult.PASSED:
                matching = [
                    evidence_by_id[evidence_id]
                    for evidence_id in criterion.evidence_ids
                    if evidence_by_id[evidence_id].kind is EvidenceKind.ACCEPTANCE
                    and evidence_by_id[evidence_id].criterion_id == criterion.criterion_id
                    and evidence_by_id[evidence_id].authoritative
                ]
                if not matching:
                    raise TaskStateError(
                        f"passed criterion {criterion.criterion_id} requires authoritative "
                        "acceptance evidence"
                    )

        attempt_ids = tuple(item.attempt_id for item in self.attempts)
        _require_unique(attempt_ids, "attempt IDs")
        for index, attempt in enumerate(self.attempts, start=1):
            if attempt.attempt_number != index:
                raise TaskStateError("attempt numbers must be contiguous and ordered from 1")
            if attempt.plan_revision > len(self.plan_revisions):
                raise TaskStateError(
                    f"attempt {attempt.attempt_id} references unknown plan revision "
                    f"{attempt.plan_revision}"
                )
            if attempt.status is AttemptStatus.IN_PROGRESS and index != len(self.attempts):
                raise TaskStateError("only the latest attempt may be in progress")
            _require_evidence_refs(attempt.diff_evidence_ids, evidence_by_id, "attempt diff")
            for outcome in attempt.tool_outcomes:
                _require_evidence_refs(
                    outcome.evidence_ids,
                    evidence_by_id,
                    f"tool outcome {outcome.operation_id}",
                )
            for verification in attempt.verification_results:
                referenced_criterion = next(
                    (
                        item
                        for item in self.acceptance_criteria
                        if item.criterion_id == verification.criterion_id
                    ),
                    None,
                )
                if (
                    referenced_criterion is None
                    or referenced_criterion.revision != verification.criterion_revision
                ):
                    raise TaskStateError(
                        f"attempt verification references unknown criterion revision "
                        f"{verification.criterion_id}@{verification.criterion_revision}"
                    )
                _require_evidence_refs(
                    verification.evidence_ids,
                    evidence_by_id,
                    f"verification {verification.criterion_id}",
                )

        if self.status in _BLOCKING_STATUSES:
            if self.blocker is None:
                raise TaskStateError(f"{self.status.value} task requires blocker details")
        elif self.blocker is not None:
            raise TaskStateError("blocker details are allowed only for blocked task states")
        if self.blocker is not None:
            _require_evidence_refs(self.blocker.evidence_ids, evidence_by_id, "blocker")

        if self.status is TaskStatus.COMPLETED:
            if self.current_attempt is not None:
                raise TaskStateError("completed task cannot have an in-progress attempt")
            incomplete = [
                item.criterion_id
                for item in self.acceptance_criteria
                if item.required and item.result is not CriterionResult.PASSED
            ]
            if incomplete:
                raise TaskStateError(
                    "completed task has required criteria without PASS: " + ", ".join(incomplete)
                )
            if any(
                outcome.mutation_state is MutationState.UNKNOWN
                for attempt in self.attempts
                for outcome in attempt.tool_outcomes
            ):
                raise TaskStateError(
                    "completed task cannot contain unresolved unknown mutation state"
                )


def _require_evidence_refs(
    evidence_ids: tuple[str, ...],
    evidence_by_id: Mapping[str, EvidenceRef],
    owner: str,
) -> None:
    missing = [item for item in evidence_ids if item not in evidence_by_id]
    if missing:
        raise TaskStateError(f"{owner} references unknown evidence: {', '.join(missing)}")


EnumT = TypeVar("EnumT", bound=StrEnum)


def _enum(enum_type: type[EnumT], value: object, field_name: str) -> EnumT:
    raw = _string(value, field_name)
    try:
        return enum_type(raw)
    except ValueError as exc:
        raise TaskStateError(f"{field_name} has unsupported value: {raw}") from exc


def _mapping(value: object, field_name: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise TaskStateError(f"{field_name} must be an object")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise TaskStateError(f"{field_name} keys must be strings")
        result[key] = item
    return result


def _list(value: object, field_name: str) -> list[object]:
    if not isinstance(value, list):
        raise TaskStateError(f"{field_name} must be an array")
    return list(value)


def _string(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise TaskStateError(f"{field_name} must be a string")
    return value


def _optional_string(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _string(value, field_name)


def _integer(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TaskStateError(f"{field_name} must be an integer")
    return value


def _boolean(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TaskStateError(f"{field_name} must be a boolean")
    return value


def _string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    return tuple(_string(item, field_name) for item in _list(value, field_name))


def _exact_keys(data: Mapping[str, object], expected: set[str], field_name: str) -> None:
    actual = set(data)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        details: list[str] = []
        if missing:
            details.append(f"missing={missing}")
        if extra:
            details.append(f"extra={extra}")
        raise TaskStateError(f"{field_name} has unexpected shape: {', '.join(details)}")


def _evidence_to_dict(item: EvidenceRef) -> dict[str, object]:
    return {
        "evidence_id": item.evidence_id,
        "kind": item.kind.value,
        "source": item.source,
        "recorded_at": item.recorded_at,
        "summary": item.summary,
        "artifact_ref": item.artifact_ref,
        "criterion_id": item.criterion_id,
        "authoritative": item.authoritative,
    }


def _evidence_from_dict(value: object) -> EvidenceRef:
    data = _mapping(value, "evidence")
    _exact_keys(
        data,
        {
            "evidence_id",
            "kind",
            "source",
            "recorded_at",
            "summary",
            "artifact_ref",
            "criterion_id",
            "authoritative",
        },
        "evidence",
    )
    return EvidenceRef(
        evidence_id=_string(data["evidence_id"], "evidence_id"),
        kind=_enum(EvidenceKind, data["kind"], "evidence kind"),
        source=_string(data["source"], "evidence source"),
        recorded_at=_string(data["recorded_at"], "evidence recorded_at"),
        summary=_string(data["summary"], "evidence summary"),
        artifact_ref=_optional_string(data["artifact_ref"], "evidence artifact_ref"),
        criterion_id=_optional_string(data["criterion_id"], "criterion_id"),
        authoritative=_boolean(data["authoritative"], "evidence authoritative"),
    )


def _criterion_to_dict(item: AcceptanceCriterion) -> dict[str, object]:
    return {
        "criterion_id": item.criterion_id,
        "revision": item.revision,
        "requirement": item.requirement,
        "verification_kind": item.verification_kind.value,
        "required": item.required,
        "result": item.result.value,
        "evidence_ids": list(item.evidence_ids),
    }


def _criterion_from_dict(value: object) -> AcceptanceCriterion:
    data = _mapping(value, "acceptance criterion")
    _exact_keys(
        data,
        {
            "criterion_id",
            "revision",
            "requirement",
            "verification_kind",
            "required",
            "result",
            "evidence_ids",
        },
        "acceptance criterion",
    )
    return AcceptanceCriterion(
        criterion_id=_string(data["criterion_id"], "criterion_id"),
        revision=_integer(data["revision"], "criterion revision"),
        requirement=_string(data["requirement"], "criterion requirement"),
        verification_kind=_enum(
            VerificationKind,
            data["verification_kind"],
            "criterion verification_kind",
        ),
        required=_boolean(data["required"], "criterion required"),
        result=_enum(CriterionResult, data["result"], "criterion result"),
        evidence_ids=_string_tuple(data["evidence_ids"], "criterion evidence_ids"),
    )


def _verification_to_dict(item: CriterionVerification) -> dict[str, object]:
    return {
        "criterion_id": item.criterion_id,
        "criterion_revision": item.criterion_revision,
        "result": item.result.value,
        "evidence_ids": list(item.evidence_ids),
    }


def _verification_from_dict(value: object) -> CriterionVerification:
    data = _mapping(value, "criterion verification")
    _exact_keys(
        data,
        {"criterion_id", "criterion_revision", "result", "evidence_ids"},
        "criterion verification",
    )
    return CriterionVerification(
        criterion_id=_string(data["criterion_id"], "verification criterion_id"),
        criterion_revision=_integer(
            data["criterion_revision"],
            "verification criterion_revision",
        ),
        result=_enum(CriterionResult, data["result"], "verification result"),
        evidence_ids=_string_tuple(data["evidence_ids"], "verification evidence_ids"),
    )


def _plan_to_dict(item: PlanRevision) -> dict[str, object]:
    return {
        "revision": item.revision,
        "plan_id": item.plan_id,
        "created_at": item.created_at,
        "summary": item.summary,
        "evidence_ids": list(item.evidence_ids),
    }


def _plan_from_dict(value: object) -> PlanRevision:
    data = _mapping(value, "plan revision")
    _exact_keys(
        data,
        {"revision", "plan_id", "created_at", "summary", "evidence_ids"},
        "plan revision",
    )
    return PlanRevision(
        revision=_integer(data["revision"], "plan revision"),
        plan_id=_string(data["plan_id"], "plan_id"),
        created_at=_string(data["created_at"], "plan created_at"),
        summary=_string(data["summary"], "plan summary"),
        evidence_ids=_string_tuple(data["evidence_ids"], "plan evidence_ids"),
    )


def _tool_outcome_to_dict(item: ToolOutcome) -> dict[str, object]:
    return {
        "operation_id": item.operation_id,
        "capability": item.capability,
        "status": item.status.value,
        "mutation_state": item.mutation_state.value,
        "recorded_at": item.recorded_at,
        "evidence_ids": list(item.evidence_ids),
        "diagnostic": item.diagnostic,
    }


def _tool_outcome_from_dict(value: object) -> ToolOutcome:
    data = _mapping(value, "tool outcome")
    _exact_keys(
        data,
        {
            "operation_id",
            "capability",
            "status",
            "mutation_state",
            "recorded_at",
            "evidence_ids",
            "diagnostic",
        },
        "tool outcome",
    )
    return ToolOutcome(
        operation_id=_string(data["operation_id"], "operation_id"),
        capability=_string(data["capability"], "capability"),
        status=_enum(ToolOutcomeStatus, data["status"], "tool outcome status"),
        mutation_state=_enum(MutationState, data["mutation_state"], "mutation_state"),
        recorded_at=_string(data["recorded_at"], "tool outcome recorded_at"),
        evidence_ids=_string_tuple(data["evidence_ids"], "tool outcome evidence_ids"),
        diagnostic=_optional_string(data["diagnostic"], "tool outcome diagnostic"),
    )


def _attempt_to_dict(item: AttemptRecord) -> dict[str, object]:
    return {
        "attempt_number": item.attempt_number,
        "attempt_id": item.attempt_id,
        "plan_revision": item.plan_revision,
        "started_at": item.started_at,
        "finished_at": item.finished_at,
        "status": item.status.value,
        "intended_scope": list(item.intended_scope),
        "changed_resources": list(item.changed_resources),
        "tool_outcomes": [_tool_outcome_to_dict(outcome) for outcome in item.tool_outcomes],
        "diff_evidence_ids": list(item.diff_evidence_ids),
        "verification_results": [
            _verification_to_dict(result) for result in item.verification_results
        ],
        "failure_diagnosis": item.failure_diagnosis,
    }


def _attempt_from_dict(value: object) -> AttemptRecord:
    data = _mapping(value, "attempt")
    _exact_keys(
        data,
        {
            "attempt_number",
            "attempt_id",
            "plan_revision",
            "started_at",
            "finished_at",
            "status",
            "intended_scope",
            "changed_resources",
            "tool_outcomes",
            "diff_evidence_ids",
            "verification_results",
            "failure_diagnosis",
        },
        "attempt",
    )
    return AttemptRecord(
        attempt_number=_integer(data["attempt_number"], "attempt_number"),
        attempt_id=_string(data["attempt_id"], "attempt_id"),
        plan_revision=_integer(data["plan_revision"], "attempt plan_revision"),
        started_at=_string(data["started_at"], "attempt started_at"),
        finished_at=_optional_string(data["finished_at"], "attempt finished_at"),
        status=_enum(AttemptStatus, data["status"], "attempt status"),
        intended_scope=_string_tuple(data["intended_scope"], "attempt intended_scope"),
        changed_resources=_string_tuple(
            data["changed_resources"],
            "attempt changed_resources",
        ),
        tool_outcomes=tuple(
            _tool_outcome_from_dict(item) for item in _list(data["tool_outcomes"], "tool_outcomes")
        ),
        diff_evidence_ids=_string_tuple(
            data["diff_evidence_ids"],
            "attempt diff_evidence_ids",
        ),
        verification_results=tuple(
            _verification_from_dict(item)
            for item in _list(data["verification_results"], "verification_results")
        ),
        failure_diagnosis=_optional_string(
            data["failure_diagnosis"],
            "failure_diagnosis",
        ),
    )


def _blocker_to_dict(item: Blocker) -> dict[str, object]:
    return {
        "kind": item.kind.value,
        "summary": item.summary,
        "evidence_ids": list(item.evidence_ids),
    }


def _blocker_from_dict(value: object) -> Blocker:
    data = _mapping(value, "blocker")
    _exact_keys(data, {"kind", "summary", "evidence_ids"}, "blocker")
    return Blocker(
        kind=_enum(BlockerKind, data["kind"], "blocker kind"),
        summary=_string(data["summary"], "blocker summary"),
        evidence_ids=_string_tuple(data["evidence_ids"], "blocker evidence_ids"),
    )
