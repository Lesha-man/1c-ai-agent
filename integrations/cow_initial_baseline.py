from __future__ import annotations

from datetime import datetime
from time import monotonic

from tools.onec import OperationControls
from tools.workspace import WorkspaceSnapshot

from ._initial_baseline import InitialBaselineCancelled
from .cow_workspace import CopyOnWriteFilesystemWorkspace


def capture_cow_initial_baseline(
    workspace: CopyOnWriteFilesystemWorkspace,
    controls: OperationControls,
) -> WorkspaceSnapshot:
    """Capture a lazy COW baseline under the same bounded initialization controls."""

    started = monotonic()

    def check() -> None:
        cancellation = controls.cancellation
        if cancellation is not None and cancellation.is_cancelled:
            raise InitialBaselineCancelled("was cancelled")
        deadline = controls.deadline
        if deadline is not None and datetime.now(deadline.tzinfo) >= deadline:
            raise InitialBaselineCancelled("exceeded its deadline")
        timeout = controls.timeout_seconds
        if timeout is not None and monotonic() - started >= timeout:
            raise InitialBaselineCancelled("exceeded its timeout")

    check()
    return workspace.create_lazy_task_baseline(check)


__all__ = ["capture_cow_initial_baseline"]
