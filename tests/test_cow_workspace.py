from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from integrations.cow_runtime_tools import _cow_mutation_roots
from integrations.cow_workspace import CopyOnWriteFilesystemWorkspace
from tools.onec import ConfigurationTarget
from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath


class _CountingCowWorkspace(CopyOnWriteFilesystemWorkspace):
    def __init__(self, workspace_root: Path, *, state_root: Path) -> None:
        self.source_reads = 0
        super().__init__(workspace_root, state_root=state_root)

    def read_bytes(self, path: WorkspacePath) -> bytes:
        self.source_reads += 1
        return super().read_bytes(path)


def _write_tree(root: Path, *, count: int = 32) -> tuple[Path, ...]:
    paths: list[Path] = []
    for index in range(count):
        path = root / "CommonModules" / f"Module{index:03d}" / "Ext" / "Module.bsl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"Procedure Test{index}()\nEndProcedure\n",
            encoding="utf-8",
        )
        paths.append(path)
    return tuple(paths)


def test_cow_initial_baseline_does_not_read_source_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    paths = _write_tree(source, count=48)
    workspace = _CountingCowWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()

        assert len(baseline.files) == len(paths)
        assert workspace.source_reads == 0
        assert workspace.quick_snapshot_matches(baseline) is True
        assert workspace.source_reads == 0
    finally:
        workspace.cleanup()


def test_cow_write_materializes_only_target_and_rolls_back(tmp_path: Path) -> None:
    source = tmp_path / "source"
    paths = _write_tree(source, count=24)
    workspace = _CountingCowWorkspace(source, state_root=tmp_path / "state")
    target = WorkspacePath(paths[7].relative_to(source).as_posix())
    original = paths[7].read_bytes()
    replacement = b"Procedure Changed()\nEndProcedure\n"
    try:
        baseline = workspace.create_task_baseline()
        assert workspace.source_reads == 0

        workspace.write_bytes(target, replacement)
        diff = workspace.diff(baseline)

        assert tuple(item.path for item in diff.stats) == (target,)
        assert workspace.source_reads < len(paths)
        workspace.rollback_task()
        assert paths[7].read_bytes() == original
        assert workspace.quick_snapshot_matches(baseline) is True
        assert workspace.create_attempt_snapshot().snapshot_id == baseline.snapshot_id
        for index, path in enumerate(paths):
            if index != 7:
                assert b"Changed" not in path.read_bytes()
    finally:
        workspace.cleanup()


def test_cow_reopen_uses_durable_original_for_rollback(tmp_path: Path) -> None:
    source = tmp_path / "source"
    paths = _write_tree(source, count=8)
    state_root = tmp_path / "state"
    target = WorkspacePath(paths[2].relative_to(source).as_posix())
    original = paths[2].read_bytes()

    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=state_root)
    baseline = workspace.create_task_baseline()
    workspace_id = workspace.workspace_id
    workspace.write_bytes(target, b"Procedure Interrupted()\nEndProcedure\n")

    reopened = CopyOnWriteFilesystemWorkspace.reopen(
        source,
        state_root=state_root,
        workspace_id=workspace_id,
        snapshots=(baseline,),
        task_baseline=baseline,
    )
    try:
        reopened.rollback_task()
        assert paths[2].read_bytes() == original
        assert reopened.create_attempt_snapshot().snapshot_id == baseline.snapshot_id
    finally:
        reopened.cleanup()


def test_cow_unprepared_external_change_fails_closed(tmp_path: Path) -> None:
    source = tmp_path / "source"
    paths = _write_tree(source, count=4)
    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        workspace.create_task_baseline()
        paths[1].write_text("Procedure External()\nEndProcedure\n", encoding="utf-8")

        with pytest.raises(WorkspaceError) as raised:
            workspace.rollback_task()

        assert raised.value.kind in {
            WorkspaceErrorKind.SNAPSHOT_CORRUPT,
            WorkspaceErrorKind.RESTORE_FAILED,
        }
    finally:
        workspace.cleanup()


def test_cow_full_rollback_preparation_restores_external_changes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    paths = _write_tree(source, count=4)
    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    added = source / "unexpected.txt"
    original = paths[1].read_bytes()
    try:
        baseline = workspace.create_task_baseline()
        workspace.prepare_full_rollback(baseline)

        paths[1].write_text("Procedure External()\nEndProcedure\n", encoding="utf-8")
        added.write_text("unexpected\n", encoding="utf-8")

        workspace.rollback_task()

        assert paths[1].read_bytes() == original
        assert not added.exists()
    finally:
        workspace.cleanup()


def test_cow_prepared_new_file_is_removed_by_rollback(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _write_tree(source, count=2)
    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    added = WorkspacePath("CommonModules/NewModule/Ext/Module.bsl")
    try:
        workspace.create_task_baseline()
        workspace.write_bytes(added, b"Procedure NewOne()\nEndProcedure\n")
        assert source.joinpath(*added.parts).is_file()

        workspace.rollback_task()

        assert not source.joinpath(*added.parts).exists()
    finally:
        workspace.cleanup()


def test_cow_prepared_root_forces_exact_post_dump_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = source / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    sibling = source / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    target.parent.mkdir(parents=True)
    sibling.parent.mkdir(parents=True)
    target.write_text("Procedure Item()\nEndProcedure\n", encoding="utf-8")
    sibling.write_text("Procedure Shared()\nEndProcedure\n", encoding="utf-8")

    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    target_path = WorkspacePath(target.relative_to(source).as_posix())
    sibling_path = WorkspacePath(sibling.relative_to(source).as_posix())
    try:
        baseline = workspace.create_task_baseline()
        initial_target_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        assert baseline.by_path()[target_path].sha256 != initial_target_sha

        workspace.prepare_mutation_root(WorkspacePath("Catalogs/Items"))
        after_prepare = workspace.create_attempt_snapshot()

        assert (
            after_prepare.by_path()[target_path].sha256
            == hashlib.sha256(target.read_bytes()).hexdigest()
        )
        assert (
            after_prepare.by_path()[sibling_path].sha256 == baseline.by_path()[sibling_path].sha256
        )
    finally:
        workspace.cleanup()


def test_cow_root_preparation_does_not_rescan_whole_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    target = source / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    target.parent.mkdir(parents=True)
    target.write_text("Procedure Item()\nEndProcedure\n", encoding="utf-8")
    _write_tree(source, count=64)
    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        workspace.create_task_baseline()

        def refuse_full_scan(*args: object, **kwargs: object) -> object:
            del args, kwargs
            raise AssertionError("target COW preparation must not rescan the full workspace")

        monkeypatch.setattr(workspace, "_scan_generation", refuse_full_scan)
        workspace.prepare_mutation_root(WorkspacePath("Catalogs/Items"))
    finally:
        workspace.cleanup()


def test_cow_root_preparation_checks_stop_inside_target_scan(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target_root = source / "Catalogs" / "Items"
    for index in range(32):
        target = target_root / "Forms" / f"Form{index:03d}" / "Ext" / "Form.xml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"<Form>{index}</Form>", encoding="utf-8")
    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    calls = 0

    class Stopped(RuntimeError):
        pass

    def check() -> None:
        nonlocal calls
        calls += 1
        if calls >= 8:
            raise Stopped

    try:
        workspace.create_task_baseline()
        with pytest.raises(Stopped):
            workspace.prepare_mutation_root(WorkspacePath("Catalogs/Items"), check)
        assert calls == 8
    finally:
        workspace.cleanup()


def test_cow_dump_roots_cover_metadata_xml_and_descendants() -> None:
    assert _cow_mutation_roots(ConfigurationTarget("Catalog", "Items")) == (
        WorkspacePath("Catalogs/Items.xml"),
        WorkspacePath("Catalogs/Items"),
    )
    child_roots = _cow_mutation_roots(
        ConfigurationTarget("Catalog", "Items", ("Forms", "ObjectForm"))
    )
    assert child_roots == (
        WorkspacePath("Catalogs/Items.xml"),
        WorkspacePath("Catalogs/Items"),
    )


def test_cow_dump_roots_restore_root_xml_and_descendants_after_external_dump(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    root_xml = source / "Catalogs" / "Items.xml"
    descendant = source / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    descendant.parent.mkdir(parents=True)
    root_xml.write_bytes(b"<Catalog><Name>Items</Name></Catalog>")
    descendant.write_bytes(b"Procedure Before()\nEndProcedure\n")

    workspace = CopyOnWriteFilesystemWorkspace(source, state_root=tmp_path / "state")
    original_xml = root_xml.read_bytes()
    original_descendant = descendant.read_bytes()
    try:
        workspace.create_task_baseline()
        for root in _cow_mutation_roots(ConfigurationTarget("Catalog", "Items")):
            workspace.prepare_mutation_root(root)

        root_xml.write_bytes(b"<Catalog><Name>Changed</Name></Catalog>")
        descendant.write_bytes(b"Procedure After()\nEndProcedure\n")

        workspace.rollback_task()

        assert root_xml.read_bytes() == original_xml
        assert descendant.read_bytes() == original_descendant
    finally:
        workspace.cleanup()
