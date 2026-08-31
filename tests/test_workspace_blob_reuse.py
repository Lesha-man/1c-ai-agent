from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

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
    original_store = cast(
        Callable[[Path, RootIdentity, str, bytes], None],
        getattr(workspace_module, "store_blob_anchored"),
    )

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


def test_incremental_snapshot_rereads_only_changed_source_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for index in range(256):
        path = source / "CommonModules" / f"Module{index:03d}" / "Ext" / "Module.bsl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"Procedure Test{index}()\nEndProcedure\n", encoding="utf-8")

    workspace = ResumableFilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()
        source_reads: list[tuple[str, ...]] = []
        original_read = cast(
            Callable[[Path, RootIdentity, tuple[str, ...]], bytes],
            getattr(workspace_module, "read_source_anchored"),
        )

        def counting_read(root: Path, identity: RootIdentity, parts: tuple[str, ...]) -> bytes:
            source_reads.append(parts)
            return original_read(root, identity, parts)

        monkeypatch.setattr(workspace_module, "read_source_anchored", counting_read)
        target_path = WorkspacePath("CommonModules/Module127/Ext/Module.bsl")
        workspace.write_bytes(target_path, b"Procedure Updated127()\nEndProcedure\n")

        current = workspace.create_attempt_snapshot()
        diff = workspace.diff(baseline)

        assert current.snapshot_id != baseline.snapshot_id
        assert tuple(item.path for item in diff.stats) == (target_path,)
        # The first incremental snapshot reads the one changed source. The subsequent
        # diff inherits that exact snapshot without rereading the other 255 files.
        assert source_reads == [("CommonModules", "Module127", "Ext", "Module.bsl")]
    finally:
        workspace.cleanup()


def test_incremental_snapshot_detects_same_size_rewrite_with_restored_mtime(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "Module.bsl"
    module.write_bytes(b"// OldNeedle\n")
    workspace = ResumableFilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()
        before = module.stat()
        time.sleep(0.01)
        module.write_bytes(b"// NewNeedle\n")
        os.utime(module, ns=(before.st_atime_ns, before.st_mtime_ns))

        current = workspace.create_attempt_snapshot()

        assert current.snapshot_id != baseline.snapshot_id
        assert (
            current.by_path()[WorkspacePath("Module.bsl")].sha256
            != baseline.by_path()[WorkspacePath("Module.bsl")].sha256
        )
    finally:
        workspace.cleanup()
