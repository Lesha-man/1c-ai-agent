from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from integrations import resumable_workspace as resumable_module
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.workspace import WorkspacePath


def _write_configuration_tree(root: Path, count: int = 48) -> dict[str, bytes]:
    root.mkdir()
    files: dict[str, bytes] = {"Configuration.xml": b"<Configuration />\n"}
    for index in range(count):
        relative = f"Catalogs/C{index:03d}/Ext/ObjectModule.bsl"
        files[relative] = f"// module {index}\nProcedure P{index}()\nEndProcedure\n".encode()
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return files


def test_resumable_workspace_snapshots_full_tree_and_rolls_back_unrelated_changes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    original = _write_configuration_tree(root)
    workspace = ResumableFilesystemWorkspace(root, state_root=tmp_path / "state")

    baseline = workspace.create_task_baseline()
    assert {item.path.value for item in baseline.files} == set(original)

    target = WorkspacePath("Catalogs/C000/Ext/ObjectModule.bsl")
    unrelated = WorkspacePath("Catalogs/C047/Ext/ObjectModule.bsl")
    workspace.write_bytes(target, b"changed target\n")
    workspace.write_bytes(unrelated, b"changed unrelated\n")

    checkpoint = workspace.create_attempt_snapshot()
    assert checkpoint.snapshot_id != baseline.snapshot_id
    diff = workspace.diff(baseline)
    assert {item.path.value for item in diff.stats} == {target.value, unrelated.value}

    workspace.rollback_task()
    restored = workspace.create_attempt_snapshot()
    assert restored.snapshot_id == baseline.snapshot_id
    assert workspace.read_bytes(target) == original[target.value]
    assert workspace.read_bytes(unrelated) == original[unrelated.value]
    workspace.cleanup()


def test_resumable_workspace_parallelizes_real_anchored_snapshot_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspace"
    _write_configuration_tree(root, count=24)
    workspace = ResumableFilesystemWorkspace(root, state_root=tmp_path / "state")
    real_read = resumable_module.read_source_anchored
    lock = threading.Lock()
    active = 0
    max_active = 0

    def observed_read(*args: Any, **kwargs: Any) -> bytes:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.01)
            return real_read(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(resumable_module, "read_source_anchored", observed_read)

    baseline = workspace.create_task_baseline()

    assert len(baseline.files) == 25
    assert max_active > 1
    workspace.cleanup()
