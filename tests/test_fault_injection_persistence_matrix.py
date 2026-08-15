from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from agent.executor import CodeExecutor, ExecutionResult
from agent.state import AttemptStatus, BlockerKind, TaskState, TaskStatus
from agent.state import MutationState as StateMutationState
from tests.executor_test_support import FakeTools, FakeWorkspace, _edit, _failure, _state_and_plan
from tests.fault_matrix import (
    FaultExpectation,
    FaultMatrixReport,
    FaultMatrixRow,
    evaluate_fault,
    observe_fault,
)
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


def _persistence_row(
    state: TaskState,
    load_calls: int,
    *,
    case_id: str,
    phase: str,
    invariant: str,
    cleanup_state: str,
) -> FaultMatrixRow:
    return evaluate_fault(
        observe_fault(
            case_id=case_id,
            phase=phase,
            invariant=invariant,
            decision="reconciliation-required",
            state=state,
            mutating_replays=max(0, load_calls - 1),
            cleanup_state=cleanup_state,
        ),
        FaultExpectation(
            "reconciliation-required",
            "blocked",
            ("unknown",),
            0,
            1,
            0,
            cleanup_state,
            min_evidence_count=0,
        ),
    )


def _write_persistence_ci_artifact(report: FaultMatrixReport) -> Path | None:
    ci_dir = Path("ci-results")
    if not ci_dir.is_dir():
        return None
    path = ci_dir / "fault-matrix-persistence.json"
    path.write_text(report.to_json(), encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_unknown_mutation_roundtrip_preserves_reconciliation_state() -> None:
    result, tools = await _unknown_load_execution()
    snapshot = result.state.to_json()

    restored = TaskState.from_json(snapshot)

    _assert_reconciliation_state(restored)
    load_calls = tools.calls.count("load_changes")
    row = _persistence_row(
        restored,
        load_calls,
        case_id="unknown-mutation-persistence-roundtrip",
        phase="state-persistence",
        invariant=(
            "serialized unknown mutation history remains readable and explicitly blocked "
            "for reconciliation"
        ),
        cleanup_state="state-roundtrip-readable",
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
    roundtrip_row = _persistence_row(
        restored,
        load_calls,
        case_id="unknown-mutation-persistence-roundtrip",
        phase="state-persistence",
        invariant=(
            "serialized unknown mutation history remains readable and explicitly blocked "
            "for reconciliation"
        ),
        cleanup_state="state-roundtrip-readable",
    )
    report_write_row = _persistence_row(
        restored,
        load_calls,
        case_id="report-write-failure-history-preserved",
        phase="evidence-report-write",
        invariant="report persistence failure cannot rewrite canonical task history",
        cleanup_state="canonical-state-preserved",
    )
    injected_report = FaultMatrixReport((report_write_row,))
    artifact_dir = tmp_path / "ci-results"
    artifact_dir.mkdir()
    injected_path = artifact_dir / "fault-matrix.json"
    original_write_text = Path.write_text

    def _fail_injected_report(
        self: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> int:
        if self == injected_path:
            raise OSError("injected report write failure")
        return original_write_text(self, data, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(Path, "write_text", _fail_injected_report)
    with pytest.raises(OSError, match="injected report write failure"):
        injected_report.write_ci_artifact(artifact_dir)

    recovered = TaskState.from_json(snapshot)
    _assert_reconciliation_state(recovered)
    assert recovered.to_json() == snapshot
    assert load_calls == 1

    persistence_report = FaultMatrixReport((roundtrip_row, report_write_row))
    artifact = _write_persistence_ci_artifact(persistence_report)
    if Path("ci-results").is_dir():
        assert artifact == Path("ci-results/fault-matrix-persistence.json")
        assert artifact is not None and artifact.is_file()
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        assert {row["case_id"] for row in payload["rows"]} == {
            "unknown-mutation-persistence-roundtrip",
            "report-write-failure-history-preserved",
        }
    assert persistence_report.passed, persistence_report.to_json()
