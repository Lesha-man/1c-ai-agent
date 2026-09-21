from __future__ import annotations

import threading
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.executor import CodeExecutor
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.planned_acceptance import PlannedEnterpriseVerification
from agent.planner import Plan, VerificationStep
from agent.retry import CorrectiveDecision, RetryController
from agent.state import (
    MAX_TOOL_DIAGNOSTIC_CHARS,
    AcceptanceCriterion,
    TaskState,
    TaskStatus,
    VerificationKind,
)
from agent.verifier import (
    AcceptanceVerifier,
    VerificationAssertion,
    VerificationOutcome,
)
from tests.executor_test_support import (
    NOW,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
    _success_check,
)
from tests.test_acceptance_retry import (
    REPAIRED,
    ScriptedRepairModel,
    SequencedAcceptanceTools,
    SequencedCheckTools,
    _enterprise_state_and_plan,
    _failed_check,
)
from tools.acceptance import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind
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
    ResourceKind,
    ResourceRef,
    Retryability,
    TestObservation,
    TestScenarioId,
    TestStepObservation,
)
from tools.workspace import Workspace, WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _stop_failed_payload() -> dict[str, object]:
    return {
        "decision": "stop_failed",
        "diagnosis": "deterministic failure remains",
        "justification": "stop after recording the failure",
        "evidence_ids": [],
        "edits": [],
        "verification_only": False,
    }


def _state_for_plan(plan: Plan) -> TaskState:
    state = TaskState.create(task_id=plan.task_id, goal=plan.task_goal, created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW)


@pytest.mark.asyncio
async def test_failed_execution_is_not_reverified_against_rolled_back_source() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_failed_check()])
    state, plan = _state_and_plan()
    model = ScriptedRepairModel([_stop_failed_payload()])

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.FAILED
    assert tools.calls.count("check_configuration") == 1
    assert model.calls == 1
    assert (
        sum(item.source == "agent.orchestrator.repair-model-turn" for item in result.state.evidence)
        == 1
    )
    assert result.last_verification is not None
    assert "implementation attempt failed" in result.last_verification.results[0].diagnostic


@pytest.mark.asyncio
async def test_source_assertion_from_prior_attempt_is_not_authoritative() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    _, base = _state_and_plan()
    source_criterion = AcceptanceCriterion(
        "source-current-attempt",
        1,
        "The current attempt has authoritative source evidence.",
        VerificationKind.SOURCE,
    )
    source_step = VerificationStep(
        verification_id="source-current-attempt",
        kind=VerificationKind.SOURCE,
        summary="Check current-attempt source evidence.",
        resource_ids=("source",),
        criterion_ids=("source-current-attempt",),
        capability=None,
    )
    plan = replace(
        base,
        plan_id="plan-source-attempt-binding",
        acceptance_criteria=(*base.acceptance_criteria, source_criterion),
        verification_steps=(*base.verification_steps, source_step),
    )
    state = _state_for_plan(plan)
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-current", now=NOW
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
        assertions={
            "source-current-attempt": VerificationAssertion(
                "attempt-stale",
                True,
                "stale evidence",
                "artifact:stale",
            )
        },
    )

    source_result = next(
        item for item in report.results if item.criterion_id == "source-current-attempt"
    )
    assert source_result.outcome is VerificationOutcome.UNKNOWN
    assert not report.completed


class _SharedScenarioTools(SequencedAcceptanceTools):
    def __init__(
        self,
        workspace: FakeWorkspace,
        checks: list[OperationResult[None]],
        result: OperationResult[TestObservation],
    ) -> None:
        super().__init__(workspace, checks, [])
        self._shared_result = result
        self.acceptance_calls = 0

    async def run_acceptance(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> OperationResult[TestObservation]:
        del controls
        self.acceptance_calls += 1
        self.calls.append("run_acceptance")
        assert self._shared_result.value is not None
        assert scenario.scenario_id == self._shared_result.value.scenario
        return self._shared_result


@pytest.mark.asyncio
async def test_shared_designer_step_executes_once_for_multiple_criteria() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    _, base = _state_and_plan()
    second = AcceptanceCriterion(
        "criterion-second",
        1,
        "The same Designer verification covers a second criterion.",
        VerificationKind.DESIGNER,
    )
    shared = replace(
        base.verification_steps[0],
        criterion_ids=(*base.verification_steps[0].criterion_ids, "criterion-second"),
    )
    plan = replace(
        base,
        plan_id="plan-shared-designer",
        acceptance_criteria=(*base.acceptance_criteria, second),
        verification_steps=(shared, *base.verification_steps[1:]),
    )
    state = _state_for_plan(plan)
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-shared", now=NOW
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(execution.state, plan, now=NOW)

    assert report.completed
    assert tools.calls.count("check_configuration") == 2


@pytest.mark.asyncio
async def test_shared_planned_enterprise_scenario_executes_once_for_multiple_criteria() -> None:
    workspace = FakeWorkspace()
    _, base = _enterprise_state_and_plan()
    second = AcceptanceCriterion(
        "criterion-enterprise-second",
        1,
        "The same final-state browser interaction proves a second Enterprise criterion.",
        VerificationKind.ENTERPRISE,
    )
    scenario = AcceptanceScenario(
        scenario_id=TestScenarioId("enterprise-shared"),
        name="Shared final-state browser verification",
        preconditions=("Disposable TEST contains the current candidate.",),
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "section",
                AcceptanceStepKind.ASSERT_SECTION_PRESENT,
                "Продажи",
            ),
        ),
    )
    original_enterprise = base.verification_steps[-1]
    shared = PlannedEnterpriseVerification(
        verification_id="enterprise-shared",
        kind=VerificationKind.ENTERPRISE,
        summary="Run one shared browser interaction for both criteria.",
        resource_ids=original_enterprise.resource_ids,
        criterion_ids=("criterion-enterprise", "criterion-enterprise-second"),
        capability=CapabilityName.RUN_TEST,
        acceptance=scenario,
    )
    plan = replace(
        base,
        plan_id="plan-shared-enterprise",
        acceptance_criteria=(*base.acceptance_criteria, second),
        verification_steps=(*base.verification_steps[:-1], shared),
    )
    state = _state_for_plan(plan)
    scope = OperationScope.partial(
        (ResourceRef(ResourceKind.TEST_SCENARIO, scenario.scenario_id.value),)
    )
    passed = OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.SUCCEEDED,
        0.01,
        scope,
        value=TestObservation(
            scenario.scenario_id,
            True,
            "shared browser scenario passed",
            steps=(
                TestStepObservation("ready", True, "web client ready"),
                TestStepObservation("section", True, "required section present"),
            ),
        ),
    )
    tools = _SharedScenarioTools(
        workspace,
        [_success_check(), _success_check()],
        passed,
    )
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-shared-enterprise",
        now=NOW,
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )

    enterprise_results = tuple(
        item
        for item in report.results
        if item.criterion_id in {"criterion-enterprise", "criterion-enterprise-second"}
    )
    assert report.completed
    assert len(enterprise_results) == 2
    assert all(item.outcome is VerificationOutcome.PASSED for item in enterprise_results)
    assert tools.acceptance_calls == 1
    assert tools.calls.count("run_acceptance") == 1
    assert all(item.evidence_ids for item in enterprise_results)
    assert enterprise_results[0].evidence_ids != enterprise_results[1].evidence_ids


@pytest.mark.asyncio
async def test_enterprise_success_for_wrong_scenario_is_blocked() -> None:
    workspace = FakeWorkspace()
    expected = TestScenarioId("enterprise-check")
    wrong = TestScenarioId("different-scenario")
    scope = OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, expected.value),))
    wrong_result = OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.SUCCEEDED,
        0.01,
        scope,
        value=TestObservation(wrong, True, "wrong scenario passed"),
    )
    tools = SequencedAcceptanceTools(
        workspace,
        [_success_check(), _success_check()],
        [wrong_result],
    )
    state, plan = _enterprise_state_and_plan()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-enterprise", now=NOW
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(execution.state, plan, now=NOW)

    enterprise = next(
        item for item in report.results if item.criterion_id == "criterion-enterprise"
    )
    assert enterprise.outcome is VerificationOutcome.BLOCKED
    assert not report.completed


@pytest.mark.asyncio
async def test_retry_rejects_model_hash_not_bound_to_current_source() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-hash", now=NOW
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(execution.state, plan, now=NOW)
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "apply a correction",
                "justification": "use current source",
                "evidence_ids": [],
                "edits": [
                    {
                        "path": PATH.value,
                        "expected_sha256": "0" * 64,
                        "content": REPAIRED,
                    }
                ],
                "verification_only": False,
            }
        ]
    )

    action = await RetryController(model).propose(
        report.state,
        plan,
        report,
        workspace=workspace,
    )

    assert action.decision is CorrectiveDecision.BLOCKED
    assert "does not match current source" in action.justification


@pytest.mark.asyncio
async def test_large_provider_diagnostics_are_bounded_before_state_recording() -> None:
    workspace = FakeWorkspace()
    oversized: OperationResult[None] = OperationResult(
        CapabilityName.CHECK_CONFIGURATION,
        OperationStatus.FAILED,
        0.01,
        OperationScope.full(),
        diagnostics=tuple(Diagnostic.bounded(f"E{index}", "x" * 900) for index in range(8)),
        failure=OperationFailure(
            FailureKind.CONFIGURATION_CHECK,
            "configuration failed",
            Retryability.NEVER,
        ),
    )
    tools = SequencedCheckTools(workspace, [_success_check(), oversized])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-diagnostic", now=NOW
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(execution.state, plan, now=NOW)

    diagnostic = report.state.attempts[-1].tool_outcomes[-1].diagnostic
    assert diagnostic is not None
    assert len(diagnostic) <= MAX_TOOL_DIAGNOSTIC_CHARS


class _RollbackFailWorkspace(FakeWorkspace):
    def rollback_task(self) -> None:
        raise WorkspaceError(WorkspaceErrorKind.RESTORE_FAILED, "simulated rollback failure")


@pytest.mark.asyncio
async def test_terminal_failure_surfaces_source_rollback_failure() -> None:
    workspace = _RollbackFailWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    model = ScriptedRepairModel([_stop_failed_payload()])

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.BLOCKED
    assert "source rollback failed" in result.reason


class _ThreadTrackingWorkspace(FakeWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self.read_threads: list[int] = []

    def read_bytes(self, path: WorkspacePath) -> bytes:
        self.read_threads.append(threading.get_ident())
        return super().read_bytes(path)


@pytest.mark.asyncio
async def test_retry_source_reads_do_not_block_event_loop_thread() -> None:
    workspace = _ThreadTrackingWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state, plan, (_edit(),), attempt_id="attempt-thread", now=NOW
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(execution.state, plan, now=NOW)
    workspace.read_threads.clear()
    caller_thread = threading.get_ident()

    await RetryController(ScriptedRepairModel([_stop_failed_payload()])).propose(
        report.state,
        plan,
        report,
        workspace=cast(Workspace, workspace),
    )

    assert workspace.read_threads
    assert all(thread_id != caller_thread for thread_id in workspace.read_threads)
