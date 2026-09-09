from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspacePath


class _InstrumentedWorkspace(FilesystemWorkspace):
    def __init__(self, workspace_root: Path, *, state_root: Path) -> None:
        self.scan_threads: set[int] = set()
        self._scan_threads_lock = threading.Lock()
        super().__init__(workspace_root, state_root=state_root)

    def _add_scanned_file(
        self,
        candidate: Path,
        found: dict[WorkspacePath, tuple[str, int, bytes]],
        include_bytes: bool,
    ) -> None:
        with self._scan_threads_lock:
            self.scan_threads.add(threading.get_ident())
        time.sleep(0.01)
        super()._add_scanned_file(candidate, found, include_bytes)


def test_exact_workspace_snapshot_hashes_files_concurrently(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    expected: dict[str, bytes] = {}
    for index in range(32):
        relative = f"Catalogs/Item{index:02d}/Ext/ObjectModule.bsl"
        payload = f"Procedure Test{index}()\nEndProcedure\n".encode()
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        expected[relative] = payload

    workspace = _InstrumentedWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()

        assert len(workspace.scan_threads) > 1
        actual = {item.path.value: item for item in baseline.files}
        assert set(actual) == set(expected)
        for relative, payload in expected.items():
            assert actual[relative].size == len(payload)
            assert actual[relative].sha256 == hashlib.sha256(payload).hexdigest()
    finally:
        workspace.cleanup()


def test_parallel_exact_scan_still_detects_unrelated_changes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = source / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    unrelated = source / "CommonModules" / "Other" / "Ext" / "Module.bsl"
    target.parent.mkdir(parents=True)
    unrelated.parent.mkdir(parents=True)
    target.write_text("Procedure Target()\nEndProcedure\n", encoding="utf-8")
    unrelated.write_text("Procedure Other()\nEndProcedure\n", encoding="utf-8")

    workspace = FilesystemWorkspace(source, state_root=tmp_path / "state")
    try:
        baseline = workspace.create_task_baseline()
        unrelated.write_text("Procedure Changed()\nEndProcedure\n", encoding="utf-8")

        diff = workspace.diff(baseline)

        assert tuple(item.path.value for item in diff.stats) == (
            "CommonModules/Other/Ext/Module.bsl",
        )
    finally:
        workspace.cleanup()
