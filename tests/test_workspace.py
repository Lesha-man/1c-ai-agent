from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations.workspace import FilesystemWorkspace
from tests.workspace_test_support import write_nested_or_skip_if_capability_unavailable
from tools.workspace import ChangeKind, Workspace, WorkspaceError, WorkspaceErrorKind, WorkspacePath


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _assert_cleaned_state_path(state_root: Path) -> None:
    if os.name == "nt":
        assert not state_root.exists()
    else:
        assert state_root.is_dir()
        assert [entry.name for entry in state_root.iterdir()] == ["blobs"]
        assert list((state_root / "blobs").iterdir()) == []


def test_snapshots_are_content_addressed_and_attempts_are_separate(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "src" / "Модуль.bsl", "Возврат 1;\r\n".encode())

    workspace = FilesystemWorkspace(root)
    contract: Workspace = workspace
    assert contract.workspace_id
    assert contract.workspace_id == workspace.workspace_id
    assert contract.root == root.resolve()

    baseline = workspace.create_task_baseline()
    unchanged_attempt = workspace.create_attempt_snapshot()
    assert baseline.snapshot_id == unchanged_attempt.snapshot_id
    assert baseline.files == unchanged_attempt.files

    write_nested_or_skip_if_capability_unavailable(
        workspace,
        WorkspacePath("src/Модуль.bsl"),
        "Возврат 2;\r\n".encode(),
    )
    changed_attempt = workspace.create_attempt_snapshot()
    assert changed_attempt.snapshot_id != baseline.snapshot_id
    assert workspace.create_task_baseline() == baseline


def test_diff_reports_added_modified_deleted_in_stable_order(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "b-delete.bsl", b"delete me\n")
    _write(root / "c-modify.bsl", b"line1\r\nline2\r\n")
    _write(root / "untouched.bsl", b"same\n")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("a-added.bsl"), "новый\n".encode())
    workspace.delete(WorkspacePath("b-delete.bsl"))
    workspace.write_bytes(WorkspacePath("c-modify.bsl"), b"line1\r\nchanged\r\n")

    change = workspace.diff(baseline)
    assert [stat.path.value for stat in change.stats] == [
        "a-added.bsl",
        "b-delete.bsl",
        "c-modify.bsl",
    ]
    assert [stat.kind for stat in change.stats] == [
        ChangeKind.ADDED,
        ChangeKind.DELETED,
        ChangeKind.MODIFIED,
    ]
    assert "--- /dev/null" in change.patch
    assert "+++ b/a-added.bsl" in change.patch
    assert "--- a/b-delete.bsl" in change.patch
    assert "+++ /dev/null" in change.patch
    assert "--- a/c-modify.bsl" in change.patch
    assert "+++ b/c-modify.bsl" in change.patch
    assert "untouched.bsl" not in change.patch
    assert not change.truncated


def test_attempt_and_task_rollback_restore_exact_bytes(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    original = b"baseline\r\n"
    accepted = "принято\n".encode()
    _write(root / "src" / "module.bsl", original)

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    write_nested_or_skip_if_capability_unavailable(
        workspace,
        WorkspacePath("src/module.bsl"),
        accepted,
    )
    attempt = workspace.create_attempt_snapshot()

    workspace.write_bytes(WorkspacePath("src/module.bsl"), b"bad attempt\n")
    workspace.write_bytes(WorkspacePath("temporary.bsl"), b"temporary\n")
    workspace.rollback_attempt(attempt)
    assert (root / "src" / "module.bsl").read_bytes() == accepted
    assert not (root / "temporary.bsl").exists()
    assert workspace.create_task_baseline() == baseline

    workspace.write_bytes(WorkspacePath("src/module.bsl"), b"later attempt\n")
    workspace.rollback_task()
    assert (root / "src" / "module.bsl").read_bytes() == original


def test_partial_write_failure_can_be_followed_by_attempt_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "a.bsl", b"A0\n")
    _write(root / "b.bsl", b"B0\n")

    workspace = FilesystemWorkspace(root)
    workspace.create_task_baseline()
    attempt = workspace.create_attempt_snapshot()
    workspace.write_bytes(WorkspacePath("a.bsl"), b"A1\n")

    original_write = workspace._write_atomic

    def fail_write(candidate: Path, content: bytes, logical_path: WorkspacePath) -> None:
        raise OSError("injected write failure")

    monkeypatch.setattr(workspace, "_write_atomic", fail_write)
    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("b.bsl"), b"B1\n")
    assert captured.value.kind is WorkspaceErrorKind.WRITE_FAILED

    monkeypatch.setattr(workspace, "_write_atomic", original_write)
    workspace.rollback_attempt(attempt)
    assert (root / "a.bsl").read_bytes() == b"A0\n"
    assert (root / "b.bsl").read_bytes() == b"B0\n"


def test_rollback_failure_preserves_structured_path_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "module.bsl", b"before\n")

    workspace = FilesystemWorkspace(root)
    snapshot = workspace.create_attempt_snapshot()
    workspace.write_bytes(WorkspacePath("module.bsl"), b"after\n")

    def fail_restore(candidate: Path, content: bytes, logical_path: WorkspacePath) -> None:
        raise WorkspaceError(
            WorkspaceErrorKind.WRITE_FAILED,
            "injected restore failure",
            path=logical_path,
        )

    monkeypatch.setattr(workspace, "_write_atomic", fail_restore)
    with pytest.raises(WorkspaceError) as captured:
        workspace.rollback_attempt(snapshot)
    assert captured.value.kind is WorkspaceErrorKind.RESTORE_FAILED
    assert captured.value.path == WorkspacePath("module.bsl")
    assert "injected restore failure" in str(captured.value)


def test_corrupt_blob_is_detected_before_restore_mutates_workspace(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "a.bsl", b"A0\n")
    _write(root / "b.bsl", b"B0\n")

    workspace = FilesystemWorkspace(root)
    snapshot = workspace.create_task_baseline()
    corrupt = next(item for item in snapshot.files if item.path == WorkspacePath("b.bsl"))
    (workspace.state_root / "blobs" / corrupt.sha256).write_bytes(b"corrupt")

    workspace.write_bytes(WorkspacePath("a.bsl"), b"A1\n")
    workspace.write_bytes(WorkspacePath("extra.bsl"), b"keep until preflight passes\n")

    with pytest.raises(WorkspaceError) as captured:
        workspace.rollback_task()
    assert captured.value.kind is WorkspaceErrorKind.SNAPSHOT_CORRUPT
    assert (root / "a.bsl").read_bytes() == b"A1\n"
    assert (root / "extra.bsl").read_bytes() == b"keep until preflight passes\n"


def test_allowed_and_excluded_roots_are_enforced(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "src" / "module.bsl", b"source\n")
    _write(root / "generated" / "cache.txt", b"cache\n")
    _write(root / "docs" / "readme.md", b"docs\n")

    workspace = FilesystemWorkspace(
        root,
        allowed_roots=(WorkspacePath("src"), WorkspacePath("generated")),
        excluded_roots=(WorkspacePath("generated"),),
    )
    baseline = workspace.create_task_baseline()
    assert [item.path.value for item in baseline.files] == ["src/module.bsl"]

    _write(root / "generated" / "cache.txt", b"changed outside task diff\n")
    assert workspace.diff(baseline).is_empty

    with pytest.raises(WorkspaceError) as captured:
        workspace.write_bytes(WorkspacePath("docs/readme.md"), b"nope\n")
    assert captured.value.kind is WorkspaceErrorKind.OUTSIDE_WORKSPACE


def test_workspace_path_rejects_traversal_absolute_drive_and_ads() -> None:
    for invalid in (
        "../escape",
        "/absolute",
        r"C:\work\module.bsl",
        "dir/module.bsl:payload",
    ):
        with pytest.raises(ValueError):
            WorkspacePath(invalid)


def test_link_like_workspace_entry_is_rejected_without_os_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    link_like = root / "link.bsl"
    link_like.write_bytes(b"ordinary file used to simulate a reparse point")
    workspace = FilesystemWorkspace(root)
    original_lstat = Path.lstat

    def fake_link_lstat(candidate: Path) -> object:
        if candidate == link_like:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
        return original_lstat(candidate)

    monkeypatch.setattr(Path, "lstat", fake_link_lstat)

    with pytest.raises(WorkspaceError) as captured:
        workspace.read_bytes(WorkspacePath("link.bsl"))
    assert captured.value.kind is WorkspaceErrorKind.LINK_ESCAPE


def test_link_like_workspace_root_is_rejected_without_os_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "source").absolute()
    root.mkdir()

    original = FilesystemWorkspace._is_link_like
    monkeypatch.setattr(
        FilesystemWorkspace,
        "_is_link_like",
        staticmethod(lambda path: path == root or original(path)),
    )

    with pytest.raises(WorkspaceError) as captured:
        FilesystemWorkspace(root)
    assert captured.value.kind is WorkspaceErrorKind.INVALID_PATH


def test_state_root_must_be_new_and_outside_workspace(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()

    with pytest.raises(WorkspaceError):
        FilesystemWorkspace(root, state_root=root / "state")

    existing = tmp_path / "existing-state"
    existing.mkdir()
    with pytest.raises(WorkspaceError):
        FilesystemWorkspace(root, state_root=existing)

    requested = tmp_path / "owned-state"
    workspace = FilesystemWorkspace(root, state_root=requested)
    assert workspace.state_root == requested
    workspace.cleanup()
    _assert_cleaned_state_path(requested)
    workspace.cleanup()


def test_cleanup_refuses_ownership_marker_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)
    marker = workspace.state_root / ".onec-agent-workspace-owned"
    marker.write_text("someone-else\n", encoding="ascii")

    with pytest.raises(WorkspaceError) as captured:
        workspace.cleanup()
    assert captured.value.kind is WorkspaceErrorKind.CLEANUP_FAILED
    assert workspace.state_root.exists()


def test_cleanup_is_idempotent_and_post_cleanup_use_fails(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    workspace = FilesystemWorkspace(root)
    state_root = workspace.state_root
    workspace.create_task_baseline()

    workspace.cleanup()
    workspace.cleanup()
    _assert_cleaned_state_path(state_root)
    assert root.exists()

    with pytest.raises(WorkspaceError) as captured:
        workspace.create_attempt_snapshot()
    assert captured.value.kind is WorkspaceErrorKind.CLEANUP_FAILED


def test_diff_patch_is_bounded_and_binary_change_is_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    _write(root / "large.txt", ("line\n" * 200).encode())
    _write(root / "binary.bin", b"\x00\xff\x01")

    workspace = FilesystemWorkspace(root)
    baseline = workspace.create_task_baseline()
    workspace.write_bytes(WorkspacePath("large.txt"), ("changed\n" * 200).encode())
    workspace.write_bytes(WorkspacePath("binary.bin"), b"\x00\xfe\x02")

    change = workspace.diff(baseline, max_patch_chars=240)
    assert change.truncated
    assert len(change.patch) <= 240
    assert change.patch.endswith("... [patch truncated]\n")
    assert [item.path.value for item in change.stats] == ["binary.bin", "large.txt"]
