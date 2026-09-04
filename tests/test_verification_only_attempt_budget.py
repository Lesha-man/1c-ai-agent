from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import cast

import pytest

from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from tests.executor_test_support import (
    NOW,
    PATH,
    UPDATED,
    FakeWorkspace,
    _edit,
    _success_check,
)
from tests.test_acceptance_retry import (
    REPAIRED,
    ScriptedRepairModel,
    SequencedAcceptanceTools,
    _enterprise_state_and_plan,
    _success_test,
)
from tools.onec import (
    CapabilityName,
    FailureKind,
    OneCTools,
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


def _safe_tool_startup_test(
    scenario: str = "enterprise-check",
) -> OperationResult[TestObservation]:
    scenario_id = TestScenarioId(scenario)
    scope = OperationScope.partial(
        (ResourceRef(ResourceKind.TEST_SCENARIO, scenario_id.value),)
    )
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.FAILED,
        0.01,
        scope,
        failure=OperationFailure(
            FailureKind.TOOL_STARTUP,
            "browser process failed to start",
            Retryability.SAFE,
        ),
    )


def _verification_only_model() -> ScriptedRepairModel:
    return ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "Enterprise startup failed before application execution",
                "justification": "rerun the unchanged authoritative verification once",
                "evidence_ids": [],
                "edits": [],
                "verification_only": True,
            }
        ]
    )


@pytest.mark.asyncio
async def test_verification_only_rerun_has_separate_budget_from_execution_attempts() -> None:
    workspace = FakeWorkspace()
    tools = SequencedAcceptanceTools(
        workspace,
        [_success_check(), _success_check(), _success_check()],
        [_safe_tool_startup_test(), _success_test()],
    )
    state, plan = _enterprise_state_and_plan()
    state = replace(state, max_attempts=1)
    model = _verification_only_model()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.COMPLETED
    assert len(result.state.attempts) == 1
    assert tools.calls.count("run_test") == 2
    assert model.calls == 1
    assert any(
        item.source == "agent.orchestrator.verification-rerun"
        for item in result.state.evidence
    )


@pytest.mark.asyncio
async def test_safe_startup_exception_does_not_restore_source_edit_budget() -> None:
    workspace = FakeWorkspace()
    tools = SequencedAcceptanceTools(
        workspace,
        [_success_check(), _success_check()],
        [_safe_tool_startup_test()],
    )
    state, plan = _enterprise_state_and_plan()
    state = replace(state, max_attempts=1)
    expected_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "change source despite startup-only evidence",
                "justification": "this must not receive another execution attempt",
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

    assert result.decision is OrchestrationDecision.FAILED
    assert result.reason == "attempt budget exhausted"
    assert len(result.state.attempts) == 1
    assert tools.calls.count("run_test") == 1
    assert model.calls == 1
