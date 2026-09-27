from __future__ import annotations

from pathlib import Path

from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionRequest,
    MetadataOwnership,
)
from tools.workspace import (
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from .metadata_inspection import inspect_metadata_source
from .scoped_workspace import ScopedRuntimeWorkspace, _split_snapshot


class ExtensionMutationWorkspace:
    """Extension-only executor view with immutable-base attestation and owned rollback."""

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
        extension = self._owner._extension.create_attempt_snapshot()
        if self._rollback_anchor is None:
            baseline = self._owner.create_task_baseline()
            base, _, _ = _split_snapshot(
                baseline,
                self._owner._base.workspace_id,
                self._owner._extension.workspace_id,
            )
            if self._owner._base.quick_snapshot_matches(base) is not True:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                    "immutable base changed before extension mutation attempt",
                )
            self._owner._extension.prepare_full_rollback(extension)
            self._rollback_anchor = self._owner._combine(base, extension)
        return extension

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
                "extension mutation rollback snapshot belongs to another workspace",
            )
        anchor = self._rollback_anchor
        if anchor is None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "extension mutation rollback anchor is unavailable",
            )
        base, extension, _ = _split_snapshot(
            anchor,
            self._owner._base.workspace_id,
            self._owner._extension.workspace_id,
        )
        base_before = self._owner._base.quick_snapshot_matches(base)
        try:
            self._owner._extension.rollback_attempt(extension)
        finally:
            self._rollback_anchor = None
        base_after = self._owner._base.quick_snapshot_matches(base)
        if base_before is not True or base_after is not True:
            raise WorkspaceError(
                WorkspaceErrorKind.RESTORE_FAILED,
                "immutable base changed during extension mutation; refusing to rewrite trusted base",
            )

    def rollback_task(self) -> None:
        self._owner.rollback_task()
        self._rollback_anchor = None

    def cleanup(self) -> None:
        self._owner.cleanup()
        self._rollback_anchor = None

    def read_logical_bytes(self, path: WorkspacePath) -> bytes | None:
        return self._owner.read_logical_bytes(path)

    def inspect_metadata(self, request: MetadataInspectionRequest) -> MetadataInspection:
        """Inspect base/extension source independently of the pinned metadata editor."""

        ownership = request.ownership
        if ownership is MetadataOwnership.BASE:
            root = self._owner._base.root
            workspace_id = self._owner._base.workspace_id
        elif ownership is MetadataOwnership.EXTENSION:
            root = self._owner._extension.root
            workspace_id = self._owner._extension.workspace_id
        else:
            raise ValueError("extension metadata workspace inspection requires explicit ownership")
        return inspect_metadata_source(
            root,
            request,
            source_revision=f"workspace:{workspace_id}:{ownership.value}",
            ownership=ownership,
        )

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

    def metadata_mutation_workspace(self) -> ExtensionMutationWorkspace:
        current = getattr(self, "_metadata_mutation_workspace", None)
        if current is None:
            current = ExtensionMutationWorkspace(self)
            self._metadata_mutation_workspace = current
        return current

    def form_mutation_workspace(self) -> ExtensionMutationWorkspace:
        """Expose the same logical extension paths to the managed-form executor."""

        return self.metadata_mutation_workspace()


ExtensionMetadataMutationWorkspace = ExtensionMutationWorkspace


__all__ = [
    "ExtensionMetadataMutationWorkspace",
    "ExtensionMutationWorkspace",
    "ExtensionScopedRuntimeWorkspace",
]
