from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from agent.runtime import (
    DiscoveryPort,
    InitialAuthoringPort,
    OrchestrationPort,
    PlannerPort,
    RuntimeIdentity,
    TaskRunner,
)
from agent.runtime_store import TaskRunStore
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tools.workspace import WorkspacePath


class _CountingWorkspace(ResumableFilesystemWorkspace):
    def __init__(self, workspace_root: Path, *, state_root: Path) -> None:
        self.exact_scans = 0
        self.metadata_scans = 0
        super().__init__(workspace_root, state_root=state_root)

    def _scan_current(
        self,
        *,
        include_bytes: bool,
    ) -> dict[WorkspacePath, tuple[str, int, bytes]]:
        self.exact_scans += 1
        return super()._scan_current(include_bytes=include_bytes)

    def _scan_metadata_shape(
        self,
    ) -> dict[WorkspacePath, tuple[int, int, int, int, int]]:
        self.metadata_scans += 1
        return super()._scan_metadata_shape()


@pytest.mark.asyncio
async def test_read_only_runtime_transitions_reuse_exact_checkpoint_observation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    module = source / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    module.parent.mkdir(parents=True)
    module.write_text("Procedure Shared()\nEndProcedure\n", encoding="utf-8")

    workspace = _CountingWorkspace(source, state_root=tmp_path / "workspace-state")
    store = TaskRunStore(tmp_path / "task")
    runner = TaskRunner(
        cast(DiscoveryPort, object()),
        cast(PlannerPort, object()),
        cast(InitialAuthoringPort, object()),
        cast(OrchestrationPort, object()),
        workspace,
        RuntimeIdentity("config", "local", "revision"),
    )
    try:
        runner.initialize_task(
            store,
            task_id="task-runtime-scale",
            goal="Inspect the configuration",
            now="2026-08-30T00:00:00+00:00",
        )
        assert workspace.exact_scans == 1

        assert await runner.preflight_resume(store) is None
        assert await runner.preflight_resume(store) is None
        cancelled = await runner.cancel_before_mutation(
            store,
            now="2026-08-30T00:00:01+00:00",
        )
        assert cancelled.state.is_terminal

        # Baseline is the only content-hash scan across these read-only transitions.
        assert workspace.exact_scans == 1
        assert workspace.metadata_scans >= 4

        # The actual mutation boundary remains exact, not metadata-only.
        assert await runner._checkpoint_mismatch(store) is None
        assert workspace.exact_scans == 2
    finally:
        workspace.cleanup()
