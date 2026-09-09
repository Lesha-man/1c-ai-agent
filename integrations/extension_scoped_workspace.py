from __future__ import annotations

from tools.workspace import WorkspaceError, WorkspaceErrorKind, WorkspacePath

from .scoped_workspace import ScopedRuntimeWorkspace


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


__all__ = ["ExtensionScopedRuntimeWorkspace"]
