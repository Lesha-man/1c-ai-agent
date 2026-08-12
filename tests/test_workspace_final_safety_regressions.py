from __future__ import annotations

import os
from pathlib import Path

import pytest

import integrations._workspace_safe_io as safe_io
from integrations._workspace_atomic import AnchoredPathError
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

    if os.name == "nt":
        original_windows_validator = safe_io._win_require_single_link_regular

        def reject_blob_windows(info: object, label: str) -> None:
            if "snapshot blob" in label:
                raise AnchoredPathError("simulated non-regular snapshot blob")
            original_windows_validator(info, label)

        monkeypatch.setattr(
            safe_io,
            "_win_require_single_link_regular",
            reject_blob_windows,
        )
    else:
        original_posix_validator = safe_io._require_single_link_regular

        def reject_blob_posix(info: os.stat_result, label: str) -> None:
            if "snapshot blob" in label:
                raise AnchoredPathError("simulated non-regular snapshot blob")
            original_posix_validator(info, label)

        monkeypatch.setattr(
            safe_io,
            "_require_single_link_regular",
            reject_blob_posix,
        )

    with pytest.raises(WorkspaceError) as store_error:
        workspace.create_attempt_snapshot()
    assert store_error.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT

    source.write_bytes(b"changed\n")
    with pytest.raises(WorkspaceError) as read_error:
        workspace.diff(baseline)
    assert read_error.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
