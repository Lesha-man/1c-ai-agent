from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_scan_propagates_walk_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"content\n")

    def failing_walk(
        top: os.PathLike[str] | str,
        topdown: bool = True,
        onerror: object | None = None,
        followlinks: bool = False,
    ) -> Iterator[tuple[str, list[str], list[str]]]:
        assert callable(onerror)
        onerror(PermissionError(13, "denied", str(Path(top) / "blocked")))
        yield from ()

    monkeypatch.setattr(workspace_module.os, "walk", failing_walk)
    workspace = FilesystemWorkspace(root)

    with pytest.raises(WorkspaceError) as captured:
        workspace.create_task_baseline()
    assert captured.value.kind is WorkspaceErrorKind.READ_FAILED
    assert "workspace traversal failed" in str(captured.value)


def test_scan_rejects_non_regular_entries_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "fifo-like.bsl"
    target.write_bytes(b"ordinary bytes used to simulate a non-regular entry")

    original = workspace_module.stat.S_ISREG
    monkeypatch.setattr(
        workspace_module.stat,
        "S_ISREG",
        lambda mode: False if target.lstat().st_mode == mode else original(mode),
    )

    workspace = FilesystemWorkspace(root)
    with pytest.raises(WorkspaceError) as captured:
        workspace.create_task_baseline()
    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert captured.value.path == WorkspacePath("fifo-like.bsl")
    assert "non-regular" in str(captured.value)


def test_diff_stats_count_content_lines_that_begin_with_plus_or_minus(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"++old\n--old\n")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("module.bsl"), b"++new\n--new\n")

    change = workspace.diff(baseline)
    assert len(change.stats) == 1
    stat = change.stats[0]
    assert stat.added_lines == 2
    assert stat.removed_lines == 2
    assert "+++new" in change.patch
    assert "---old" in change.patch


def test_diff_preserves_missing_final_newline_markers(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"before")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("module.bsl"), b"after")

    change = workspace.diff(baseline)
    assert "-before\n\\ No newline at end of file\n" in change.patch
    assert "+after\n\\ No newline at end of file\n" in change.patch
