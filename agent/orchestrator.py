from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Mapping

from tools.forms import FormTools
from tools.metadata import MetadataTools
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    OneCTools,
    OperationControls,
    Retryability,
)
from tools.workspace import Workspace

from ._executor_ops import BeforeLoadReview
from ._executor_types import ExecutionDecision, SourceEdit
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
from ._planner_types import Plan, PlanChangeClass
from .executor import CodeExecutor
from .form_executor import FormExecutor
from .metadata_plan_executor import MetadataPlanExecutor
from .resource_limits import graceful_resource_limits_enabled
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
    TaskState,
    TaskStateError,
    TaskStatus,
)
from .verifier import (
    AcceptanceVerifier,
    VerificationAssertion,
    VerificationReport,
    execution_failure_report,
)

_MAX_REPAIR_MODEL_TURNS = 3
_MAX_VERIFICATION_ONLY_RERUNS = 1
_MAX_LOOP_SECONDS = 600.0
_FORM_SEMANTIC_RETRY_SOURCE = "agent.orchestrator.form-semantic-retry"


class RepairOrchestrator(_RepairStopMixin):
    """Bounded execute → verify → diagnose → corrective-edit → retest loop."""

    def __init__(
        self,
        tools: OneCTools,
        workspace: Workspace,
        retry: RetryController,
        *,
        metadata_tools: MetadataTools | None = None,
        form_tools: FormTools | None = None,
        max_repair_model_turns: int = _MAX_REPAIR_MODEL_TURNS,
        max_loop_seconds: float = _MAX_LOOP_SECONDS,
        disposable_fixture_reconciler: DisposableFixtureReconciler | None = None,
        source_search_invalidator: Callable[[], None] | None = None,
    ) -> None:
        if max_repair_model_turns < 1:
            raise ValueError("max_repair_model_turns must be positive")
        if not math.isfinite(max_loop_seconds) or max_loop_seconds <= 0:
            raise ValueError("max_loop_seconds must be finite and positive")
        self._workspace = workspace
        self._executor = CodeExecutor(tools, workspace)
        self._metadata_executor = (
            None
            if metadata_tools is None
            else MetadataPlanExecutor(metadata_tools, tools, workspace)
        )
        self._form_executor = (
            None if form_tools is None else FormExecutor(form_tools, tools, workspace)
        )
        self._verifier = AcceptanceVerifier(tools)
        self._retry = retry
        self._max_repair_model_turns = max_repair_model_turns
        self._max_loop_seconds = max_loop_seconds
        self._disposable_fixture_reconciler = disposable_fixture_reconciler
        self._source_search_invalidator = source_search_invalidator

    def bind_before_load_review(self, review: BeforeLoadReview) -> None:
        """Bind one shared exact-candidate gate to every expensive executor path."""

        self._executor._before_load_review = review
        if self._metadata_executor is not None:
            self._metadata_executor._delegate._before_load_review = review
        if self._form_executor is not None:
            self._form_executor._before_load_review = review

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
        metadata_plan = plan.change_class is PlanChangeClass.METADATA
        form_plan = plan.change_class is PlanChangeClass.FORM
        if metadata_plan:
            reason: str | None = None
            if self._metadata_executor is None:
                reason = "typed metadata repair loop requires an injected MetadataTools executor"
            elif edits:
                reason = "typed metadata repair loop cannot accept generic SourceEdit mutations"
            if reason is not None:
                blocked_state = working.transition(
                    TaskStatus.BLOCKED,
                    updated_at=initial_now,
                    blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, reason),
                )
                return OrchestrationResult(
                    OrchestrationDecision.BLOCKED,
                    blocked_state,
                    reason,
                )
        if form_plan:
            reason = None
            if self._form_executor is None:
                reason = "semantic form repair loop requires an injected FormTools executor"
            elif edits:
                reason = "semantic form repair loop cannot accept generic SourceEdit mutations"
            if reason is not None:
                blocked_state = working.transition(
                    TaskStatus.BLOCKED,
                    updated_at=initial_now,
                    blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, reason),
                )
                return OrchestrationResult(
                    OrchestrationDecision.BLOCKED,
                    blocked_state,
                    reason,
                )
        mutating_verifications = {
            step.verification_id
            for step in plan.verification_steps
            if step.capability is CapabilityName.RUN_TEST
        }
        if len(mutating_verifications) > 1:
            reason = (
                "multiple distinct mutating Enterprise verification scenarios cannot establish "
                "one final-state proof without snapshot isolation; bind the required criteria to "
                "one shared scenario or isolate them on fresh disposable fixtures"
            )
            blocked_state = working.transition(
                TaskStatus.BLOCKED,
                updated_at=initial_now,
                blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, reason[:2048]),
            )
            return OrchestrationResult(OrchestrationDecision.BLOCKED, blocked_state, reason)

        next_edits = edits
        last_report: VerificationReport | None = None
        phase = "initialization"
        graceful = graceful_resource_limits_enabled()
        allow_boundary_execution = False
        pending_boundary_reason: str | None = None
        try:
            while True:
                current_now = now()
                if _deadline_exceeded(budget, started, current_now):
                    if not (graceful and allow_boundary_execution):
                        return await self._fail(
                            working,
                            pending_boundary_reason or "repair loop time budget exhausted",
                            now=current_now,
                            report=last_report,
                        )
                    allow_boundary_execution = False

                attempt_id = f"{working.task_id}-attempt-{len(working.attempts) + 1}"
                phase = "execution"
                try:
                    if metadata_plan:
                        assert self._metadata_executor is not None
                        execution = await self._metadata_executor.execute(
                            working,
                            plan,
                            attempt_id=attempt_id,
                            now=now(),
                            controls=controls,
                        )
                    elif form_plan:
                        assert self._form_executor is not None
                        execution = await self._form_executor.execute(
                            working,
                            plan,
                            attempt_id=attempt_id,
                            now=now(),
                            controls=controls,
                        )
                    else:
                        execution = await self._executor.execute(
                            working,
                            plan,
                            next_edits,
                            attempt_id=attempt_id,
                            now=now(),
                            controls=controls,
                        )
                finally:
                    if self._source_search_invalidator is not None:
                        self._source_search_invalidator()
                phase = "post-execution"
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
                if execution.decision is ExecutionDecision.UNKNOWN:
                    reconciler = self._disposable_fixture_reconciler
                    if reconciler is None:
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
                            (
                                f"{execution.reason}; no explicit disposable TEST reconciliation "
                                "policy is configured"
                            ),
                            last_report,
                        )
                    phase = "execution-unknown-reconciliation"
                    try:
                        reconciled = await reconciler.reconcile(
                            working,
                            plan,
                            now=now(),
                        )
                    except (TaskStateError, ValueError, RuntimeError) as exc:
                        return OrchestrationResult(
                            OrchestrationDecision.BLOCKED,
                            working,
                            f"disposable TEST reconciliation failed: {exc}",
                            last_report,
                        )
                    phase = "post-execution-unknown-reconciliation"
                    if has_unresolved_unknown_mutation(reconciled):
                        blocked_state = reconciled
                        if reconciled.status is not TaskStatus.BLOCKED:
                            blocked_state = reconciled.transition(
                                TaskStatus.BLOCKED,
                                updated_at=now(),
                                blocker=Blocker(
                                    BlockerKind.SAFETY_BOUNDARY,
                                    "disposable TEST reconciliation did not resolve unknown mutation",
                                ),
                            )
                        return OrchestrationResult(
                            OrchestrationDecision.BLOCKED,
                            blocked_state,
                            "disposable TEST reconciliation did not resolve unknown mutation",
                            last_report,
                        )
                    if reconciled.status is not TaskStatus.EXECUTING:
                        return OrchestrationResult(
                            OrchestrationDecision.BLOCKED,
                            reconciled,
                            (
                                "executor UNKNOWN reconciliation must recreate the disposable TEST "
                                "environment and return the task in executing state"
                            ),
                            last_report,
                        )
                    if _deadline_exceeded(budget, started, now()):
                        return await self._fail(
                            reconciled,
                            "repair loop time budget exhausted after TEST reconciliation",
                            now=now(),
                            report=last_report,
                        )
                    if len(reconciled.attempts) >= reconciled.max_attempts:
                        return await self._fail(
                            reconciled,
                            "attempt budget exhausted after TEST reconciliation",
                            now=now(),
                            report=last_report,
                        )
                    working = reconciled
                    continue
                if execution.decision is ExecutionDecision.BLOCKED:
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

                deadline_after_execution = _deadline_exceeded(budget, started, now())
                if deadline_after_execution and not graceful:
                    return await self._fail(
                        working,
                        "repair loop time budget exhausted after execution",
                        now=now(),
                        report=last_report,
                    )
                if deadline_after_execution and pending_boundary_reason is None:
                    pending_boundary_reason = "repair loop time budget exhausted after execution"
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
                    phase = "verification"
                    last_report = await self._verifier.verify(
                        working,
                        plan,
                        now=now(),
                        assertions=assertions,
                        controls=controls,
                    )
                    phase = "post-verification"
                working = last_report.state
                deadline_after_verification = _deadline_exceeded(budget, started, now())
                if deadline_after_verification and not graceful:
                    return await self._fail(
                        working,
                        "repair loop time budget exhausted after verification",
                        now=now(),
                        report=last_report,
                    )
                if last_report.completed:
                    return OrchestrationResult(
                        OrchestrationDecision.COMPLETED,
                        working,
                        "all required acceptance criteria have current authoritative PASS evidence",
                        last_report,
                    )
                if graceful and (
                    deadline_after_verification or pending_boundary_reason is not None
                ):
                    return await self._fail(
                        working,
                        pending_boundary_reason
                        or "repair loop time budget exhausted after verification",
                        now=now(),
                        report=last_report,
                    )
                form_retry_used = any(
                    item.source == _FORM_SEMANTIC_RETRY_SOURCE for item in working.evidence
                )
                if (
                    form_plan
                    and execution.decision is ExecutionDecision.FAILED
                    and execution.rolled_back
                    and execution.retryability is Retryability.SAFE
                    and len(working.attempts) < working.max_attempts
                    and not form_retry_used
                ):
                    retry_now = now()
                    working = working.add_evidence(
                        EvidenceRef(
                            evidence_id=f"{attempt_id}:form-semantic-retry",
                            kind=EvidenceKind.IMPLEMENTATION,
                            source=_FORM_SEMANTIC_RETRY_SOURCE,
                            recorded_at=retry_now,
                            summary=(
                                "form executor restored a structured retryable=safe failure to its "
                                "pre-edit source snapshot with no unresolved infobase mutation; "
                                "replay the validated semantic form operation once"
                            ),
                            artifact_ref=f"form-semantic-retry:{attempt_id}",
                        ),
                        updated_at=retry_now,
                    )
                    working = working.transition(TaskStatus.RETRYING, updated_at=retry_now)
                    working = working.transition(TaskStatus.EXECUTING, updated_at=retry_now)
                    continue

                while True:
                    if _deadline_exceeded(budget, started, now()):
                        return await self._fail(
                            working,
                            "repair loop time budget exhausted before corrective decision",
                            now=now(),
                            report=last_report,
                        )
                    if _repair_turns_used(working) >= budget.max_model_turns:
                        return await self._fail(
                            working,
                            "repair model-turn budget exhausted",
                            now=now(),
                            report=last_report,
                        )
                    phase = "repair-model"
                    action = await self._retry.propose(
                        working,
                        plan,
                        last_report,
                        workspace=self._workspace,
                    )
                    phase = "post-repair-model"
                    if action.model_turn_consumed:
                        working = _record_repair_turn(working, action, now=now())
                    deadline_after_corrective = _deadline_exceeded(budget, started, now())
                    if deadline_after_corrective and not graceful:
                        return await self._fail(
                            working,
                            "repair loop time budget exhausted after corrective decision",
                            now=now(),
                            report=last_report,
                        )
                    if action.decision is CorrectiveDecision.RECONCILE_REQUIRED:
                        reconciler = self._disposable_fixture_reconciler
                        if reconciler is None:
                            blocked_action = CorrectiveAction(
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
                                blocked_action,
                                now=now(),
                                report=last_report,
                            )
                        phase = "verification-unknown-reconciliation"
                        try:
                            reconciled = await reconciler.reconcile(
                                working,
                                plan,
                                now=now(),
                            )
                        except (TaskStateError, ValueError, RuntimeError) as exc:
                            blocked_action = CorrectiveAction(
                                CorrectiveDecision.BLOCKED,
                                "disposable TEST reconciliation failed",
                                f"disposable TEST reconciliation failed: {exc}",
                                failure_signature=action.failure_signature,
                            )
                            return await self._stop_from_action(
                                working,
                                blocked_action,
                                now=now(),
                                report=last_report,
                            )
                        phase = "post-verification-unknown-reconciliation"
                        if reconciled.status is not TaskStatus.VERIFYING:
                            blocked_action = CorrectiveAction(
                                CorrectiveDecision.BLOCKED,
                                "disposable TEST reconciliation changed lifecycle state",
                                (
                                    "verification reconciliation must return the task in "
                                    "verifying state"
                                ),
                                failure_signature=action.failure_signature,
                            )
                            return await self._stop_from_action(
                                working,
                                blocked_action,
                                now=now(),
                                report=last_report,
                            )
                        if has_unresolved_unknown_mutation(reconciled):
                            blocked_action = CorrectiveAction(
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
                                blocked_action,
                                now=now(),
                                report=last_report,
                            )
                        if _deadline_exceeded(budget, started, now()):
                            return await self._fail(
                                reconciled,
                                "repair loop time budget exhausted after TEST reconciliation",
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
                            phase = "verification-rerun"
                            last_report = await self._verifier.verify(
                                working,
                                plan,
                                now=now(),
                                assertions=assertions,
                                controls=controls,
                            )
                            phase = "post-verification-rerun"
                            working = last_report.state
                            deadline_after_rerun = _deadline_exceeded(budget, started, now())
                            if deadline_after_rerun and not graceful:
                                return await self._fail(
                                    working,
                                    "repair loop time budget exhausted after verification rerun",
                                    now=now(),
                                    report=last_report,
                                )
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
                            if graceful and (deadline_after_corrective or deadline_after_rerun):
                                return await self._fail(
                                    working,
                                    "repair loop time budget exhausted after verification rerun",
                                    now=now(),
                                    report=last_report,
                                )
                            continue
                        if action.edits:
                            next_edits = action.edits
                        working = working.transition(TaskStatus.RETRYING, updated_at=now())
                        working = working.transition(TaskStatus.EXECUTING, updated_at=now())
                        if graceful and deadline_after_corrective:
                            pending_boundary_reason = (
                                "repair loop time budget exhausted after corrective decision"
                            )
                            allow_boundary_execution = True
                        break

                    return await self._stop_from_action(
                        working,
                        action,
                        now=now(),
                        report=last_report,
                    )
        except asyncio.CancelledError:
            return await self._cancel_interrupted(
                working,
                phase=phase,
                now=now(),
                report=last_report,
            )


def _deadline_exceeded(budget: RepairBudget, started_monotonic: float, now_value: str) -> bool:
    return (
        time.monotonic() - started_monotonic > budget.max_loop_seconds
        or max(0.0, time.time() - budget.started_epoch_seconds) > budget.max_loop_seconds
        or _elapsed_seconds(budget.started_at, now_value) > budget.max_loop_seconds
    )


__all__ = [
    "DisposableFixtureReconciler",
    "OrchestrationDecision",
    "OrchestrationResult",
    "RepairBudget",
    "RepairOrchestrator",
]
