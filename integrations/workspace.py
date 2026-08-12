from __future__ import annotations

import ntpath
import os
from collections.abc import Sequence
from pathlib import Path

from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath

from . import _workspace_impl as _impl
from ._workspace_atomic import AnchoredPathError, RootIdentity, capture_root_identity, write_anchored

# Preserve existing module-level monkeypatch seams used by deterministic tests.
stat = _impl.stat
tempfile = _impl.tempfile
shutil = _impl.shutil
hashlib = _impl.hashlib

_CASE_INSENSITIVE_PATHS = os.name == "nt"


class FilesystemWorkspace(_impl.FilesystemWorkspace):
    """Filesystem workspace with handle-anchored writes and host-aware exclusions."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        state_root: Path | None = None,
        allowed_roots: Sequence[WorkspacePath] | None = None,
        excluded_roots: Sequence[WorkspacePath] = (),
    ) -> None:
        super().__init__(
            workspace_root,
            state_root=state_root,
            allowed_roots=allowed_roots,
            excluded_roots=excluded_roots,
        )
        try:
            self._anchored_root_identity: RootIdentity | None = capture_root_identity(self._root)
        except OSError as exc:
            try:
                self.cleanup()
            except WorkspaceError:
                pass
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"failed to anchor workspace root {self._root}: {exc}",
            ) from exc

    @staticmethod
    def _comparison_parts(path: WorkspacePath) -> tuple[str, ...]:
        if _CASE_INSENSITIVE_PATHS:
            return tuple(ntpath.normcase(part) for part in path.parts)
        return path.parts

    def _is_excluded(self, path: WorkspacePath) -> bool:
        candidate = self._comparison_parts(path)
        for root in self._excluded_roots:
            root_parts = self._comparison_parts(root)
            if candidate[: len(root_parts)] == root_parts:
                return True
        return False

    def _write_atomic(self, candidate: Path, content: bytes, logical_path: WorkspacePath) -> None:
        del candidate  # writes are resolved from the stable workspace root, never this pathname
        try:
            write_anchored(
                self._root,
                self._anchored_root_identity,
                logical_path.parts,
                content,
            )
        except AnchoredPathError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"unsafe workspace path during anchored write: {logical_path}: {exc}",
                path=logical_path,
            ) from exc
