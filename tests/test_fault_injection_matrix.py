from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import cast

import pytest

from agent.orchestrator import RepairOrchestrator
from agent.retry import RetryController
from integrations.onec_cli import AsyncOwnedProcessRunner, ProcessRequest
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
    FaultObservation,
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
    OperationControls,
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
            ("failed",),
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
            ("failed",),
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
            ("failed", "failed"),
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
            ("failed",),
            1,
            0,
            0,
            "cleanup-failure-recorded",
        ),
    )


async def _owned_process_timeout_row() -> FaultMatrixRow:
    unrelated = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        outcome = await AsyncOwnedProcessRunner(
            poll_interval_seconds=0.01,
            termination_grace_seconds=2.0,
        ).run(
            ProcessRequest(
                executable=Path(sys.executable),
                arguments=("-c", "import time; time.sleep(30)"),
            ),
            OperationControls(timeout_seconds=0.1),
        )
        cleanup_state = (
            "owned-stopped-unrelated-alive"
            if outcome.timed_out and outcome.termination_confirmed and unrelated.returncode is None
            else "process-ownership-violation"
        )
        observation = FaultObservation(
            case_id="owned-process-timeout",
            phase="owned-process-timeout",
            invariant="timeout terminates only the exact owned child and preserves unrelated processes",
            decision="timed-out" if outcome.timed_out else "unexpected",
            task_status="not-applicable",
            attempt_statuses=(),
            model_turns=0,
            unresolved_unknown_mutations=0,
            mutating_replays=0,
            cleanup_state=cleanup_state,
            evidence_count=0,
        )
        return evaluate_fault(
            observation,
            FaultExpectation(
                "timed-out",
                "not-applicable",
                (),
                0,
                0,
                0,
                "owned-stopped-unrelated-alive",
                min_evidence_count=0,
            ),
        )
    finally:
        if unrelated.returncode is None:
            unrelated.terminate()
        await asyncio.wait_for(unrelated.wait(), timeout=5)


async def _owned_process_task_cancel_row(tmp_path: Path) -> FaultMatrixRow:
    marker = tmp_path / "owned-child-survived.txt"
    child_code = (
        "import pathlib,time; "
        "time.sleep(0.4); "
        f"pathlib.Path({str(marker)!r}).write_text('survived', encoding='utf-8')"
    )
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=2.0,
    )
    task = asyncio.create_task(
        runner.run(
            ProcessRequest(
                executable=Path(sys.executable),
                arguments=("-c", child_code),
            ),
            OperationControls(timeout_seconds=10),
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    outcome = await task
    await asyncio.sleep(0.45)
    cleanup_state = (
        "owned-stopped-no-survivor"
        if outcome.cancelled and outcome.termination_confirmed and not marker.exists()
        else "owned-child-leaked"
    )
    observation = FaultObservation(
        case_id="owned-process-task-cancel",
        phase="owned-process-cancellation",
        invariant="task cancellation returns only after the exact owned child is terminated",
        decision="cancelled" if outcome.cancelled else "unexpected",
        task_status="not-applicable",
        attempt_statuses=(),
        model_turns=0,
        unresolved_unknown_mutations=0,
        mutating_replays=0,
        cleanup_state=cleanup_state,
        evidence_count=0,
    )
    return evaluate_fault(
        observation,
        FaultExpectation(
            "cancelled",
            "not-applicable",
            (),
            0,
            0,
            0,
            "owned-stopped-no-survivor",
            min_evidence_count=0,
        ),
    )


@pytest.mark.asyncio
async def test_autonomous_loop_fault_matrix_emits_structured_results(tmp_path: Path) -> None:
    rows = (
        await _designer_failure_stop_row(),
        await _no_op_correction_row(),
        await _repeated_failure_row(),
        await _unknown_load_no_replay_row(),
        await _time_budget_row(),
        await _cleanup_failure_row(),
        await _owned_process_timeout_row(),
        await _owned_process_task_cancel_row(tmp_path),
    )
    report = FaultMatrixReport(rows)
    report.write_ci_artifact()

    payload = json.loads(report.to_json())
    assert payload["schema_version"] == 1
    assert len(payload["rows"]) == 8
    assert report.passed, report.to_json()
