from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from tools.onec import DEFAULT_CONTROLS, OneCTools, OperationControls, Retryability
from tools.workspace import Workspace, WorkspaceError

from ._executor_types import ExecutionDecision, SourceEdit
from ._planner_types import Plan
from .executor import CodeExecutor
from .retry import (
    CorrectiveAction,
    CorrectiveDecision,
    RetryController,
    has_unresolved_unknown_mutation,
)
from .state import (
    Blocker,
    BlockerKind,
    EvidenceKind,
    EvidenceRef,
    TaskFailure,
    TaskFailureKind,
    TaskState,
    TaskStateError,
    TaskStatus,
)
from .verifier import AcceptanceVerifier, VerificationAssertion, VerificationReport

_MAX_REPAIR_MODEL_TURNS = 3
_MAX_VERIFICATION_ONLY_RERUNS = 1
_MAX_LOOP_SECONDS = 600.0
_BUDGET_SOURCE = "agent.orchestrator.repair-budget"
_MODEL_TURN_SOURCE = "agent.orchestrator.repair-model-turn"
_VERIFICATION_RERUN_SOURCE = "agent.orchestrator.verification-rerun"


@dataclass(frozen=True, slots=True)
class RepairBudget:
    started_at: str
    max_model_turns: int
    max_loop_seconds: float


class DisposableFixtureReconciler(Protocol):
    """Explicit TEST-only policy for authoritative unknown-mutation reconciliation."""

    async def reconcile(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
    ) -> TaskState: ...


class OrchestrationDecision(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    NEEDS_HUMAN = "needs_human"
    UNSUPPORTED = "unsupported"
    REPLAN_REQUIRED = "replan_required"


@dataclass(frozen=True, slots=True)
class OrchestrationResult:
    decision: OrchestrationDecision
    state: TaskState
    reason: str
    last_verification: VerificationReport | None = None


class RepairOrchestrator:
    """Bounded execute → verify → diagnose → corrective-edit → retest loop."""

    def __init__(
        self,
        tools: OneCTools,
        workspace: Workspace,
        retry: RetryController,
        *,
        max_repair_model_turns: int = _MAX_REPAIR_MODEL_TURNS,
        max_loop_seconds: float = _MAX_LOOP_SECONDS,
        disposable_fixture_reconciler: DisposableFixtureReconciler | None = None,
    ) -> None:
        if max_repair_model_turns < 1:
            raise ValueError("max_repair_model_turns must be positive")
        if max_loop_seconds <= 0:
            raise ValueError("max_loop_seconds must be positive")
        self._workspace = workspace
        self._executor = CodeExecutor(tools, workspace)
        self._verifier = AcceptanceVerifier(tools)
        self._retry = retry
        self._max_repair_model_turns = max_repair_model_turns
        self._max_loop_seconds = max_loop_seconds
        self._disposable_fixture_reconciler = disposable_fixture_reconciler

    async def run(
        self,
        state: TaskState,
        plan: Plan,
        edits: tuple[SourceEdit, ...],
        *,
        now: Callable[[], str],
        assertions: Mapping[str, VerificationAssertion] | None = None,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OrchestrationResult:
        if state.status is not TaskStatus.EXECUTING:
            raise TaskStateError("repair orchestrator requires executing TaskState")
        started = time.monotonic()
        initial_now = now()
        working, budget = _ensure_repair_budget(
            state,
            max_model_turns=self._max_repair_model_turns,
            max_loop_seconds=self._max_loop_seconds,
            now=initial_now,
        )
        next_edits = edits
        last_report: VerificationReport | None = None

        while True:
            current_now = now()
            if (
                time.monotonic() - started > budget.max_loop_seconds
                or _elapsed_seconds(budget.started_at, current_now) > budget.max_loop_seconds
            ):
                return await self._fail(
                    working,
                    "repair loop time budget exhausted",
                    now=current_now,
                    report=last_report,
                )

            attempt_id = f"{working.task_id}-attempt-{len(working.attempts) + 1}"
            execution = await self._executor.execute(
                working,
                plan,
                next_edits,
                attempt_id=attempt_id,
                now=now(),
                controls=controls,
            )
            working = execution.state
            if execution.decision is ExecutionDecision.CANCELLED:
                return OrchestrationResult(
                    OrchestrationDecision.CANCELLED,
                    working,
                    execution.reason,
                    last_report,
                )
            if execution.decision in {ExecutionDecision.BLOCKED, ExecutionDecision.UNKNOWN}:
                await self._rollback_source_baseline()
                return OrchestrationResult(
                    OrchestrationDecision.BLOCKED,
                    working,
                    execution.reason,
                    last_report,
                )
            if working.status is not TaskStatus.VERIFYING:
                return await self._fail(
                    working,
                    f"executor ended in unexpected state {working.status.value}",
                    now=now(),
                    report=last_report,
                )

            last_report = await self._verifier.verify(
                working,
                plan,
                now=now(),
                assertions=assertions,
                controls=controls,
            )
            working = last_report.state
            if last_report.completed:
                return OrchestrationResult(
                    OrchestrationDecision.COMPLETED,
                    working,
                    "all required acceptance criteria have current authoritative PASS evidence",
                    last_report,
                )

            while True:
                if _repair_turns_used(working) >= budget.max_model_turns:
                    return await self._fail(
                        working,
                        "repair model-turn budget exhausted",
                        now=now(),
                        report=last_report,
                    )
                action = await self._retry.propose(
                    working,
                    plan,
                    last_report,
                    workspace=self._workspace,
                )
                if action.decision is CorrectiveDecision.RECONCILE_REQUIRED:
                    reconciler = self._disposable_fixture_reconciler
                    if reconciler is None:
                        blocked = CorrectiveAction(
                            CorrectiveDecision.BLOCKED,
                            action.diagnosis,
                            (
                                f"{action.justification}; no explicit disposable TEST "
                                "reconciliation policy is configured"
                            ),
                            action.evidence_ids,
                            failure_signature=action.failure_signature,
                        )
                        return await self._stop_from_action(
                            working,
                            blocked,
                            now=now(),
                            report=last_report,
                        )
                    try:
                        reconciled = await reconciler.reconcile(
                            working,
                            plan,
                            now=now(),
                        )
                    except (TaskStateError, ValueError, RuntimeError) as exc:
                        blocked = CorrectiveAction(
                            CorrectiveDecision.BLOCKED,
                            "disposable TEST reconciliation failed",
                            f"disposable TEST reconciliation failed: {exc}",
                            failure_signature=action.failure_signature,
                        )
                        return await self._stop_from_action(
                            working,
                            blocked,
                            now=now(),
                            report=last_report,
                        )
                    if reconciled.status is not TaskStatus.VERIFYING:
                        blocked = CorrectiveAction(
                            CorrectiveDecision.BLOCKED,
                            "disposable TEST reconciliation changed lifecycle state",
                            (
                                "disposable TEST reconciliation must return the task in "
                                "verifying state"
                            ),
                            failure_signature=action.failure_signature,
                        )
                        return await self._stop_from_action(
                            working,
                            blocked,
                            now=now(),
                            report=last_report,
                        )
                    if has_unresolved_unknown_mutation(reconciled):
                        blocked = CorrectiveAction(
                            CorrectiveDecision.BLOCKED,
                            "disposable TEST reconciliation was not authoritative",
                            (
                                "disposable TEST reconciliation must resolve every unknown "
                                "mutation with evidence"
                            ),
                            failure_signature=action.failure_signature,
                        )
                        return await self._stop_from_action(
                            reconciled,
                            blocked,
                            now=now(),
                            report=last_report,
                        )
                    working = reconciled
                    continue

                if action.decision is CorrectiveDecision.RETRY:
                    action_now = now()
                    working = _record_repair_turn(working, action, now=action_now)
                    if action.verification_only:
                        if _verification_reruns_used(working) >= _MAX_VERIFICATION_ONLY_RERUNS:
                            return await self._fail(
                                working,
                                "verification-only rerun budget exhausted",
                                now=action_now,
                                report=last_report,
                            )
                        working = _record_verification_rerun(
                            working,
                            action,
                            now=action_now,
                        )
                        last_report = await self._verifier.verify(
                            working,
                            plan,
                            now=now(),
                            assertions=assertions,
                            controls=controls,
                        )
                        working = last_report.state
                        if last_report.completed:
                            return OrchestrationResult(
                                OrchestrationDecision.COMPLETED,
                                working,
                                (
                                    "all required acceptance criteria passed after "
                                    "verification-only rerun"
                                ),
                                last_report,
                            )
                        continue
                    next_edits = action.edits
                    working = working.transition(TaskStatus.RETRYING, updated_at=now())
                    working = working.transition(TaskStatus.EXECUTING, updated_at=now())
                    break

                return await self._stop_from_action(
                    working,
                    action,
                    now=now(),
                    report=last_report,
                )

    async def _stop_from_action(
        self,
        state: TaskState,
        action: CorrectiveAction,
        *,
        now: str,
        report: VerificationReport,
    ) -> OrchestrationResult:
        if action.decision is CorrectiveDecision.REPLAN:
            state = state.transition(TaskStatus.RETRYING, updated_at=now)
            state = state.transition(TaskStatus.PLANNING, updated_at=now)
            return OrchestrationResult(
                OrchestrationDecision.REPLAN_REQUIRED,
                state,
                action.justification,
                report,
            )
        if action.decision is CorrectiveDecision.CANCELLED:
            state = state.transition(TaskStatus.CANCELLED, updated_at=now)
            return OrchestrationResult(
                OrchestrationDecision.CANCELLED,
                state,
                action.justification,
                report,
            )
        if action.decision in {
            CorrectiveDecision.BLOCKED,
            CorrectiveDecision.NEEDS_HUMAN,
            CorrectiveDecision.UNSUPPORTED,
        }:
            target = {
                CorrectiveDecision.BLOCKED: TaskStatus.BLOCKED,
                CorrectiveDecision.NEEDS_HUMAN: TaskStatus.NEEDS_HUMAN,
                CorrectiveDecision.UNSUPPORTED: TaskStatus.UNSUPPORTED,
            }[action.decision]
            kind = (
                BlockerKind.UNSUPPORTED_CAPABILITY
                if action.decision is CorrectiveDecision.UNSUPPORTED
                else BlockerKind.SAFETY_BOUNDARY
            )
            state = state.transition(
                target,
                updated_at=now,
                blocker=Blocker(kind, action.justification[:2048], action.evidence_ids),
            )
            await self._rollback_source_baseline()
            return OrchestrationResult(
                {
                    CorrectiveDecision.BLOCKED: OrchestrationDecision.BLOCKED,
                    CorrectiveDecision.NEEDS_HUMAN: OrchestrationDecision.NEEDS_HUMAN,
                    CorrectiveDecision.UNSUPPORTED: OrchestrationDecision.UNSUPPORTED,
                }[action.decision],
                state,
                action.justification,
                report,
            )
        return await self._fail(
            state,
            action.justification,
            now=now,
            report=report,
            evidence_ids=action.evidence_ids,
        )

    async def _fail(
        self,
        state: TaskState,
        reason: str,
        *,
        now: str,
        report: VerificationReport | None,
        evidence_ids: tuple[str, ...] = (),
    ) -> OrchestrationResult:
        if state.status is TaskStatus.RETRYING:
            targetable = state
        elif state.status is TaskStatus.VERIFYING:
            targetable = state
        else:
            if state.is_terminal or state.status is TaskStatus.BLOCKED:
                await self._rollback_source_baseline()
                return OrchestrationResult(
                    OrchestrationDecision.BLOCKED,
                    state,
                    reason,
                    report,
                )
            targetable = state
        failed = targetable.transition(
            TaskStatus.FAILED,
            updated_at=now,
            failure=TaskFailure(
                TaskFailureKind.VERIFICATION,
                reason[:2048],
                Retryability.NEVER,
                evidence_ids,
            ),
        )
        await self._rollback_source_baseline()
        return OrchestrationResult(
            OrchestrationDecision.FAILED,
            failed,
            reason,
            report,
        )

    async def _rollback_source_baseline(self) -> None:
        try:
            await asyncio.to_thread(self._workspace.rollback_task)
        except (WorkspaceError, AssertionError):
            return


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
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise TaskStateError("durable repair budget evidence is malformed") from exc
        if persisted_attempts != state.max_attempts:
            raise TaskStateError("durable repair budget disagrees with TaskState max_attempts")
        if persisted_turns < 1 or persisted_seconds <= 0:
            raise TaskStateError("durable repair budget contains non-positive limits")
        return state, RepairBudget(item.recorded_at, persisted_turns, persisted_seconds)

    payload = json.dumps(
        {
            "max_attempts": state.max_attempts,
            "max_loop_seconds": max_loop_seconds,
            "max_model_turns": max_model_turns,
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
        RepairBudget(now, max_model_turns, max_loop_seconds),
    )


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
    started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    current = datetime.fromisoformat(now.replace("Z", "+00:00"))
    return max(0.0, (current - started).total_seconds())


def _stable_id(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "DisposableFixtureReconciler",
    "OrchestrationDecision",
    "OrchestrationResult",
    "RepairBudget",
    "RepairOrchestrator",
]
