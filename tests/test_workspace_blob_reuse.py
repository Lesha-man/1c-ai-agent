from __future__ import annotations

from pathlib import Path

import pytest

import integrations.workspace as workspace_module
from integrations._workspace_atomic import RootIdentity
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def test_unchanged_exact_snapshots_do_not_reread_validated_blob_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.bsl").write_bytes(b"A\n")
    (source / "b.bsl").write_bytes(b"B\n")
    workspace = ResumableFilesystemWorkspace(source, state_root=tmp_path / "state")

    calls: list[str] = []
    original_store = getattr(workspace_module, "store_blob_anchored")

    def counting_store(
        blob_root: Path,
        expected_identity: RootIdentity,
        digest: str,
        content: bytes,
    ) -> None:
        calls.append(digest)
        original_store(blob_root, expected_identity, digest, content)

    monkeypatch.setattr(workspace_module, "store_blob_anchored", counting_store)

    baseline = workspace.create_task_baseline()
    assert len(calls) == 2
    assert workspace.create_attempt_snapshot() == baseline
    assert workspace.create_attempt_snapshot() == baseline
    assert len(calls) == 2

    # Skipping redundant store validation is not a restore trust shortcut. A blob
    # corrupted after capture is still exact-read and rejected before rollback mutates.
    corrupt = baseline.by_path()[WorkspacePath("b.bsl")]
    (workspace.state_root / "blobs" / corrupt.sha256).write_bytes(b"corrupt")
    workspace.write_bytes(WorkspacePath("a.bsl"), b"changed\n")
    with pytest.raises(WorkspaceError) as raised:
        workspace.rollback_task()
    assert raised.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert (source / "a.bsl").read_bytes() == b"changed\n"
