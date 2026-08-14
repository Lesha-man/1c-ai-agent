from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan, enter_planning
from agent.executor import CodeExecutor
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.planner import Plan, VerificationStep
from agent.retry import CorrectiveDecision, RetryController
from agent.state import (
    AcceptanceCriterion,
    EvidenceKind,
    EvidenceRef,
    MutationResolution,
    MutationState,
    TaskState,
    TaskStatus,
    VerificationKind,
)
from agent.verifier import AcceptanceVerifier
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
    _success_check,
)
from tests.test_acceptance_retry import (
    ScriptedRepairModel,
    SequencedCheckTools,
    _enterprise_state_and_plan,
    _failed_check,
)
from tools.onec import (
    CapabilityName,
    Diagnostic,
    FailureKind,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace, WorkspacePath


def _state_for_plan(plan: Plan) -> TaskState:
    state = TaskState.create(task_id=plan.task_id, goal=plan.task_goal, created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW)


def _stop_failed(evidence_ids: list[str] | None = None) -> dict[str, object]:
    return {
        "decision": "stop_failed",
        "diagnosis": "stop after evidence review",
        "justification": "no further source correction is appropriate",
        "evidence_ids": evidence_ids or [],
        "edits": [],
        "verification_only": False,
    }


@pytest.mark.asyncio
async def test_distinct_mutating_enterprise_scenarios_are_not_false_final_state() -> None:
    workspace = FakeWorkspace()
    _, base = _enterprise_state_and_plan()
    second = AcceptanceCriterion(
        "criterion-enterprise-second",
        1,
        "A second mutating Enterprise scenario must also pass on the same final state.",
        VerificationKind.ENTERPRISE,
    )
    second_step = VerificationStep(
        "enterprise-second",
        VerificationKind.ENTERPRISE,
        "Run a distinct Enterprise scenario.",
        ("source",),
        (second.criterion_id,),
        CapabilityName.RUN_TEST,
    )
    plan = replace(
        base,
        plan_id="plan-27-two-mutating-tests",
        verification_steps=(*base.verification_steps, second_step),
        acceptance_criteria=(*base.acceptance_criteria, second),
    )
    state = _state_for_plan(plan)
    model = ScriptedRepairModel([])

    result = await RepairOrchestrator(
        cast(OneCTools, FakeTools(workspace)),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.BLOCKED
    assert "multiple distinct mutating Enterprise" in result.reason
    assert not result.state.attempts
    assert model.calls == 0


def _platform_startup_failure() -> OperationResult[None]:
    return OperationResult(
        CapabilityName.CHECK_CONFIGURATION,
        OperationStatus.FAILED,
        0.01,
        OperationScope.full(),
        diagnostics=(Diagnostic.bounded("platform", "Designer startup failed"),),
        failure=OperationFailure(
            FailureKind.PLATFORM_STARTUP,
            "Designer startup failed",
            Retryability.SAFE,
            ToolMutationState.NOT_MUTATED,
        ),
    )


@pytest.mark.asyncio
async def test_non_correctable_verification_failure_does_not_call_repair_model() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _platform_startup_failure()])
    state, plan = _state_and_plan()
    model = ScriptedRepairModel([])

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.BLOCKED
    assert "not source-correctable" in result.reason
    assert model.calls == 0


@pytest.mark.asyncio
async def test_model_may_cite_diff_evidence_exposed_in_corrective_context() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-context", now=NOW
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state, plan, now=NOW
    )
    diff_id = report.state.attempts[-1].diff_evidence_ids[0]
    model = ScriptedRepairModel([_stop_failed([diff_id])])

    action = await RetryController(model).propose(
        report.state,
        plan,
        report,
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.STOP_FAILED
    assert action.evidence_ids == (diff_id,)
    assert model.calls == 1


class _SlowCheckTools(FakeTools):
    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("check_configuration")
        await asyncio.sleep(0.02)
        return _success_check()


@pytest.mark.asyncio
async def test_deadline_crossed_during_await_cannot_return_completed() -> None:
    workspace = FakeWorkspace()
    tools = _SlowCheckTools(workspace)
    state, plan = _state_and_plan()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(ScriptedRepairModel([])),
        max_loop_seconds=0.005,
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.FAILED
    assert "time budget exhausted after execution" in result.reason
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL


class _UnknownLoadOnceTools(FakeTools):
    def __init__(self, workspace: FakeWorkspace) -> None:
        super().__init__(workspace)
        self.load_attempts = 0

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        self.calls.append("load_changes")
        self.load_attempts += 1
        if self.load_attempts == 1:
            return OperationResult(
                CapabilityName.LOAD_CHANGES,
                OperationStatus.UNKNOWN,
                0.01,
                scope,
                diagnostics=(Diagnostic.bounded("unknown", "load result was lost"),),
                failure=OperationFailure(
                    FailureKind.UNKNOWN_STATE,
                    "load result was lost",
                    Retryability.AFTER_RECONCILIATION,
                    ToolMutationState.UNKNOWN,
                ),
            )
        return await super().load_changes(paths, scope, controls)


class _RecreateFixture:
    def __init__(self, workspace: FakeWorkspace) -> None:
        self.workspace = workspace
        self.calls = 0

    async def reconcile(self, state: TaskState, plan: Plan, *, now: str) -> TaskState:
        del plan
        self.calls += 1
        attempt, unknown = next(
            (attempt, outcome)
            for attempt in state.attempts
            for outcome in attempt.tool_outcomes
            if outcome.mutation_state is MutationState.UNKNOWN
        )
        evidence = EvidenceRef(
            evidence_id=f"recreate:{attempt.attempt_id}:{unknown.operation_id}",
            kind=EvidenceKind.IMPLEMENTATION,
            source="test.disposable-fixture-recreate",
            recorded_at=now,
            summary="fresh fixture recreated from authoritative task baseline",
            artifact_ref="memory://fresh-fixture",
            attempt_id=attempt.attempt_id,
            operation_id=unknown.operation_id,
        )
        state = state.add_evidence(evidence, updated_at=now)
        state = state.add_mutation_resolution(
            MutationResolution(
                resolution_id=f"resolve:{attempt.attempt_id}:{unknown.operation_id}",
                attempt_id=attempt.attempt_id,
                operation_id=unknown.operation_id,
                resolved_state=MutationState.KNOWN_FAILED,
                recorded_at=now,
                evidence_ids=(evidence.evidence_id,),
            ),
            updated_at=now,
        )
        self.workspace.rollback_task()
        return state.transition(TaskStatus.EXECUTING, updated_at=now)


@pytest.mark.asyncio
async def test_executor_unknown_requires_reconciliation_before_replay() -> None:
    workspace = FakeWorkspace()
    tools = _UnknownLoadOnceTools(workspace)
    state, plan = _state_and_plan()
    reconciler = _RecreateFixture(workspace)

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(ScriptedRepairModel([])),
        disposable_fixture_reconciler=reconciler,
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert reconciler.calls == 1
    assert tools.load_attempts == 2
    assert len(result.state.attempts) == 2
    assert result.state.mutation_resolutions


@pytest.mark.asyncio
async def test_retry_stage_planning_state_is_accepted_by_public_planner_seam() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-replan", now=NOW
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state, plan, now=NOW
    )
    replanning = report.state.transition(TaskStatus.RETRYING, updated_at=NOW).transition(
        TaskStatus.PLANNING, updated_at=NOW
    )

    assert enter_planning(replanning, now=NOW) is replanning


class _HangingLoadTools(FakeTools):
    def __init__(self, workspace: FakeWorkspace) -> None:
        super().__init__(workspace)
        self.started = asyncio.Event()

    async def load_changes(
        self,
        paths: tuple[SourcePath, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del paths, scope, controls
        self.calls.append("load_changes")
        self.started.set()
        await asyncio.Future()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_coroutine_cancellation_rolls_back_source_and_persists_blocker() -> None:
    workspace = FakeWorkspace()
    tools = _HangingLoadTools(workspace)
    state, plan = _state_and_plan()
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(ScriptedRepairModel([])),
    )

    task = asyncio.create_task(orchestrator.run(state, plan, (_edit(),), now=lambda: NOW))
    await tools.started.wait()
    task.cancel()
    result = await task

    assert result.decision is OrchestrationDecision.BLOCKED
    assert "cancelled during execution" in result.reason
    assert result.state.status is TaskStatus.BLOCKED
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
