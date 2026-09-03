from __future__ import annotations

import asyncio

from tools.onec import Retryability
from tools.workspace import Workspace, WorkspaceError

from ._orchestrator_budget import _record_repair_time_budget_yield, _stable_id
from ._orchestrator_types import OrchestrationDecision, OrchestrationResult
from .resource_limits import graceful_resource_limits_enabled, is_soft_resource_limit_reason
from .retry import CorrectiveAction, CorrectiveDecision
from .state import (
    AttemptStatus,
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
from .verifier import VerificationReport

_ROLLBACK_FAILURE_SOURCE = "agent.orchestrator.rollback-failure"
_REPAIR_TIME_BUDGET_REASON = "repair loop time budget exhausted"


class _RepairStopMixin:
    _workspace: Workspace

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
                OrchestrationDecision.REPLAN_REQUIRED, state, action.justification, report
            )
        if action.decision is CorrectiveDecision.CANCELLED:
            rollback = await self._rollback_failure_result(
                state,
                action.justification,
                now=now,
                report=report,
                evidence_ids=action.evidence_ids,
            )
            if rollback is not None:
                return rollback
            state = state.transition(TaskStatus.CANCELLED, updated_at=now)
            return OrchestrationResult(
                OrchestrationDecision.CANCELLED, state, action.justification, report
            )
        if action.decision in {
            CorrectiveDecision.BLOCKED,
            CorrectiveDecision.EXTERNAL_DEPENDENCY,
            CorrectiveDecision.NEEDS_HUMAN,
            CorrectiveDecision.UNSUPPORTED,
        }:
            rollback = await self._rollback_failure_result(
                state,
                action.justification,
                now=now,
                report=report,
                evidence_ids=action.evidence_ids,
            )
            if rollback is not None:
                return rollback
            target = {
                CorrectiveDecision.BLOCKED: TaskStatus.BLOCKED,
                CorrectiveDecision.EXTERNAL_DEPENDENCY: TaskStatus.BLOCKED,
                CorrectiveDecision.NEEDS_HUMAN: TaskStatus.NEEDS_HUMAN,
                CorrectiveDecision.UNSUPPORTED: TaskStatus.UNSUPPORTED,
            }[action.decision]
            if action.decision is CorrectiveDecision.UNSUPPORTED:
                kind = BlockerKind.UNSUPPORTED_CAPABILITY
            elif action.decision is CorrectiveDecision.EXTERNAL_DEPENDENCY:
                kind = BlockerKind.EXTERNAL_DEPENDENCY
            else:
                kind = BlockerKind.SAFETY_BOUNDARY
            state = state.transition(
                target,
                updated_at=now,
                blocker=Blocker(kind, action.justification[:2048], action.evidence_ids),
            )
            return OrchestrationResult(
                {
                    CorrectiveDecision.BLOCKED: OrchestrationDecision.BLOCKED,
                    CorrectiveDecision.EXTERNAL_DEPENDENCY: OrchestrationDecision.BLOCKED,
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
        if (
            graceful_resource_limits_enabled()
            and is_soft_resource_limit_reason(reason)
            and not state.is_terminal
            and state.status is not TaskStatus.BLOCKED
        ):
            yielded = state
            if reason.casefold().startswith(_REPAIR_TIME_BUDGET_REASON):
                yielded = _record_repair_time_budget_yield(yielded, now=now)
            yielded = yielded.transition(
                TaskStatus.NEEDS_HUMAN,
                updated_at=now,
                blocker=Blocker(BlockerKind.RESOURCE_LIMIT, reason[:2048], evidence_ids),
            )
            return OrchestrationResult(
                OrchestrationDecision.NEEDS_HUMAN,
                yielded,
                reason,
                report,
            )

        rollback = await self._rollback_failure_result(
            state, reason, now=now, report=report, evidence_ids=evidence_ids
        )
        if rollback is not None:
            return rollback
        if state.is_terminal or state.status is TaskStatus.BLOCKED:
            return OrchestrationResult(OrchestrationDecision.BLOCKED, state, reason, report)
        failed = state.transition(
            TaskStatus.FAILED,
            updated_at=now,
            failure=TaskFailure(
                TaskFailureKind.VERIFICATION,
                reason[:2048],
                Retryability.NEVER,
                evidence_ids,
            ),
        )
        return OrchestrationResult(OrchestrationDecision.FAILED, failed, reason, report)

    async def _cancel_interrupted(
        self,
        state: TaskState,
        *,
        phase: str,
        now: str,
        report: VerificationReport | None,
    ) -> OrchestrationResult:
        reason = (
            f"orchestration coroutine cancelled during {phase}; "
            "awaited operation state may be ambiguous and requires TEST reconciliation"
        )
        rollback_error = await self._rollback_source_baseline()
        if rollback_error is not None:
            reason = f"{reason}; {rollback_error}"

        working = state
        current = working.current_attempt
        if current is not None:
            working = working.finish_attempt(
                attempt_id=current.attempt_id,
                finished_at=now,
                status=AttemptStatus.UNKNOWN,
                changed_resources=current.changed_resources,
                tool_outcomes=current.tool_outcomes,
                diff_evidence_ids=current.diff_evidence_ids,
                verification_results=current.verification_results,
                failure_diagnosis=reason[:4096],
            )
        if working.status is TaskStatus.BLOCKED:
            return OrchestrationResult(
                OrchestrationDecision.BLOCKED,
                working,
                reason[:2048],
                report,
            )
        if working.status in {TaskStatus.EXECUTING, TaskStatus.VERIFYING, TaskStatus.RETRYING}:
            working = working.transition(
                TaskStatus.BLOCKED,
                updated_at=now,
                blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, reason[:2048]),
            )
            return OrchestrationResult(
                OrchestrationDecision.BLOCKED,
                working,
                reason[:2048],
                report,
            )
        return OrchestrationResult(
            OrchestrationDecision.BLOCKED,
            working,
            reason[:2048],
            report,
        )

    async def _rollback_source_baseline(self) -> str | None:
        try:
            await asyncio.to_thread(self._workspace.rollback_task)
        except (WorkspaceError, AssertionError) as exc:
            return f"source rollback failed: {exc}"
        return None

    async def _rollback_failure_result(
        self,
        state: TaskState,
        reason: str,
        *,
        now: str,
        report: VerificationReport | None,
        evidence_ids: tuple[str, ...] = (),
    ) -> OrchestrationResult | None:
        if not state.attempts:
            return None
        rollback_error = await self._rollback_source_baseline()
        if rollback_error is None:
            return None
        combined = f"{reason}; {rollback_error}"[:2048]
        blocked = state
        if state.status in {TaskStatus.EXECUTING, TaskStatus.VERIFYING, TaskStatus.RETRYING}:
            try:
                rollback_evidence = EvidenceRef(
                    evidence_id=(
                        f"rollback-failure:{_stable_id(state.task_id)}:{len(state.attempts)}"
                    ),
                    kind=EvidenceKind.IMPLEMENTATION,
                    source=_ROLLBACK_FAILURE_SOURCE,
                    recorded_at=now,
                    summary=rollback_error[:1800],
                    artifact_ref="workspace:rollback-unconfirmed",
                )
                blocked = state.add_evidence(rollback_evidence, updated_at=now)
                blocker_evidence = tuple(
                    dict.fromkeys((*evidence_ids, rollback_evidence.evidence_id))
                )
                blocked = blocked.transition(
                    TaskStatus.BLOCKED,
                    updated_at=now,
                    blocker=Blocker(BlockerKind.SAFETY_BOUNDARY, combined, blocker_evidence),
                )
            except TaskStateError:
                blocked = state
        return OrchestrationResult(OrchestrationDecision.BLOCKED, blocked, combined, report)
