from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from tools.onec import Retryability, SourcePath
from tools.workspace import WorkspaceDiff, WorkspaceSnapshot

from .state import TaskState

_MAX_EDIT_CHARS = 500_000


class ExecutionDecision(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ExecutorValidationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SourceEdit:
    path: SourcePath
    expected_sha256: str
    content: str

    def __post_init__(self) -> None:
        digest = self.expected_sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("source edit expected_sha256 must be a SHA-256 hex digest")
        if not self.path.value.casefold().endswith(".bsl"):
            raise ValueError("code-only executor accepts only existing BSL source paths")
        if len(self.content) > _MAX_EDIT_CHARS:
            raise ValueError("source edit content exceeds the bounded edit limit")
        try:
            self.content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("source edit content must be UTF-8 encodable") from exc
        object.__setattr__(self, "expected_sha256", digest)


@dataclass(frozen=True, slots=True)
class SourceMutation:
    path: SourcePath
    before_sha256: str
    after_sha256: str


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    decision: ExecutionDecision
    state: TaskState
    attempt_id: str | None
    reason: str
    task_baseline: WorkspaceSnapshot | None = None
    attempt_snapshot: WorkspaceSnapshot | None = None
    diff: WorkspaceDiff | None = None
    source_mutations: tuple[SourceMutation, ...] = ()
    rolled_back: bool = False
    retryability: Retryability | None = None
