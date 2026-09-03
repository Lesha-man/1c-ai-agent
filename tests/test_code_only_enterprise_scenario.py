from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.executor import CodeExecutor
from agent.planner import Plan
from agent.state import TaskState, TaskStatus
from agent.verifier import AcceptanceVerifier
from integrations.enterprise.form_scenarios import resolve_managed_form_scenario
from tests.executor_test_support import NOW, FakeWorkspace, _edit, _success_check
from tests.test_acceptance_retry import (
    SequencedAcceptanceTools,
    _enterprise_state_and_plan,
    _success_test,
)
from tools.acceptance_scenarios import CODE_ONLY_SMOKE_SCENARIO_ID
from tools.onec import (
    CapabilityName,
    FailureKind,
    MutationState,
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
)
from tools.workspace import Workspace


def test_code_only_smoke_is_repository_owned_and_unknown_ids_still_fail_closed() -> None:
    scenario = resolve_managed_form_scenario(CODE_ONLY_SMOKE_SCENARIO_ID)

    assert scenario is not None
    assert scenario.scenario_id == CODE_ONLY_SMOKE_SCENARIO_ID
    assert tuple(step.kind.value for step in scenario.steps) == ("web-client-ready",)
    assert resolve_managed_form_scenario(TestScenarioId("model-invented-scenario")) is None


def _state_for_plan(plan: Plan) -> TaskState:
    state = TaskState.create(task_id=plan.task_id, goal=plan.task_goal, created_at=NOW)
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW)


@pytest.mark.asyncio
async def test_code_only_verifier_falls_back_only_after_unknown_model_scenario() -> None:
    _, base = _enterprise_state_and_plan()
    enterprise = base.verification_steps[-1]
    invented = TestScenarioId("model-invented-scenario")
    plan = replace(
        base,
        verification_steps=(
            *base.verification_steps[:-1],
            replace(enterprise, verification_id=invented.value),
        ),
    )
    state = _state_for_plan(plan)
    workspace = FakeWorkspace()

    class RecordingTools(SequencedAcceptanceTools):
        def __init__(self) -> None:
            super().__init__(workspace, [_success_check(), _success_check()], [])
            self.scenarios: list[TestScenarioId] = []

        async def run_test(
            self,
            scenario: TestScenarioId,
            controls: OperationControls,
        ) -> OperationResult[TestObservation]:
            del controls
            self.calls.append("run_test")
            self.scenarios.append(scenario)
            if scenario == CODE_ONLY_SMOKE_SCENARIO_ID:
                return _success_test()
            scope = OperationScope.partial(
                (ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),)
            )
            return OperationResult(
                operation=CapabilityName.RUN_TEST,
                status=OperationStatus.FAILED,
                duration_seconds=0.0,
                scope=scope,
                failure=OperationFailure(
                    FailureKind.INVALID_INPUT,
                    "unknown Enterprise acceptance scenario",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )

    tools = RecordingTools()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-code-smoke",
        now=NOW,
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )

    assert report.completed
    assert tools.scenarios == [invented, CODE_ONLY_SMOKE_SCENARIO_ID]


@pytest.mark.asyncio
async def test_code_only_verifier_preserves_registered_model_scenario() -> None:
    _, base = _enterprise_state_and_plan()
    enterprise = base.verification_steps[-1]
    registered = TestScenarioId("registered-code-scenario")
    plan = replace(
        base,
        verification_steps=(
            *base.verification_steps[:-1],
            replace(enterprise, verification_id=registered.value),
        ),
    )
    state = _state_for_plan(plan)
    workspace = FakeWorkspace()

    class RecordingTools(SequencedAcceptanceTools):
        def __init__(self) -> None:
            super().__init__(
                workspace,
                [_success_check(), _success_check()],
                [_success_test(registered.value)],
            )
            self.scenarios: list[TestScenarioId] = []

        async def run_test(
            self,
            scenario: TestScenarioId,
            controls: OperationControls,
        ) -> OperationResult[TestObservation]:
            self.scenarios.append(scenario)
            return await super().run_test(scenario, controls)

    tools = RecordingTools()
    execution = await CodeExecutor(cast(OneCTools, tools), cast(Workspace, workspace)).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-explicit-scenario",
        now=NOW,
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )

    assert report.completed
    assert tools.scenarios == [registered]
