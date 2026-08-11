from __future__ import annotations

import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def test_path_probe_permission_error_is_structured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    blocked = root / "blocked"
    blocked.mkdir(parents=True)
    workspace = FilesystemWorkspace(root)
    original_lstat = Path.lstat

    def fail_blocked_probe(candidate: Path) -> object:
        if candidate == blocked:
            raise PermissionError("injected traversal denial")
        return original_lstat(candidate)

    monkeypatch.setattr(Path, "lstat", fail_blocked_probe)

    with pytest.raises(WorkspaceError) as captured:
        workspace.read_bytes(WorkspacePath("blocked/module.bsl"))
    assert captured.value.kind is WorkspaceErrorKind.READ_FAILED
    assert captured.value.path == WorkspacePath("blocked/module.bsl")
    assert "injected traversal denial" in str(captured.value)


def test_snapshot_blob_non_regular_entry_is_rejected_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    source = root / "module.bsl"
    source.write_bytes(b"baseline\n")
    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    digest = baseline.files[0].sha256
    blob = workspace.state_root / "blobs" / digest
    original_lstat = Path.lstat
    original_read_bytes = Path.read_bytes

    def fake_blob_type(candidate: Path) -> object:
        if candidate == blob:
            return SimpleNamespace(st_mode=stat.S_IFIFO, st_file_attributes=0)
        return original_lstat(candidate)

    def reject_blob_read(candidate: Path) -> bytes:
        if candidate == blob:
            raise AssertionError("non-regular snapshot blob must not be opened")
        return original_read_bytes(candidate)

    monkeypatch.setattr(Path, "lstat", fake_blob_type)
    monkeypatch.setattr(Path, "read_bytes", reject_blob_read)

    with pytest.raises(WorkspaceError) as store_error:
        workspace.create_attempt_snapshot()
    assert store_error.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT

    source.write_bytes(b"changed\n")
    with pytest.raises(WorkspaceError) as read_error:
        workspace.diff(baseline)
    assert read_error.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
