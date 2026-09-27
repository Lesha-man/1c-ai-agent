from __future__ import annotations

import asyncio

from tools.workspace import (
    Workspace,
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)


async def create_task_baseline(workspace: Workspace) -> WorkspaceSnapshot:
    return await asyncio.to_thread(workspace.create_task_baseline)


async def create_attempt_snapshot(workspace: Workspace) -> WorkspaceSnapshot:
    return await asyncio.to_thread(workspace.create_attempt_snapshot)


async def read_bytes(workspace: Workspace, path: WorkspacePath) -> bytes:
    return await asyncio.to_thread(workspace.read_bytes, path)


def public_diff_path(workspace: Workspace, path: WorkspacePath) -> WorkspacePath:
    resolver = getattr(workspace, "public_diff_path", None)
    if resolver is None:
        return path
    if not callable(resolver):
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            "workspace public diff path resolver is invalid",
            path=path,
        )
    resolved = resolver(path)
    if not isinstance(resolved, WorkspacePath):
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            "workspace returned an invalid public diff path",
            path=path,
        )
    return resolved


async def diff(
    workspace: Workspace,
    snapshot: WorkspaceSnapshot,
    *,
    max_patch_chars: int,
) -> WorkspaceDiff:
    return await asyncio.to_thread(
        workspace.diff,
        snapshot,
        max_patch_chars=max_patch_chars,
    )


async def rollback_attempt(workspace: Workspace, snapshot: WorkspaceSnapshot) -> None:
    await asyncio.to_thread(workspace.rollback_attempt, snapshot)
