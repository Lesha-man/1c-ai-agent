from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import replace
from typing import cast

import pytest

from agent._planner_state import apply_plan
from agent.executor import CodeExecutor, SourceEdit
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.planner import Plan, VerificationStep
from agent.retry import CorrectiveDecision, RetryController
from agent.state import (
    AcceptanceCriterion,
    AttemptStatus,
    TaskState,
    TaskStatus,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)
from agent.state import MutationState as StateMutationState
from agent.verifier import AcceptanceVerifier, VerificationOutcome
from tests.executor_test_support import (
    NOW,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _cap,
    _edit,
    _state_and_plan,
    _success_check,
)
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelFinishReason,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import (
    CapabilityName,
    Diagnostic,
    FailureKind,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
)
from tools.onec import (
    TestObservation as OneCTestObservation,
)
from tools.onec import (
    TestScenarioId as OneCTestScenarioId,
)
from tools.workspace import Workspace, WorkspacePath

REPAIRED = "Procedure Calculation()\n    Result = 3;\nEndProcedure\n"


class ScriptedRepairModel:
    def __init__(self, outputs: list[dict[str, object]]) -> None:
        self.outputs = deque(outputs)
        self.calls = 0

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        del controls
        self.calls += 1
        payload = self.outputs.popleft()
        return normalize_response(
            request,
            RawModelResponse(
                ModelFinishReason.STOP,
                structured_output_json=json.dumps(payload),
            ),
            duration_seconds=0.0,
        )


class SequencedCheckTools(FakeTools):
    def __init__(self, workspace: FakeWorkspace, checks: list[OperationResult[None]]) -> None:
        super().__init__(workspace)
        self._checks = deque(checks)

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del controls
        self.calls.append("check_configuration")
        return self._checks.popleft()


def _failed_check(message: str = "deterministic syntax failure") -> OperationResult[None]:
    return OperationResult(
        CapabilityName.CHECK_CONFIGURATION,
        OperationStatus.FAILED,
        0.01,
        OperationScope.full(),
        diagnostics=(Diagnostic.bounded("E27", message),),
        failure=OperationFailure(
            FailureKind.CONFIGURATION_CHECK,
            message,
            Retryability.NEVER,
        ),
    )


class SequencedAcceptanceTools(SequencedCheckTools):
    def __init__(
        self,
        workspace: FakeWorkspace,
        checks: list[OperationResult[None]],
        tests: list[OperationResult[OneCTestObservation]],
    ) -> None:
        super().__init__(workspace, checks)
        self._tests = deque(tests)
        self.capability_overrides[CapabilityName.RUN_TEST] = _cap(
            CapabilityName.RUN_TEST,
            MutationEffect.INFOBASE,
        )

    async def run_test(
        self,
        scenario: OneCTestScenarioId,
        controls: OperationControls,
    ) -> OperationResult[OneCTestObservation]:
        del scenario, controls
        self.calls.append("run_test")
        return self._tests.popleft()


def _success_test(scenario: str = "enterprise-check") -> OperationResult[OneCTestObservation]:
    scenario_id = OneCTestScenarioId(scenario)
    scope = OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, scenario_id.value),))
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.SUCCEEDED,
        0.01,
        scope,
        value=OneCTestObservation(scenario_id, True, "behavior passed"),
    )


def _failed_test(scenario: str = "enterprise-check") -> OperationResult[OneCTestObservation]:
    scenario_id = OneCTestScenarioId(scenario)
    scope = OperationScope.partial((ResourceRef(ResourceKind.TEST_SCENARIO, scenario_id.value),))
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.FAILED,
        0.01,
        scope,
        diagnostics=(Diagnostic.bounded("E27-BEHAVIOR", "behavior mismatch"),),
        failure=OperationFailure(
            FailureKind.ACCEPTANCE_TEST,
            "behavior mismatch",
            Retryability.NEVER,
        ),
    )


def _enterprise_state_and_plan() -> tuple[TaskState, Plan]:
    _, base = _state_and_plan()
    enterprise = AcceptanceCriterion(
        "criterion-enterprise",
        1,
        "The corrected module passes the Enterprise behavior scenario.",
        VerificationKind.ENTERPRISE,
    )
    plan = replace(
        base,
        plan_id="plan-27-enterprise",
        task_goal="Change the fixture module and preserve Enterprise behavior",
        required_capabilities=(*base.required_capabilities, CapabilityName.RUN_TEST),
        verification_steps=(
            *base.verification_steps,
            VerificationStep(
                "enterprise-check",
                VerificationKind.ENTERPRISE,
                "Run the deterministic Enterprise behavior scenario.",
                ("source",),
                ("criterion-enterprise",),
                CapabilityName.RUN_TEST,
            ),
        ),
        acceptance_criteria=(*base.acceptance_criteria, enterprise),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    )
    state = state.transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW), plan


@pytest.mark.asyncio
async def test_verifier_completes_only_after_authoritative_pass() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()

    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-1",
        now=NOW,
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )

    assert report.completed
    assert report.state.status.value == "completed"
    assert report.state.acceptance_criteria[0].result.value == "passed"
    evidence = {item.evidence_id: item for item in report.state.evidence}
    assert any(
        evidence[evidence_id].authoritative
        for evidence_id in report.state.acceptance_criteria[0].evidence_ids
    )


@pytest.mark.asyncio
async def test_orchestrator_applies_model_correction_and_retests() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(
        workspace,
        [
            _success_check(),
            _failed_check(),
            _success_check(),
            _success_check(),
        ],
    )
    state, plan = _state_and_plan()
    expected_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "designer evidence identifies a deterministic syntax defect",
                "justification": "replace the current module with the corrected source",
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
    orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    )

    result = await orchestrator.run(
        state,
        plan,
        (_edit(),),
        now=lambda: NOW,
    )

    assert result.decision is OrchestrationDecision.COMPLETED
    assert len(result.state.attempts) == 2
    assert result.state.attempts[0].failure_diagnosis is not None
    assert "failure_signature=" in result.state.attempts[0].failure_diagnosis
    assert result.state.attempts[1].status.value == "succeeded"
    assert workspace.read_bytes(WorkspacePath(PATH.value)).decode("utf-8") == REPAIRED
    assert model.calls == 1


@pytest.mark.asyncio
async def test_retry_rejects_no_op_correction() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-1",
        now=NOW,
    )
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )
    current_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "retry unchanged source",
                "justification": "no change",
                "evidence_ids": [],
                "edits": [
                    {
                        "path": PATH.value,
                        "expected_sha256": current_sha,
                        "content": UPDATED,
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
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.BLOCKED
    assert "no-op" in action.justification


@pytest.mark.asyncio
async def test_repeated_failure_signature_stops_before_second_model_turn() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(
        workspace,
        [
            _success_check(),
            _failed_check(),
            _success_check(),
            _failed_check(),
        ],
    )
    state, plan = _state_and_plan()
    first = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(state, plan, (_edit(),), attempt_id="attempt-1", now=NOW)
    report1 = await AcceptanceVerifier(cast(OneCTools, tools)).verify(first.state, plan, now=NOW)
    retry_state = report1.state.transition(
        TaskStatus.RETRYING,
        updated_at=NOW,
    ).transition(
        TaskStatus.EXECUTING,
        updated_at=NOW,
    )
    current_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    second_edit = SourceEdit(PATH, current_sha, REPAIRED)
    second = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        retry_state,
        plan,
        (second_edit,),
        attempt_id="attempt-2",
        now=NOW,
    )
    report2 = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        second.state,
        plan,
        now=NOW,
    )
    model = ScriptedRepairModel([])

    action = await RetryController(model).propose(
        report2.state,
        plan,
        report2,
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.REPEATED_FAILURE
    assert model.calls == 0


@pytest.mark.asyncio
async def test_orchestrator_corrects_enterprise_behavior_failure() -> None:
    workspace = FakeWorkspace()
    tools = SequencedAcceptanceTools(
        workspace,
        [
            _success_check(),
            _success_check(),
            _success_check(),
            _success_check(),
        ],
        [_failed_test(), _success_test()],
    )
    state, plan = _enterprise_state_and_plan()
    expected_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "Enterprise behavior evidence shows the implementation is wrong",
                "justification": "apply the evidence-backed source correction and retest",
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
    ).run(
        state,
        plan,
        (_edit(),),
        now=lambda: NOW,
    )

    assert result.decision is OrchestrationDecision.COMPLETED
    assert len(result.state.attempts) == 2
    assert result.state.acceptance_criteria[1].result.value == "passed"
    assert tools.calls.count("run_test") == 2
    assert any(item.source == "agent.orchestrator.repair-budget" for item in result.state.evidence)
    assert any(
        item.source == "agent.orchestrator.repair-model-turn" for item in result.state.evidence
    )


@pytest.mark.asyncio
async def test_verifier_marks_unavailable_required_capability_unsupported() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="attempt-1",
        now=NOW,
    )
    tools.capability_overrides[CapabilityName.CHECK_CONFIGURATION] = _cap(
        CapabilityName.CHECK_CONFIGURATION,
        MutationEffect.READ_ONLY,
        available=False,
        unavailable_reason="Designer is unavailable",
    )

    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )

    assert not report.completed
    assert report.results[0].outcome is VerificationOutcome.UNSUPPORTED
    assert report.state.acceptance_criteria[0].result.value == "unsupported"


@pytest.mark.asyncio
async def test_retry_stops_when_attempt_budget_is_exhausted() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(state, plan, (_edit(),), attempt_id="attempt-1", now=NOW)
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )
    exhausted = replace(report.state, max_attempts=1)
    model = ScriptedRepairModel([])

    action = await RetryController(model).propose(
        exhausted,
        plan,
        report,
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.EXHAUSTED
    assert model.calls == 0


@pytest.mark.asyncio
async def test_retry_blocks_unreconciled_unknown_mutation() -> None:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    state, plan = _state_and_plan()
    execution = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(state, plan, (_edit(),), attempt_id="attempt-1", now=NOW)
    report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
        execution.state,
        plan,
        now=NOW,
    )
    latest = report.state.attempts[-1]
    unknown = ToolOutcome(
        operation_id="attempt-1:verify:enterprise:1:run_test",
        capability=CapabilityName.RUN_TEST,
        status=ToolOutcomeStatus.UNKNOWN,
        mutation_state=StateMutationState.UNKNOWN,
        recorded_at=NOW,
        failure_kind=FailureKind.UNKNOWN_STATE,
        retryability=Retryability.AFTER_RECONCILIATION,
        diagnostic="Enterprise timeout left mutation state unknown",
    )
    blocked_state = replace(
        report.state,
        attempts=(
            *report.state.attempts[:-1],
            replace(
                latest,
                status=AttemptStatus.UNKNOWN,
                tool_outcomes=(*latest.tool_outcomes, unknown),
            ),
        ),
    )
    model = ScriptedRepairModel([])

    action = await RetryController(model).propose(
        blocked_state,
        plan,
        report,
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.RECONCILE_REQUIRED
    assert "unknown mutation" in action.justification
    assert model.calls == 0


@pytest.mark.asyncio
async def test_retry_detects_alternating_equivalent_state_cycle() -> None:
    workspace = FakeWorkspace()
    checks: list[OperationResult[None]] = []
    for label in ("alpha", "bravo", "charlie", "delta", "echo"):
        checks.extend(
            (
                _success_check(),
                _failed_check(f"distinct failure {label}"),
            )
        )
    tools = SequencedCheckTools(workspace, checks)
    state, plan = _state_and_plan()
    state = replace(state, max_attempts=6)
    contents = (UPDATED, REPAIRED, UPDATED, REPAIRED, UPDATED)
    report = None
    for index, content in enumerate(contents, start=1):
        current = workspace.read_bytes(WorkspacePath(PATH.value))
        edit = SourceEdit(
            PATH,
            hashlib.sha256(current).hexdigest(),
            content,
        )
        execution = await CodeExecutor(
            cast(OneCTools, tools),
            cast(Workspace, workspace),
        ).execute(
            state,
            plan,
            (edit,),
            attempt_id=f"attempt-{index}",
            now=NOW,
        )
        report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
            execution.state,
            plan,
            now=NOW,
        )
        state = report.state
        if index != len(contents):
            state = state.transition(TaskStatus.RETRYING, updated_at=NOW)
            state = state.transition(TaskStatus.EXECUTING, updated_at=NOW)

    assert report is not None
    model = ScriptedRepairModel([])
    action = await RetryController(model).propose(
        report.state,
        plan,
        report,
        workspace=cast(Workspace, workspace),
    )

    assert action.decision is CorrectiveDecision.CYCLE
    assert model.calls == 0


@pytest.mark.asyncio
async def test_persisted_time_budget_stops_loop_with_explicit_failure() -> None:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    state, plan = _state_and_plan()
    ticks = iter(
        (
            "2026-08-14T04:00:00Z",
            "2026-08-14T04:20:00Z",
            "2026-08-14T04:20:00Z",
        )
    )

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(ScriptedRepairModel([])),
        max_loop_seconds=60.0,
    ).run(
        state,
        plan,
        (_edit(),),
        now=lambda: next(ticks),
    )

    assert result.decision is OrchestrationDecision.FAILED
    assert result.state.status is TaskStatus.FAILED
    assert "time budget exhausted" in result.reason
    assert any(item.source == "agent.orchestrator.repair-budget" for item in result.state.evidence)
