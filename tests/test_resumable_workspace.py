from __future__ import annotations

from pathlib import Path

import pytest

from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _created_workspace(tmp_path: Path) -> tuple[ResumableFilesystemWorkspace, Path, Path]:
    source = tmp_path / "source"
    source.mkdir()
    (source / "Module.bsl").write_text("Procedure A()\nEndProcedure\n", encoding="utf-8")
    state = tmp_path / "state"
    workspace = ResumableFilesystemWorkspace(source, state_root=state)
    return workspace, source, state


def test_reopen_restores_persisted_snapshot_identity_after_process_restart(tmp_path: Path) -> None:
    original, source, state_root = _created_workspace(tmp_path)
    baseline = original.create_task_baseline()
    original.write_bytes(WorkspacePath("Module.bsl"), b"Procedure B()\nEndProcedure\n")
    checkpoint = original.create_attempt_snapshot()
    workspace_id = original.workspace_id

    reopened = ResumableFilesystemWorkspace.reopen(
        source,
        state_root=state_root,
        workspace_id=workspace_id,
        snapshots=(baseline, checkpoint),
        task_baseline=baseline,
    )

    assert reopened.workspace_id == workspace_id
    assert reopened.diff(checkpoint).is_empty
    reopened.rollback_task()
    assert reopened.diff(baseline).is_empty
    reopened.cleanup()
    assert not state_root.exists()


def test_reopen_rejects_tampered_workspace_ownership_marker(tmp_path: Path) -> None:
    original, source, state_root = _created_workspace(tmp_path)
    baseline = original.create_task_baseline()
    (state_root / ".onec-agent-workspace-owned").write_text("0" * 32 + "\n", encoding="ascii")

    with pytest.raises(WorkspaceError) as raised:
        ResumableFilesystemWorkspace.reopen(
            source,
            state_root=state_root,
            workspace_id=original.workspace_id,
            snapshots=(baseline,),
            task_baseline=baseline,
        )

    assert raised.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert "marker" in str(raised.value)


def test_reopen_rejects_corrupted_snapshot_blob(tmp_path: Path) -> None:
    original, source, state_root = _created_workspace(tmp_path)
    baseline = original.create_task_baseline()
    item = baseline.files[0]
    (state_root / "blobs" / item.sha256).write_bytes(b"forged")

    with pytest.raises(WorkspaceError) as raised:
        ResumableFilesystemWorkspace.reopen(
            source,
            state_root=state_root,
            workspace_id=original.workspace_id,
            snapshots=(baseline,),
            task_baseline=baseline,
        )

    assert raised.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert "hash mismatch" in str(raised.value)


def test_reopen_requires_exact_original_workspace_id(tmp_path: Path) -> None:
    original, source, state_root = _created_workspace(tmp_path)
    baseline = original.create_task_baseline()

    with pytest.raises(WorkspaceError, match="workspace_id"):
        ResumableFilesystemWorkspace.reopen(
            source,
            state_root=state_root,
            workspace_id="invalid-id",
            snapshots=(baseline,),
            task_baseline=baseline,
        )
