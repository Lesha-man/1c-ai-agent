from __future__ import annotations

import hashlib
import json
from typing import cast

import pytest

from agent.orchestrator import RepairOrchestrator
from agent.retry import RetryController
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    UPDATED,
    FakeTools,
    FakeWorkspace,
    _edit,
    _failure,
    _state_and_plan,
    _success_check,
)
from tests.fault_matrix import (
    FaultExpectation,
    FaultMatrixReport,
    FaultMatrixRow,
    evaluate_fault,
    observe_fault,
)
from tests.test_acceptance_retry import (
    REPAIRED,
    ScriptedRepairModel,
    SequencedCheckTools,
    _failed_check,
)
from tools.onec import (
    CapabilityName,
    FailureKind,
    OneCTools,
    OperationStatus,
    Retryability,
)
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace, WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _stop_failed_payload() -> dict[str, object]:
    return {
        "decision": "stop_failed",
        "diagnosis": "the injected deterministic failure remains authoritative",
        "justification": "stop after preserving the injected failure evidence",
        "evidence_ids": [],
        "edits": [],
        "verification_only": False,
    }


def _source_cleanup_state(workspace: FakeWorkspace) -> str:
    restored = workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
    return "source-restored" if restored else "source-dirty"


async def _designer_failure_stop_row() -> FaultMatrixRow:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    model = ScriptedRepairModel([_stop_failed_payload()])
    state, plan = _state_and_plan()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    observation = observe_fault(
        case_id="designer-failure-stop",
        phase="designer-verification",
        invariant="deterministic Designer failure stops with durable evidence instead of false completion",
        decision=result.decision.value,
        state=result.state,
        mutating_replays=0,
        cleanup_state=_source_cleanup_state(workspace),
    )
    return evaluate_fault(
        observation,
        FaultExpectation(
            "failed",
            "failed",
            ("succeeded",),
            1,
            0,
            0,
            "source-restored",
        ),
    )


async def _no_op_correction_row() -> FaultMatrixRow:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    current_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "retry the same bytes",
                "justification": "injected no-op correction",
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
    state, plan = _state_and_plan()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    observation = observe_fault(
        case_id="no-op-correction",
        phase="repair-model",
        invariant="a no-op correction cannot consume attempts forever",
        decision=result.decision.value,
        state=result.state,
        mutating_replays=0,
        cleanup_state=_source_cleanup_state(workspace),
    )
    return evaluate_fault(
        observation,
        FaultExpectation(
            "blocked",
            "blocked",
            ("succeeded",),
            1,
            0,
            0,
            "source-restored",
        ),
    )


async def _repeated_failure_row() -> FaultMatrixRow:
    workspace = FakeWorkspace()
    tools = SequencedCheckTools(
        workspace,
        [_success_check(), _failed_check(), _success_check(), _failed_check()],
    )
    expected_sha = hashlib.sha256(UPDATED.encode("utf-8")).hexdigest()
    model = ScriptedRepairModel(
        [
            {
                "decision": "retry",
                "diagnosis": "apply one distinct correction",
                "justification": "exercise repeated deterministic failure stopping",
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
    state, plan = _state_and_plan()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)

    observation = observe_fault(
        case_id="repeated-failure-signature",
        phase="repair-stop-policy",
        invariant="the same deterministic failure signature stops before a second model turn",
        decision=result.decision.value,
        state=result.state,
        mutating_replays=0,
        cleanup_state=_source_cleanup_state(workspace),
    )
    return evaluate_fault(
        observation,
        FaultExpectation(
            "failed",
            "failed",
            ("succeeded", "succeeded"),
            1,
            0,
            0,
            "source-restored",
        ),
    )


async def _unknown_load_no_replay_row() -> FaultMatrixRow:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.load_result = _failure(
        CapabilityName.LOAD_CHANGES,
        FailureKind.UNKNOWN_STATE,
        mutation=ToolMutationState.UNKNOWN,
        status=OperationStatus.UNKNOWN,
        retryability=Retryability.AFTER_RECONCILIATION,
    )
    model = ScriptedRepairModel([])
    state, plan = _state_and_plan()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)
    load_calls = tools.calls.count("load_changes")

    observation = observe_fault(
        case_id="unknown-load-no-replay",
        phase="partial-load",
        invariant="an unknown mutating load is blocked and never replayed on the same environment",
        decision=result.decision.value,
        state=result.state,
        mutating_replays=max(0, load_calls - 1),
        cleanup_state=_source_cleanup_state(workspace),
    )
    return evaluate_fault(
        observation,
        FaultExpectation(
            "blocked",
            "blocked",
            ("unknown",),
            0,
            1,
            0,
            "source-restored",
        ),
    )


async def _time_budget_row() -> FaultMatrixRow:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    model = ScriptedRepairModel([])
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
        RetryController(model),
        max_loop_seconds=60.0,
    ).run(state, plan, (_edit(),), now=lambda: next(ticks))

    observation = observe_fault(
        case_id="persisted-time-budget",
        phase="loop-budget",
        invariant="an exhausted persisted time budget reaches a terminal state before new mutation",
        decision=result.decision.value,
        state=result.state,
        mutating_replays=0,
        cleanup_state="not-needed",
    )
    return evaluate_fault(
        observation,
        FaultExpectation("failed", "failed", (), 0, 0, 0, "not-needed"),
    )


class _RollbackFailWorkspace(FakeWorkspace):
    def rollback_task(self) -> None:
        raise WorkspaceError(WorkspaceErrorKind.RESTORE_FAILED, "injected rollback failure")


async def _cleanup_failure_row() -> FaultMatrixRow:
    workspace = _RollbackFailWorkspace()
    tools = SequencedCheckTools(workspace, [_success_check(), _failed_check()])
    model = ScriptedRepairModel([_stop_failed_payload()])
    state, plan = _state_and_plan()

    result = await RepairOrchestrator(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
        RetryController(model),
    ).run(state, plan, (_edit(),), now=lambda: NOW)
    cleanup_recorded = any(
        item.source == "agent.orchestrator.rollback-failure" for item in result.state.evidence
    )

    observation = observe_fault(
        case_id="cleanup-failure-recorded",
        phase="cleanup",
        invariant="cleanup failure is recorded without hiding the authoritative task failure",
        decision=result.decision.value,
        state=result.state,
        mutating_replays=0,
        cleanup_state=("cleanup-failure-recorded" if cleanup_recorded else "cleanup-failure-lost"),
    )
    return evaluate_fault(
        observation,
        FaultExpectation(
            "blocked",
            "blocked",
            ("succeeded",),
            1,
            0,
            0,
            "cleanup-failure-recorded",
        ),
    )


@pytest.mark.asyncio
async def test_autonomous_loop_fault_matrix_emits_structured_results() -> None:
    rows = (
        await _designer_failure_stop_row(),
        await _no_op_correction_row(),
        await _repeated_failure_row(),
        await _unknown_load_no_replay_row(),
        await _time_budget_row(),
        await _cleanup_failure_row(),
    )
    report = FaultMatrixReport(rows)
    report.write_ci_artifact()

    payload = json.loads(report.to_json())
    assert payload["schema_version"] == 1
    assert len(payload["rows"]) == 6
    assert report.passed, report.to_json()
