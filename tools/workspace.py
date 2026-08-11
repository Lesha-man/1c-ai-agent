from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
from typing import Protocol

_WINDOWS_RESERVED_BASENAMES = frozenset(
    {
        "AUX",
        "CLOCK$",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "COM¹",
        "COM²",
        "COM³",
        "CON",
        "CONIN$",
        "CONOUT$",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
        "LPT¹",
        "LPT²",
        "LPT³",
        "NUL",
        "PRN",
    }
)
_WINDOWS_FORBIDDEN_PATH_CHARS = frozenset('<>:"|?*')


def _is_surrogate(char: str) -> bool:
    return 0xD800 <= ord(char) <= 0xDFFF


def _is_invalid_windows_component(component: str) -> bool:
    if component.endswith((" ", ".")):
        return True
    if any(
        ord(char) < 32
        or _is_surrogate(char)
        or char in _WINDOWS_FORBIDDEN_PATH_CHARS
        for char in component
    ):
        return True
    return component.split(".", 1)[0].upper() in _WINDOWS_RESERVED_BASENAMES


class WorkspaceErrorKind(str, Enum):
    INVALID_PATH = "invalid_path"
    OUTSIDE_WORKSPACE = "outside_workspace"
    LINK_ESCAPE = "link_escape"
    SNAPSHOT_UNKNOWN = "snapshot_unknown"
    SNAPSHOT_CORRUPT = "snapshot_corrupt"
    READ_FAILED = "read_failed"
    WRITE_FAILED = "write_failed"
    DELETE_FAILED = "delete_failed"
    RESTORE_FAILED = "restore_failed"
    CLEANUP_FAILED = "cleanup_failed"


class ChangeKind(str, Enum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class WorkspacePath:
    """Canonical portable workspace-relative file or directory identity."""

    value: str

    def __post_init__(self) -> None:
        normalized = self.value.replace("\\", "/")
        path = PurePosixPath(normalized)
        if (
            not normalized
            or "\x00" in normalized
            or path.is_absolute()
            or str(path) == "."
            or ".." in path.parts
            or any(_is_invalid_windows_component(part) for part in path.parts)
        ):
            raise ValueError(
                f"workspace path must be a safe portable relative path: {self.value!r}"
            )
        object.__setattr__(self, "value", path.as_posix())

    @property
    def parts(self) -> tuple[str, ...]:
        return PurePosixPath(self.value).parts

    def is_within(self, root: WorkspacePath) -> bool:
        root_parts = root.parts
        return self.parts[: len(root_parts)] == root_parts

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class SnapshotId:
    value: str

    def __post_init__(self) -> None:
        value = self.value.lower()
        if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise ValueError("snapshot id must be a SHA-256 hex digest")
        object.__setattr__(self, "value", value)

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class SnapshotFile:
    path: WorkspacePath
    sha256: str
    size: int

    def __post_init__(self) -> None:
        digest = self.sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("snapshot file sha256 must be a SHA-256 hex digest")
        if self.size < 0:
            raise ValueError("snapshot file size must not be negative")
        object.__setattr__(self, "sha256", digest)


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    snapshot_id: SnapshotId
    workspace_id: str
    files: tuple[SnapshotFile, ...]

    def __post_init__(self) -> None:
        if not self.workspace_id.strip():
            raise ValueError("workspace_id must not be empty")
        paths = [item.path.value for item in self.files]
        if paths != sorted(paths):
            raise ValueError("snapshot files must be sorted by path")
        if len(paths) != len(set(paths)):
            raise ValueError("snapshot contains duplicate paths")

    def by_path(self) -> dict[WorkspacePath, SnapshotFile]:
        return {item.path: item for item in self.files}


@dataclass(frozen=True, slots=True)
class DiffStat:
    path: WorkspacePath
    kind: ChangeKind
    added_lines: int
    removed_lines: int
    before_size: int
    after_size: int

    def __post_init__(self) -> None:
        if min(self.added_lines, self.removed_lines, self.before_size, self.after_size) < 0:
            raise ValueError("diff stat values must not be negative")


@dataclass(frozen=True, slots=True)
class WorkspaceDiff:
    base_snapshot: SnapshotId
    stats: tuple[DiffStat, ...]
    patch: str
    truncated: bool = False

    @property
    def changed_paths(self) -> tuple[WorkspacePath, ...]:
        return tuple(item.path for item in self.stats)

    @property
    def is_empty(self) -> bool:
        return not self.stats


class WorkspaceError(RuntimeError):
    def __init__(
        self,
        kind: WorkspaceErrorKind,
        message: str,
        *,
        path: WorkspacePath | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.path = path


class Workspace(Protocol):
    """Recoverable source workspace used below the autonomous agent layer."""

    def create_task_baseline(self) -> WorkspaceSnapshot: ...

    def create_attempt_snapshot(self) -> WorkspaceSnapshot: ...

    def read_bytes(self, path: WorkspacePath) -> bytes: ...

    def write_bytes(self, path: WorkspacePath, content: bytes) -> None: ...

    def delete(self, path: WorkspacePath) -> None: ...

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff: ...

    def rollback_attempt(self, snapshot: WorkspaceSnapshot) -> None: ...

    def rollback_task(self) -> None: ...

    def cleanup(self) -> None: ...
