from __future__ import annotations

import sys

import pytest

from integrations.workspace import FilesystemWorkspace
from tools.workspace import WorkspaceError, WorkspacePath

_LINUX_NESTED_CAPABILITY_FAILURES = (
    "Landlock publication ruleset is unavailable",
    "Linux private replacement inode is unavailable",
    "Linux private replacement requires O_TMPFILE",
    "Linux openat2 is unavailable",
)


def write_nested_or_skip_if_capability_unavailable(
    workspace: FilesystemWorkspace,
    path: WorkspacePath,
    content: bytes,
) -> None:
    try:
        workspace.write_bytes(path, content)
    except WorkspaceError as exc:
        detail = str(exc)
        if sys.platform.startswith("linux") and any(
            marker in detail for marker in _LINUX_NESTED_CAPABILITY_FAILURES
        ):
            pytest.skip(f"safe nested Linux publication is unavailable: {detail}")
        raise
