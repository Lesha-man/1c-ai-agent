from __future__ import annotations

from pathlib import Path

from tools.workspace import (
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from .scoped_workspace import ScopedRuntimeWorkspace, _split_snapshot


class ExtensionMetadataMutationWorkspace:
    """Extension-only executor view with full effective-state rollback semantics."""

    def __init__(self, owner: ExtensionScopedRuntimeWorkspace) -> None:
        self._owner = owner
        self._rollback_anchor: WorkspaceSnapshot | None = None

    @property
    def workspace_id(self) -> str:
        return self._owner._extension.workspace_id

    @property
    def root(self) -> Path:
        return self._owner.extension_root

    @property
    def state_root(self) -> Path:
        return self._owner._extension.state_root

    def begin_attempt(self) -> None:
        self._rollback_anchor = None

    def create_task_baseline(self) -> WorkspaceSnapshot:
        self.begin_attempt()
        return self._project(self._owner.create_task_baseline())

    def create_attempt_snapshot(self) -> WorkspaceSnapshot:
        full = self._owner.create_attempt_snapshot()
        if self._rollback_anchor is None:
            self._rollback_anchor = full
        return self._project(full)

    def read_bytes(self, path: WorkspacePath) -> bytes:
        return self._owner._extension.read_bytes(path)

    def write_bytes(self, path: WorkspacePath, content: bytes) -> None:
        self._owner._extension.write_bytes(path, content)

    def delete(self, path: WorkspacePath) -> None:
        self._owner._extension.delete(path)

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        return self._owner._extension.diff(
            snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )

    def rollback_attempt(self, snapshot: WorkspaceSnapshot) -> None:
        if snapshot.workspace_id != self.workspace_id:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "extension metadata rollback snapshot belongs to another workspace",
            )
        anchor = self._rollback_anchor
        if anchor is None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "extension metadata rollback anchor is unavailable",
            )
        self._owner.rollback_attempt(anchor)
        self._rollback_anchor = None

    def rollback_task(self) -> None:
        self._owner.rollback_task()
        self._rollback_anchor = None

    def cleanup(self) -> None:
        self._owner.cleanup()
        self._rollback_anchor = None

    def read_logical_bytes(self, path: WorkspacePath) -> bytes | None:
        return self._owner.read_logical_bytes(path)

    def _project(self, snapshot: WorkspaceSnapshot) -> WorkspaceSnapshot:
        _, extension, _ = _split_snapshot(
            snapshot,
            self._owner._base.workspace_id,
            self._owner._extension.workspace_id,
        )
        return extension


class ExtensionScopedRuntimeWorkspace(ScopedRuntimeWorkspace):
    """Scoped workspace exposing immutable logical-base reads for extension authoring evidence."""

    def read_logical_bytes(self, path: WorkspacePath) -> bytes | None:
        """Read the base counterpart without changing the selected mutation scope."""

        try:
            return self._base.read_bytes(path)
        except WorkspaceError as exc:
            if exc.kind is WorkspaceErrorKind.INVALID_PATH and exc.path == path:
                candidate = self._base.root.joinpath(*path.parts)
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    return None
                except OSError as cause:
                    raise WorkspaceError(
                        WorkspaceErrorKind.READ_FAILED,
                        f"failed to confirm logical base source availability: {path}",
                        path=path,
                    ) from cause
            raise

    def metadata_mutation_workspace(self) -> ExtensionMetadataMutationWorkspace:
        current = getattr(self, "_metadata_mutation_workspace", None)
        if current is None:
            current = ExtensionMetadataMutationWorkspace(self)
            self._metadata_mutation_workspace = current
        return current


__all__ = ["ExtensionMetadataMutationWorkspace", "ExtensionScopedRuntimeWorkspace"]
