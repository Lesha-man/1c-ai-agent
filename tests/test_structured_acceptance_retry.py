from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.planned_acceptance import PlannedEnterpriseVerification
from agent.retry import RetryController
from agent.state import TaskState, TaskStatus
from tests.executor_test_support import NOW, PATH, UPDATED, FakeWorkspace, _edit, _success_check
from tests.test_acceptance_retry import (
    REPAIRED,
    ScriptedRepairModel,
    SequencedAcceptanceTools,
    _enterprise_state_and_plan,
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
from tools.workspace import Workspace


class SequencedStructuredAcceptanceTools(SequencedAcceptanceTools):
    async def run_acceptance(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> OperationResult[TestObservation]:
        del scenario, controls
        self.calls.append("run_acceptance")
        return self._tests.popleft()


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        TestScenarioId("enterprise-check"),
        "Verify exact calculated value",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                "Итог",
                "3",
            ),
        ),
        preconditions=("Disposable TEST contains the fixture document.",),
    )


def _failed_structured_test() -> OperationResult[TestObservation]:
    scenario = TestScenarioId("enterprise-check")
    scope = OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),))
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.FAILED,
        0.01,
        scope,
        value=TestObservation(
            scenario,
            False,
            "structured behavior failed",
            steps=(
                TestStepObservation("ready", True, "web client ready"),
                TestStepObservation(
                    "value",
                    False,
                    "field value differs from expected",
                    observed_value="2",
                ),
            ),
        ),
        diagnostics=(
            Diagnostic.bounded(
                "enterprise.failed-step",
                "step=value; field value differs from expected; observed='2'",
            ),
        ),
        failure=OperationFailure(
            FailureKind.ACCEPTANCE_TEST,
            "field value differs from expected",
            Retryability.NEVER,
        ),
    )


def _successful_structured_test() -> OperationResult[TestObservation]:
    scenario = TestScenarioId("enterprise-check")
    scope = OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, scenario.value),))
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.SUCCEEDED,
        0.01,
        scope,
        value=TestObservation(
            scenario,
            True,
            "structured behavior passed",
            steps=(
                TestStepObservation("ready", True, "web client ready"),
                TestStepObservation(
                    "value",
                    True,
                    "field value equals expected",
                    observed_value="3",
                ),
            ),
        ),
    )


@pytest.mark.asyncio
async def test_structured_acceptance_failure_drives_repair_and_exact_step_retest() -> None:
    workspace = FakeWorkspace()
    tools = SequencedStructuredAcceptanceTools(
        workspace,
        [_success_check(), _success_check(), _success_check(), _success_check()],
        [_failed_structured_test(), _successful_structured_test()],
    )
    _, legacy_plan = _enterprise_state_and_plan()
    scenario = _scenario()
    structured = PlannedEnterpriseVerification(
        "enterprise-check",
        legacy_plan.verification_steps[-1].kind,
        "Run task-derived structured Enterprise acceptance.",
        ("source",),
        ("criterion-enterprise",),
        CapabilityName.RUN_TEST,
        scenario,
    )
    plan = replace(
        legacy_plan,
        verification_steps=(*legacy_plan.verification_steps[:-1], structured),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    state = apply_plan(state, plan, now=NOW)
    expected_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "observed calculated value 2 differs from expected value 3",
                "justification": "apply the bounded source correction and repeat the same assertions",
                "evidence_ids": [],
                "edits": [
                    {
                        "path": PATH.value,
                        "expected_sha256": expected_sha,
                        "content": REPAIRED,
                    }
                ],
                "verification_only": False,
            }
        ]
    )

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert len(result.state.attempts) == 2
    assert tools.calls.count("run_acceptance") == 2
    assert tools.calls.count("run_test") == 0
    assert result.state.acceptance_criteria[1].result.value == "passed"
    summaries = [
        item.observation_summary
        for item in result.state.evidence
        if item.observation_summary is not None
    ]
    assert any(
        "assertion[ready]" in summary
        and "assertion[value]" in summary
        and "observed='2'" in summary
        for summary in summaries
    )
    assert any(
        "assertion[value]" in summary and "observed='3'" in summary
        for summary in summaries
    )
