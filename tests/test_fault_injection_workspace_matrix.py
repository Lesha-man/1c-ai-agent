from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from agent.executor import CodeExecutor
from tests.executor_test_support import (
    NOW,
    ORIGINAL,
    PATH,
    FakeTools,
    FakeWorkspace,
    _edit,
    _state_and_plan,
)
from tests.fault_matrix import (
    FaultExpectation,
    FaultMatrixReport,
    evaluate_fault,
    observe_fault,
)
from tools.onec import OneCTools
from tools.workspace import (
    Workspace,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)


class _BaselineReadFailWorkspace(FakeWorkspace):
    def create_task_baseline(self) -> WorkspaceSnapshot:
        raise WorkspaceError(
            WorkspaceErrorKind.READ_FAILED,
            "injected baseline snapshot read failure",
        )


class _PostWriteReadFailWorkspace(FakeWorkspace):
    def __init__(self) -> None:
        super().__init__()
        self._target_reads = 0

    def read_bytes(self, path: WorkspacePath) -> bytes:
        if path == WorkspacePath(PATH.value):
            self._target_reads += 1
            if self._target_reads == 2:
                raise WorkspaceError(
                    WorkspaceErrorKind.READ_FAILED,
                    "injected post-write attestation read failure",
                )
        return super().read_bytes(path)


def _cleanup_state(workspace: FakeWorkspace) -> str:
    return (
        "source-restored"
        if workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL
        else "source-dirty"
    )


@pytest.mark.asyncio
async def test_workspace_fault_matrix_emits_bounded_outcomes(tmp_path: Path) -> None:
    baseline_workspace = _BaselineReadFailWorkspace()
    baseline_tools = FakeTools(baseline_workspace)
    baseline_state, baseline_plan = _state_and_plan()
    baseline_result = await CodeExecutor(
        cast(OneCTools, baseline_tools),
        cast(Workspace, baseline_workspace),
    ).execute(
        baseline_state,
        baseline_plan,
        (_edit(),),
        attempt_id="fault-baseline-read",
        now=NOW,
    )
    baseline_row = evaluate_fault(
        observe_fault(
            case_id="workspace-baseline-read-failure",
            phase="workspace-baseline",
            invariant="workspace snapshot failure blocks before semantic mutation begins",
            decision=baseline_result.decision.value,
            state=baseline_result.state,
            mutating_replays=0,
            cleanup_state="not-needed",
        ),
        FaultExpectation(
            "blocked",
            "blocked",
            (),
            0,
            0,
            0,
            "not-needed",
        ),
    )
    assert baseline_tools.calls == []

    post_write_workspace = _PostWriteReadFailWorkspace()
    post_write_tools = FakeTools(post_write_workspace)
    post_write_state, post_write_plan = _state_and_plan()
    post_write_result = await CodeExecutor(
        cast(OneCTools, post_write_tools),
        cast(Workspace, post_write_workspace),
    ).execute(
        post_write_state,
        post_write_plan,
        (_edit(),),
        attempt_id="fault-post-write-read",
        now=NOW,
    )
    post_write_row = evaluate_fault(
        observe_fault(
            case_id="workspace-post-write-read-failure",
            phase="workspace-post-write-attestation",
            invariant="post-write read failure stops before load and restores source bytes",
            decision=post_write_result.decision.value,
            state=post_write_result.state,
            mutating_replays=0,
            cleanup_state=_cleanup_state(post_write_workspace),
        ),
        FaultExpectation(
            "failed",
            "verifying",
            ("failed",),
            0,
            0,
            0,
            "source-restored",
        ),
    )
    assert post_write_tools.calls == ["write_text"]
    assert post_write_result.rolled_back

    report = FaultMatrixReport((baseline_row, post_write_row))
    artifact = tmp_path / "fault-matrix-workspace.json"
    artifact.write_text(report.to_json(), encoding="utf-8")
    ci_dir = Path("ci-results")
    if ci_dir.is_dir():
        (ci_dir / artifact.name).write_text(report.to_json(), encoding="utf-8")

    assert report.passed, report.to_json()
