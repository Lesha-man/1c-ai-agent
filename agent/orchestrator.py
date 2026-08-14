from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping

from tools.onec import DEFAULT_CONTROLS, OneCTools, OperationControls
from tools.workspace import Workspace

from ._executor_types import ExecutionDecision, SourceEdit
from ._planner_types import Plan
from ._orchestrator_budget import (
    RepairBudget,
    _elapsed_seconds,
    _ensure_repair_budget,
    _record_repair_turn,
    _record_verification_rerun,
    _repair_turns_used,
    _verification_reruns_used,
)
from ._orchestrator_stop import _RepairStopMixin
from ._orchestrator_types import (
    DisposableFixtureReconciler,
    OrchestrationDecision,
    OrchestrationResult,
)
from .executor import CodeExecutor
from .retry import (
    CorrectiveAction,
    CorrectiveDecision,
    RetryController,
    has_unresolved_unknown_mutation,
)
from .state import TaskState, TaskStateError, TaskStatus
from .verifier import (
    AcceptanceVerifier,
    VerificationAssertion,
    VerificationReport,
    execution_failure_report,
)

_MAX_REPAIR_MODEL_TURNS = 3
_MAX_VERIFICATION_ONLY_RERUNS = 1
_MAX_LOOP_SECONDS = 600.0


class RepairOrchestrator(_RepairStopMixin):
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
        if not math.isfinite(max_loop_seconds) or max_loop_seconds <= 0:
            raise ValueError("max_loop_seconds must be finite and positive")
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
                or max(0.0, time.time() - budget.started_epoch_seconds)
                > budget.max_loop_seconds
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
                rollback = await self._rollback_failure_result(
                    working,
                    execution.reason,
                    now=now(),
                    report=last_report,
                )
                if rollback is not None:
                    return rollback
                if working.status is not TaskStatus.CANCELLED:
                    working = working.transition(TaskStatus.CANCELLED, updated_at=now())
                return OrchestrationResult(
                    OrchestrationDecision.CANCELLED,
                    working,
                    execution.reason,
                    last_report,
                )
            if execution.decision in {ExecutionDecision.BLOCKED, ExecutionDecision.UNKNOWN}:
                rollback = await self._rollback_failure_result(
                    working,
                    execution.reason,
                    now=now(),
                    report=last_report,
                )
                if rollback is not None:
                    return rollback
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

            if execution.decision is ExecutionDecision.FAILED:
                last_report = execution_failure_report(
                    working,
                    plan,
                    reason=execution.reason,
                    now=now(),
                )
            else:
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
                if action.model_turn_consumed:
                    working = _record_repair_turn(working, action, now=now())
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


__all__ = [
    "DisposableFixtureReconciler",
    "OrchestrationDecision",
    "OrchestrationResult",
    "RepairBudget",
    "RepairOrchestrator",
]
