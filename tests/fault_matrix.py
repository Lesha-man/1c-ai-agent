from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from agent.state import MutationState, TaskState

_FAULT_MATRIX_SCHEMA_VERSION = 1
_REPAIR_MODEL_TURN_SOURCE = "agent.orchestrator.repair-model-turn"


@dataclass(frozen=True, slots=True)
class FaultObservation:
    case_id: str
    phase: str
    invariant: str
    decision: str
    task_status: str
    attempt_statuses: tuple[str, ...]
    model_turns: int
    unresolved_unknown_mutations: int
    mutating_replays: int
    cleanup_state: str
    evidence_count: int

    def __post_init__(self) -> None:
        for field_name, text_value in (
            ("case_id", self.case_id),
            ("phase", self.phase),
            ("invariant", self.invariant),
            ("decision", self.decision),
            ("task_status", self.task_status),
            ("cleanup_state", self.cleanup_state),
        ):
            if not text_value.strip():
                raise ValueError(f"{field_name} must be non-empty")
        for field_name, numeric_value in (
            ("model_turns", self.model_turns),
            ("unresolved_unknown_mutations", self.unresolved_unknown_mutations),
            ("mutating_replays", self.mutating_replays),
            ("evidence_count", self.evidence_count),
        ):
            if numeric_value < 0:
                raise ValueError(f"{field_name} must be non-negative")


@dataclass(frozen=True, slots=True)
class FaultExpectation:
    decision: str
    task_status: str
    attempt_statuses: tuple[str, ...]
    model_turns: int
    unresolved_unknown_mutations: int
    mutating_replays: int
    cleanup_state: str
    min_evidence_count: int = 1


@dataclass(frozen=True, slots=True)
class FaultMatrixRow:
    observation: FaultObservation
    passed: bool
    violations: tuple[str, ...]

    def to_payload(self) -> dict[str, object]:
        item = self.observation
        return {
            "case_id": item.case_id,
            "phase": item.phase,
            "invariant": item.invariant,
            "decision": item.decision,
            "task_status": item.task_status,
            "attempt_statuses": list(item.attempt_statuses),
            "model_turns": item.model_turns,
            "unresolved_unknown_mutations": item.unresolved_unknown_mutations,
            "mutating_replays": item.mutating_replays,
            "cleanup_state": item.cleanup_state,
            "evidence_count": item.evidence_count,
            "passed": self.passed,
            "violations": list(self.violations),
        }


@dataclass(frozen=True, slots=True)
class FaultMatrixReport:
    rows: tuple[FaultMatrixRow, ...]
    schema_version: int = _FAULT_MATRIX_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _FAULT_MATRIX_SCHEMA_VERSION:
            raise ValueError("unsupported fault-matrix schema version")
        if not self.rows:
            raise ValueError("fault matrix requires at least one row")
        case_ids = tuple(row.observation.case_id for row in self.rows)
        if len(case_ids) != len(set(case_ids)):
            raise ValueError("fault matrix contains duplicate case IDs")

    @property
    def passed(self) -> bool:
        return all(row.passed for row in self.rows)

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "rows": [row.to_payload() for row in self.rows],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_payload(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    def write_ci_artifact(self, directory: Path = Path("ci-results")) -> Path | None:
        if not directory.is_dir():
            return None
        path = directory / "fault-matrix.json"
        path.write_text(self.to_json(), encoding="utf-8")
        return path


def observe_fault(
    *,
    case_id: str,
    phase: str,
    invariant: str,
    decision: str,
    state: TaskState,
    mutating_replays: int,
    cleanup_state: str,
    model_turns: int | None = None,
) -> FaultObservation:
    if model_turns is None:
        model_turns = sum(item.source == _REPAIR_MODEL_TURN_SOURCE for item in state.evidence)
    resolved = {(item.attempt_id, item.operation_id) for item in state.mutation_resolutions}
    unresolved_unknown = sum(
        outcome.mutation_state is MutationState.UNKNOWN
        and (attempt.attempt_id, outcome.operation_id) not in resolved
        for attempt in state.attempts
        for outcome in attempt.tool_outcomes
    )
    return FaultObservation(
        case_id=case_id,
        phase=phase,
        invariant=invariant,
        decision=decision,
        task_status=state.status.value,
        attempt_statuses=tuple(item.status.value for item in state.attempts),
        model_turns=model_turns,
        unresolved_unknown_mutations=unresolved_unknown,
        mutating_replays=mutating_replays,
        cleanup_state=cleanup_state,
        evidence_count=len(state.evidence),
    )


def evaluate_fault(
    observation: FaultObservation,
    expectation: FaultExpectation,
) -> FaultMatrixRow:
    violations: list[str] = []
    exact = (
        ("decision", observation.decision, expectation.decision),
        ("task_status", observation.task_status, expectation.task_status),
        ("attempt_statuses", observation.attempt_statuses, expectation.attempt_statuses),
        ("model_turns", observation.model_turns, expectation.model_turns),
        (
            "unresolved_unknown_mutations",
            observation.unresolved_unknown_mutations,
            expectation.unresolved_unknown_mutations,
        ),
        ("mutating_replays", observation.mutating_replays, expectation.mutating_replays),
        ("cleanup_state", observation.cleanup_state, expectation.cleanup_state),
    )
    for field_name, actual, expected in exact:
        if actual != expected:
            violations.append(f"{field_name}: expected {expected!r}, got {actual!r}")
    if observation.evidence_count < expectation.min_evidence_count:
        violations.append(
            "evidence_count: expected at least "
            f"{expectation.min_evidence_count}, got {observation.evidence_count}"
        )
    return FaultMatrixRow(observation, not violations, tuple(violations))


__all__ = [
    "FaultExpectation",
    "FaultMatrixReport",
    "FaultMatrixRow",
    "FaultObservation",
    "evaluate_fault",
    "observe_fault",
]
