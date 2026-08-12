from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from integrations import _workspace_atomic as atomic
from integrations import _workspace_safe_io as safe_io
from integrations import _workspace_safe_remove as safe_remove
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux root-delete routing")
def test_root_level_linux_delete_does_not_require_landlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "extra.bsl"
    target.write_bytes(b"extra")
    identity = atomic.capture_root_identity(root)

    def reject_landlock(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("root-level deletion must not call the Landlock helper")

    monkeypatch.setattr(safe_remove, "remove_linux_file", reject_landlock)

    safe_remove.remove_file_anchored(root, identity, ("extra.bsl",))

    assert not target.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows native-handle regression")
@pytest.mark.parametrize("operation", ["read", "write"])
def test_rejected_windows_source_handle_does_not_keep_target_locked(
    tmp_path: Path,
    operation: str,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    external = tmp_path / "external.bsl"
    external.write_bytes(b"outside")
    target = root / "linked.bsl"
    os.link(external, target)
    workspace = FilesystemWorkspace(root)

    with pytest.raises(WorkspaceError) as captured:
        if operation == "read":
            workspace.read_bytes(WorkspacePath("linked.bsl"))
        else:
            workspace.write_bytes(WorkspacePath("linked.bsl"), b"attempt")

    assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    renamed = root / "renamed.bsl"
    target.rename(renamed)
    assert renamed.exists()
    assert external.read_bytes() == b"outside"


@pytest.mark.skipif(os.name != "nt", reason="Windows native-handle regression")
def test_rejected_windows_blob_handle_does_not_keep_blob_locked(tmp_path: Path) -> None:
    blob_root = tmp_path / "blobs"
    blob_root.mkdir()
    external = tmp_path / "external-blob"
    external.write_bytes(b"blob")
    digest = "a" * 64
    target = blob_root / digest
    os.link(external, target)
    identity = atomic.capture_root_identity(blob_root)

    with pytest.raises(atomic.AnchoredPathError):
        safe_io.read_blob_anchored(blob_root, identity, digest)

    renamed = blob_root / ("b" * 64)
    target.rename(renamed)
    assert renamed.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux openat2 race regression")
def test_linux_write_reports_target_moved_out_after_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "module.bsl"
    target.write_bytes(b"before")
    outside = tmp_path / "moved-out.bsl"
    workspace = FilesystemWorkspace(root)
    original_write_all = safe_io._write_all

    def move_then_write(fd: int, content: bytes) -> None:
        target.rename(outside)
        original_write_all(fd, content)

    monkeypatch.setattr(safe_io, "_write_all", move_then_write)

    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("module.bsl"), b"after")

    assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert not target.exists()
    assert outside.read_bytes() == b"after"


def test_bounded_diff_keeps_all_stats_after_patch_budget_is_exhausted(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    first = root / "first.bsl"
    second = root / "second.bsl"
    first.write_text("".join(f"first-{index}\n" for index in range(200)), encoding="utf-8")
    second.write_text("".join(f"second-{index}\n" for index in range(200)), encoding="utf-8")
    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()

    first.write_text("".join(f"changed-first-{index}\n" for index in range(200)), encoding="utf-8")
    second.write_text(
        "".join(f"changed-second-{index}\n" for index in range(200)),
        encoding="utf-8",
    )

    diff = workspace.diff(baseline, max_patch_chars=80)

    assert diff.truncated
    assert len(diff.patch) <= 80
    assert {item.path.value for item in diff.stats} == {"first.bsl", "second.bsl"}
    assert all(item.added_lines > 0 for item in diff.stats)
    assert all(item.removed_lines > 0 for item in diff.stats)
