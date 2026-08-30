from __future__ import annotations

import os
from pathlib import Path

from integrations.resumable_workspace import ResumableFilesystemWorkspace


def _bump_mtime(path: Path) -> None:
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))


def test_quick_snapshot_observation_detects_unrelated_metadata_change(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = source / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    unrelated = source / "CommonModules" / "Other" / "Ext" / "Module.bsl"
    target.parent.mkdir(parents=True)
    unrelated.parent.mkdir(parents=True)
    target.write_text("Procedure Target()\nEndProcedure\n", encoding="utf-8")
    unrelated.write_text("Procedure Other()\nEndProcedure\n", encoding="utf-8")

    workspace = ResumableFilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()
        assert workspace.quick_snapshot_matches(baseline) is True

        original = unrelated.read_bytes()
        unrelated.write_bytes(b"X" * len(original))
        _bump_mtime(unrelated)

        assert workspace.quick_snapshot_matches(baseline) is False
        exact = workspace.create_attempt_snapshot()
        assert exact.snapshot_id != baseline.snapshot_id
    finally:
        workspace.cleanup()


def test_reopened_workspace_requires_exact_observation_before_quick_reuse(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    module.parent.mkdir(parents=True)
    module.write_text("Procedure Shared()\nEndProcedure\n", encoding="utf-8")
    state_root = tmp_path / "state"

    original = ResumableFilesystemWorkspace(source, state_root=state_root)
    baseline = original.create_task_baseline()
    workspace_id = original.workspace_id

    reopened = ResumableFilesystemWorkspace.reopen(
        source,
        state_root=state_root,
        workspace_id=workspace_id,
        snapshots=(baseline,),
        task_baseline=baseline,
    )
    try:
        assert reopened.quick_snapshot_matches(baseline) is None
        exact = reopened.create_attempt_snapshot()
        assert exact.snapshot_id == baseline.snapshot_id
        assert reopened.quick_snapshot_matches(exact) is True
    finally:
        reopened.cleanup()
