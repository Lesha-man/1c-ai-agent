from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from agent.executor import CodeExecutor, ExecutionResult
from agent.state import AttemptStatus, BlockerKind, TaskState, TaskStatus
from agent.state import MutationState as StateMutationState
from tests.executor_test_support import FakeTools, FakeWorkspace, _edit, _failure, _state_and_plan
from tests.fault_matrix import FaultExpectation, FaultMatrixReport, evaluate_fault, observe_fault
from tools.onec import CapabilityName, FailureKind, OneCTools, OperationStatus, Retryability
from tools.onec import MutationState as ToolMutationState
from tools.workspace import Workspace


async def _unknown_load_execution() -> tuple[ExecutionResult, FakeTools]:
    workspace = FakeWorkspace()
    tools = FakeTools(workspace)
    tools.load_result = _failure(
        CapabilityName.LOAD_CHANGES,
        FailureKind.UNKNOWN_STATE,
        mutation=ToolMutationState.UNKNOWN,
        status=OperationStatus.UNKNOWN,
        retryability=Retryability.AFTER_RECONCILIATION,
    )
    state, plan = _state_and_plan()
    result = await CodeExecutor(
        cast(OneCTools, tools),
        cast(Workspace, workspace),
    ).execute(
        state,
        plan,
        (_edit(),),
        attempt_id="fault-persistence-unknown",
        now=state.updated_at,
    )
    return result, tools


def _assert_reconciliation_state(state: TaskState) -> None:
    assert state.status is TaskStatus.BLOCKED
    assert state.blocker is not None
    assert state.blocker.kind is BlockerKind.SAFETY_BOUNDARY
    assert state.attempts[-1].status is AttemptStatus.UNKNOWN
    unknown = [
        outcome
        for outcome in state.attempts[-1].tool_outcomes
        if outcome.mutation_state is StateMutationState.UNKNOWN
    ]
    assert len(unknown) == 1
    assert unknown[0].capability is CapabilityName.LOAD_CHANGES
    assert not state.mutation_resolutions


@pytest.mark.asyncio
async def test_unknown_mutation_roundtrip_preserves_reconciliation_state() -> None:
    result, tools = await _unknown_load_execution()
    snapshot = result.state.to_json()

    restored = TaskState.from_json(snapshot)

    _assert_reconciliation_state(restored)
    load_calls = tools.calls.count("load_changes")
    row = evaluate_fault(
        observe_fault(
            case_id="unknown-mutation-persistence-roundtrip",
            phase="state-persistence",
            invariant=(
                "serialized unknown mutation history remains readable and explicitly blocked "
                "for reconciliation"
            ),
            decision="reconciliation-required",
            state=restored,
            mutating_replays=max(0, load_calls - 1),
            cleanup_state="state-roundtrip-readable",
        ),
        FaultExpectation(
            "reconciliation-required",
            "blocked",
            ("unknown",),
            0,
            1,
            0,
            "state-roundtrip-readable",
            min_evidence_count=0,
        ),
    )
    assert row.passed, row.violations
    assert load_calls == 1


@pytest.mark.asyncio
async def test_fault_report_write_failure_does_not_corrupt_task_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, tools = await _unknown_load_execution()
    snapshot = result.state.to_json()
    restored = TaskState.from_json(snapshot)
    _assert_reconciliation_state(restored)
    load_calls = tools.calls.count("load_changes")
    row = evaluate_fault(
        observe_fault(
            case_id="report-write-failure-history-preserved",
            phase="evidence-report-write",
            invariant="report persistence failure cannot rewrite canonical task history",
            decision="reconciliation-required",
            state=restored,
            mutating_replays=max(0, load_calls - 1),
            cleanup_state="canonical-state-preserved",
        ),
        FaultExpectation(
            "reconciliation-required",
            "blocked",
            ("unknown",),
            0,
            1,
            0,
            "canonical-state-preserved",
            min_evidence_count=0,
        ),
    )
    report = FaultMatrixReport((row,))
    artifact_dir = tmp_path / "ci-results"
    artifact_dir.mkdir()

    def _fail_write_text(self: Path, *args: object, **kwargs: object) -> int:
        del self, args, kwargs
        raise OSError("injected report write failure")

    monkeypatch.setattr(Path, "write_text", _fail_write_text)
    with pytest.raises(OSError, match="injected report write failure"):
        report.write_ci_artifact(artifact_dir)

    recovered = TaskState.from_json(snapshot)
    _assert_reconciliation_state(recovered)
    assert recovered.to_json() == snapshot
    assert load_calls == 1
