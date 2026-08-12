from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

import integrations.workspace as workspace_module
from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_scan_propagates_walk_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr("integrations.workspace.os.walk", failing_walk)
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

    original = stat.S_ISREG
    monkeypatch.setattr(
        "integrations.workspace.stat.S_ISREG",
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


@pytest.mark.skipif(
    os.name != "nt",
    reason=(
        "portable shape-conflict rollback is proven on Windows; Linux kernel-confined nested "
        "removal has dedicated capability-aware coverage"
    ),
)
def test_rollback_restores_file_replaced_by_nested_directory_tree(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    target = root / "node"
    _write(target, b"baseline\n")

    workspace = FilesystemWorkspace(root)
    snapshot = workspace.create_attempt_snapshot()
    target.unlink()
    target.mkdir()
    _write(target / "nested" / "deeper" / "attempt.bsl", b"attempt\n")

    workspace.rollback_attempt(snapshot)
    assert target.is_file()
    assert target.read_bytes() == b"baseline\n"


def test_post_restore_scan_failure_is_classified_as_restore_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"before\n")

    workspace = FilesystemWorkspace(root)
    snapshot = workspace.create_attempt_snapshot()
    workspace.write_bytes(WorkspacePath("module.bsl"), b"after\n")
    original_scan = workspace._scan_current
    scan_calls = 0

    def fail_verification_scan(
        *, include_bytes: bool
    ) -> dict[WorkspacePath, tuple[str, int, bytes]]:
        nonlocal scan_calls
        scan_calls += 1
        if scan_calls == 2:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                "injected post-restore scan failure",
                path=WorkspacePath("module.bsl"),
            )
        return original_scan(include_bytes=include_bytes)

    monkeypatch.setattr(workspace, "_scan_current", fail_verification_scan)
    with pytest.raises(WorkspaceError) as captured:
        workspace.rollback_attempt(snapshot)
    assert captured.value.kind is WorkspaceErrorKind.RESTORE_FAILED
    assert captured.value.path == WorkspacePath("module.bsl")
    assert "injected post-restore scan failure" in str(captured.value)


def test_diff_emits_fallback_records_for_empty_file_presence_changes(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "deleted.txt", b"")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.delete(WorkspacePath("deleted.txt"))
    workspace.write_bytes(WorkspacePath("added.txt"), b"")

    change = workspace.diff(baseline)
    assert "Byte/state change (added):" in change.patch
    assert "Byte/state change (deleted):" in change.patch
    assert "--- /dev/null\n+++ b/added.txt\n" in change.patch
    assert "--- a/deleted.txt\n+++ /dev/null\n" in change.patch


def test_diff_emits_fallback_record_for_encoding_only_change(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"\xef\xbb\xbfline\n")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("module.bsl"), b"line\n")

    change = workspace.diff(baseline)
    assert "Byte/state change (modified):" in change.patch
    assert "--- a/module.bsl\n+++ b/module.bsl\n" in change.patch


def test_file_operations_reject_replaced_workspace_root(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"baseline\n")
    workspace = FilesystemWorkspace(root)

    original_root = tmp_path / "original-source"
    root.rename(original_root)
    root.mkdir()
    _write(root / "module.bsl", b"replacement\n")

    with pytest.raises(WorkspaceError) as read_error:
        workspace.read_bytes(WorkspacePath("module.bsl"))
    assert read_error.value.kind is WorkspaceErrorKind.LINK_ESCAPE

    with pytest.raises(WorkspaceError) as write_error:
        workspace.write_bytes(WorkspacePath("module.bsl"), b"overwritten\n")
    assert write_error.value.kind is WorkspaceErrorKind.LINK_ESCAPE

    with pytest.raises(WorkspaceError) as delete_error:
        workspace.delete(WorkspacePath("module.bsl"))
    assert delete_error.value.kind is WorkspaceErrorKind.LINK_ESCAPE

    with pytest.raises(WorkspaceError) as snapshot_error:
        workspace.create_attempt_snapshot()
    assert snapshot_error.value.kind is WorkspaceErrorKind.LINK_ESCAPE
    assert (root / "module.bsl").read_bytes() == b"replacement\n"


def test_reused_blob_read_failure_is_snapshot_corruption(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"content\n")
    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    digest = baseline.files[0].sha256
    blob = workspace.state_root / "blobs" / digest
    blob.unlink()
    blob.mkdir()

    with pytest.raises(WorkspaceError) as captured:
        workspace.create_attempt_snapshot()
    assert captured.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert digest in str(captured.value)


def test_cleanup_rejects_replaced_state_root_even_with_copied_marker(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    workspace = FilesystemWorkspace(root, state_root=state)
    marker_name = workspace._ownership_marker.name

    original_state = tmp_path / "original-state"
    state.rename(original_state)
    state.mkdir()
    _write(state / marker_name, (original_state / marker_name).read_bytes())
    _write(state / "caller-owned.txt", b"keep\n")

    with pytest.raises(WorkspaceError) as captured:
        workspace.cleanup()
    assert captured.value.kind is WorkspaceErrorKind.CLEANUP_FAILED
    assert (state / "caller-owned.txt").read_bytes() == b"keep\n"


def test_snapshot_rejects_replaced_state_root(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"content\n")
    state = tmp_path / "state"
    workspace = FilesystemWorkspace(root, state_root=state)

    original_state = tmp_path / "original-state"
    state.rename(original_state)
    state.mkdir()
    (state / "blobs").mkdir()

    with pytest.raises(WorkspaceError) as captured:
        workspace.create_attempt_snapshot()
    assert captured.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT


def test_new_blob_write_failure_is_snapshot_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"content\n")
    workspace = FilesystemWorkspace(root)

    def fail_store(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(workspace_module, "store_blob_anchored", fail_store)
    with pytest.raises(WorkspaceError) as captured:
        workspace.create_task_baseline()
    assert captured.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert "persist snapshot blob" in str(captured.value)


def test_relative_path_classifies_nonportable_on_disk_name(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)

    with pytest.raises(WorkspaceError) as captured:
        workspace._relative_path(root / "bad:name")
    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH
    assert "non-portable path" in str(captured.value)


def test_cleanup_classifies_undecodable_ownership_marker(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    workspace = FilesystemWorkspace(root, state_root=state)
    workspace._ownership_marker.write_bytes(b"\xff")

    with pytest.raises(WorkspaceError) as captured:
        workspace.cleanup()
    assert captured.value.kind is WorkspaceErrorKind.CLEANUP_FAILED
    assert state.exists()


def test_snapshot_rejects_replaced_blob_store_before_persisting(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"content\n")
    state = tmp_path / "state"
    workspace = FilesystemWorkspace(root, state_root=state)

    blob_root = state / "blobs"
    original_blob_root = state / "original-blobs"
    blob_root.rename(original_blob_root)
    blob_root.mkdir()
    _write(blob_root / "caller-owned.txt", b"keep\n")

    with pytest.raises(WorkspaceError) as captured:
        workspace.create_task_baseline()
    assert captured.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert (blob_root / "caller-owned.txt").read_bytes() == b"keep\n"


def test_cleanup_rejects_replaced_blob_store_and_preserves_contents(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "state"
    workspace = FilesystemWorkspace(root, state_root=state)

    blob_root = state / "blobs"
    original_blob_root = state / "original-blobs"
    blob_root.rename(original_blob_root)
    blob_root.mkdir()
    _write(blob_root / "caller-owned.txt", b"keep\n")

    with pytest.raises(WorkspaceError) as captured:
        workspace.cleanup()
    assert captured.value.kind is WorkspaceErrorKind.CLEANUP_FAILED
    assert state.exists()
    assert (blob_root / "caller-owned.txt").read_bytes() == b"keep\n"


def test_binary_added_and_deleted_patches_use_dev_null_endpoints(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "deleted.bin", b"\xff")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.delete(WorkspacePath("deleted.bin"))
    workspace.write_bytes(WorkspacePath("added.bin"), b"\xfe")

    change = workspace.diff(baseline)
    assert "Binary files /dev/null and b/added.bin differ\n" in change.patch
    assert "Binary files a/deleted.bin and /dev/null differ\n" in change.patch
