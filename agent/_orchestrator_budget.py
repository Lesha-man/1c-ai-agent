from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, replace
from datetime import datetime

from .retry import CorrectiveAction
from .state import EvidenceKind, EvidenceRef, TaskState, TaskStateError

_BUDGET_SOURCE = "agent.orchestrator.repair-budget"
_MODEL_TURN_SOURCE = "agent.orchestrator.repair-model-turn"
_VERIFICATION_RERUN_SOURCE = "agent.orchestrator.verification-rerun"
_TIME_BUDGET_YIELD_SOURCE = "agent.orchestrator.repair-time-budget-yield"


@dataclass(frozen=True, slots=True)
class RepairBudget:
    started_at: str
    started_epoch_seconds: float
    max_model_turns: int
    max_loop_seconds: float


def _ensure_repair_budget(
    state: TaskState,
    *,
    max_model_turns: int,
    max_loop_seconds: float,
    now: str,
) -> tuple[TaskState, RepairBudget]:
    existing = tuple(item for item in state.evidence if item.source == _BUDGET_SOURCE)
    if len(existing) > 1:
        raise TaskStateError("task contains multiple durable repair budgets")
    if existing:
        item = existing[0]
        try:
            payload = json.loads(item.summary)
            if not isinstance(payload, dict):
                raise TypeError("budget payload must be an object")
            persisted_attempts = int(payload["max_attempts"])
            persisted_turns = int(payload["max_model_turns"])
            persisted_seconds = float(payload["max_loop_seconds"])
            started_epoch_seconds = float(
                payload.get("started_epoch_seconds", _timestamp_seconds(item.recorded_at))
            )
            resume_count = int(payload.get("resume_count", 0))
        except (KeyError, TypeError, ValueError, OverflowError, json.JSONDecodeError) as exc:
            raise TaskStateError("durable repair budget evidence is malformed") from exc
        if persisted_attempts != state.max_attempts:
            raise TaskStateError("durable repair budget disagrees with TaskState max_attempts")
        if (
            persisted_turns < 1
            or not math.isfinite(persisted_seconds)
            or persisted_seconds <= 0
            or not math.isfinite(started_epoch_seconds)
            or started_epoch_seconds <= 0
            or resume_count < 0
        ):
            raise TaskStateError("durable repair budget contains invalid limits")

        yields = tuple(item for item in state.evidence if item.source == _TIME_BUDGET_YIELD_SOURCE)
        if yields:
            started_epoch_seconds = time.time()
            payload["started_epoch_seconds"] = started_epoch_seconds
            payload["resume_count"] = resume_count + 1
            refreshed = replace(
                item,
                recorded_at=now,
                summary=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            )
            state = replace(
                state,
                evidence=tuple(
                    refreshed
                    if evidence.evidence_id == item.evidence_id
                    else evidence
                    for evidence in state.evidence
                    if evidence.source != _TIME_BUDGET_YIELD_SOURCE
                ),
                updated_at=now,
            )
        return state, RepairBudget(
            item.recorded_at if not yields else now,
            started_epoch_seconds,
            persisted_turns,
            persisted_seconds,
        )

    started_epoch_seconds = time.time()
    payload = json.dumps(
        {
            "max_attempts": state.max_attempts,
            "max_loop_seconds": max_loop_seconds,
            "max_model_turns": max_model_turns,
            "started_epoch_seconds": started_epoch_seconds,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    evidence_id = "repair-budget:" + _stable_id(state.task_id)
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        kind=EvidenceKind.IMPLEMENTATION,
        source=_BUDGET_SOURCE,
        recorded_at=now,
        summary=payload,
        artifact_ref="task-state:repair-budget",
    )
    return (
        state.add_evidence(evidence, updated_at=now),
        RepairBudget(now, started_epoch_seconds, max_model_turns, max_loop_seconds),
    )


def _record_repair_time_budget_yield(state: TaskState, *, now: str) -> TaskState:
    index = 1 + sum(item.source == _TIME_BUDGET_YIELD_SOURCE for item in state.evidence)
    evidence = EvidenceRef(
        evidence_id=f"repair-time-budget-yield:{_stable_id(state.task_id)}:{index}",
        kind=EvidenceKind.IMPLEMENTATION,
        source=_TIME_BUDGET_YIELD_SOURCE,
        recorded_at=now,
        summary="repair loop yielded after exhausting its wall-time budget; refresh time on resume",
        artifact_ref="task-state:repair-time-budget-yield",
    )
    return state.add_evidence(evidence, updated_at=now)


def _record_repair_turn(
    state: TaskState,
    action: CorrectiveAction,
    *,
    now: str,
) -> TaskState:
    index = _repair_turns_used(state) + 1
    evidence = EvidenceRef(
        evidence_id=f"repair-model-turn:{_stable_id(state.task_id)}:{index}",
        kind=EvidenceKind.IMPLEMENTATION,
        source=_MODEL_TURN_SOURCE,
        recorded_at=now,
        summary=json.dumps(
            {
                "decision": action.decision.value,
                "failure_signature": action.failure_signature,
                "verification_only": action.verification_only,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        artifact_ref=f"task-state:repair-model-turn:{index}",
    )
    return state.add_evidence(evidence, updated_at=now)


def _record_verification_rerun(
    state: TaskState,
    action: CorrectiveAction,
    *,
    now: str,
) -> TaskState:
    index = _verification_reruns_used(state) + 1
    evidence = EvidenceRef(
        evidence_id=f"verification-rerun:{_stable_id(state.task_id)}:{index}",
        kind=EvidenceKind.IMPLEMENTATION,
        source=_VERIFICATION_RERUN_SOURCE,
        recorded_at=now,
        summary=(
            f"failure_signature={action.failure_signature}; "
            "explicit model-justified verification-only rerun"
        ),
        artifact_ref=f"task-state:verification-rerun:{index}",
    )
    return state.add_evidence(evidence, updated_at=now)


def _repair_turns_used(state: TaskState) -> int:
    return sum(item.source == _MODEL_TURN_SOURCE for item in state.evidence)


def _verification_reruns_used(state: TaskState) -> int:
    return sum(item.source == _VERIFICATION_RERUN_SOURCE for item in state.evidence)


def _elapsed_seconds(started_at: str, now: str) -> float:
    return max(0.0, _timestamp_seconds(now) - _timestamp_seconds(started_at))


def _timestamp_seconds(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def _stable_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
