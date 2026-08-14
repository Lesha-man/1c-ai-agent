from __future__ import annotations

import asyncio

from tools.workspace import (
    Workspace,
    WorkspaceDiff,
    WorkspacePath,
    WorkspaceSnapshot,
)


async def create_task_baseline(workspace: Workspace) -> WorkspaceSnapshot:
    return await asyncio.to_thread(workspace.create_task_baseline)


async def create_attempt_snapshot(workspace: Workspace) -> WorkspaceSnapshot:
    return await asyncio.to_thread(workspace.create_attempt_snapshot)


async def read_bytes(workspace: Workspace, path: WorkspacePath) -> bytes:
    return await asyncio.to_thread(workspace.read_bytes, path)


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
