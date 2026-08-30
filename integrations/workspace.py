from __future__ import annotations

import hashlib
import ntpath
import os
import shutil
import stat
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path

from tools.workspace import (
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from . import _workspace_impl as _impl
from ._workspace_atomic import (
    AnchoredPathError,
    RootIdentity,
    capture_root_identity,
    cleanup_owned_state,
)
from ._workspace_bounded_diff import bounded_diff
from ._workspace_posix_cleanup import cleanup_owned_state_contents
from ._workspace_safe_io import (
    read_blob_anchored,
    read_source_anchored,
    store_blob_anchored,
    write_source_anchored,
)
from ._workspace_safe_remove import remove_empty_tree_anchored, remove_file_anchored

__all__ = ["FilesystemWorkspace", "hashlib", "os", "shutil", "stat", "tempfile"]

_CASE_INSENSITIVE_PATHS = os.name == "nt"
_EXACT_SCAN_WORKERS = 16


class FilesystemWorkspace(_impl.FilesystemWorkspace):
    """Filesystem workspace with anchored mutation/readback and host-aware exclusions."""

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
            anchored_root = capture_root_identity(self._root)
            anchored_state = capture_root_identity(self._state_root)
            anchored_blob = capture_root_identity(self._blob_root)
        except OSError as exc:
            # No stable anchored identities exist yet. Leaving the just-created state behind is
            # safer than recursively deleting a pathname that could have been replaced.
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"failed to anchor workspace directories: {exc}",
            ) from exc
        if (
            anchored_state != self._blob_root_identity.state_native_identity
            or anchored_blob != self._blob_root_identity.blob_native_identity
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                "workspace state directory identity changed during anchored initialization",
            )
        self._anchored_root_identity: RootIdentity = anchored_root
        self._anchored_state_identity: RootIdentity = anchored_state
        self._anchored_blob_identity: RootIdentity = anchored_blob
        self._allowed_file_root_parts = frozenset(
            self._comparison_parts(root)
            for root in self._allowed_roots or ()
            if self._allowed_root_is_existing_file(root)
        )

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    @property
    def root(self) -> Path:
        return self._root

    @staticmethod
    def _comparison_parts(path: WorkspacePath) -> tuple[str, ...]:
        if _CASE_INSENSITIVE_PATHS:
            return tuple(ntpath.normcase(part) for part in path.parts)
        return path.parts

    def _allowed_root_is_existing_file(self, root: WorkspacePath) -> bool:
        candidate = self._root.joinpath(*root.parts)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"failed to inspect allowed workspace root {root}: {exc}",
                path=root,
            ) from exc
        return stat.S_ISREG(info.st_mode)

    def _is_approved(self, path: WorkspacePath) -> bool:
        if self._allowed_roots is None:
            return True
        candidate = self._comparison_parts(path)
        for root in self._allowed_roots:
            root_parts = self._comparison_parts(root)
            if root_parts in self._allowed_file_root_parts:
                if candidate == root_parts:
                    return True
                continue
            if candidate[: len(root_parts)] == root_parts:
                return True
        return False

    def _is_excluded(self, path: WorkspacePath) -> bool:
        candidate = self._comparison_parts(path)
        for root in self._excluded_roots:
            root_parts = self._comparison_parts(root)
            if candidate[: len(root_parts)] == root_parts:
                return True
        return False

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        return bounded_diff(
            self,
            snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )

    def read_bytes(self, path: WorkspacePath) -> bytes:
        self._ensure_active()
        self._resolve_workspace_path(path)
        try:
            return read_source_anchored(
                self._root,
                self._anchored_root_identity,
                path.parts,
            )
        except AnchoredPathError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"unsafe workspace path during anchored read: {path}: {exc}",
                path=path,
            ) from exc
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"failed to read {path}: {exc}",
                path=path,
            ) from exc

    def _scan_current(self, *, include_bytes: bool) -> dict[WorkspacePath, tuple[str, int, bytes]]:
        """Traverse once, then hash regular files concurrently with the anchored reader."""

        self._ensure_active()
        candidates: list[Path] = []
        for base in self._scan_bases():
            if not base.exists():
                continue
            if self._is_link_like(base):
                relative = self._relative_path(base)
                raise WorkspaceError(
                    WorkspaceErrorKind.LINK_ESCAPE,
                    f"link/reparse point is not allowed in workspace scan: {relative}",
                    path=relative,
                )
            if base.is_file():
                candidates.append(base)
                continue
            for directory, dir_names, file_names in os.walk(
                base,
                topdown=True,
                onerror=self._raise_walk_error,
                followlinks=False,
            ):
                directory_path = Path(directory)
                safe_dirs: list[str] = []
                for name in sorted(dir_names):
                    child = directory_path / name
                    relative = self._relative_path(child)
                    if self._is_excluded(relative):
                        continue
                    if self._is_link_like(child):
                        raise WorkspaceError(
                            WorkspaceErrorKind.LINK_ESCAPE,
                            f"link/reparse directory is not allowed: {relative}",
                            path=relative,
                        )
                    safe_dirs.append(name)
                dir_names[:] = safe_dirs
                for name in sorted(file_names):
                    child = directory_path / name
                    relative = self._relative_path(child)
                    if self._is_excluded(relative):
                        continue
                    if self._is_link_like(child):
                        raise WorkspaceError(
                            WorkspaceErrorKind.LINK_ESCAPE,
                            f"link/reparse file is not allowed: {relative}",
                            path=relative,
                        )
                    candidates.append(child)

        found: dict[WorkspacePath, tuple[str, int, bytes]] = {}
        if not candidates:
            return found
        worker_count = min(_EXACT_SCAN_WORKERS, len(candidates))
        with ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="onec-workspace-scan",
        ) as pool:
            for item in pool.map(self._scan_candidate, candidates, repeat(include_bytes)):
                if item is not None:
                    path, value = item
                    found[path] = value
        return found

    def _scan_candidate(
        self,
        candidate: Path,
        include_bytes: bool,
    ) -> tuple[WorkspacePath, tuple[str, int, bytes]] | None:
        local: dict[WorkspacePath, tuple[str, int, bytes]] = {}
        self._add_scanned_file(candidate, local, include_bytes)
        if not local:
            return None
        if len(local) != 1:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                "workspace scan worker returned an invalid file result",
            )
        return next(iter(local.items()))

    def _add_scanned_file(
        self,
        candidate: Path,
        found: dict[WorkspacePath, tuple[str, int, bytes]],
        include_bytes: bool,
    ) -> None:
        path = self._relative_path(candidate)
        if not self._is_approved(path) or self._is_excluded(path):
            return
        try:
            info = candidate.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"failed to inspect {path}: {exc}",
                path=path,
            ) from exc
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace scan entry is non-regular: {path}",
                path=path,
            )
        try:
            content = read_source_anchored(
                self._root,
                self._anchored_root_identity,
                path.parts,
            )
        except AnchoredPathError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"unsafe workspace scan entry {path}: {exc}",
                path=path,
            ) from exc
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"failed to snapshot {path}: {exc}",
                path=path,
            ) from exc
        digest = hashlib.sha256(content).hexdigest()
        found[path] = (digest, len(content), content if include_bytes else b"")

    def _revalidate_posix_root_after_mutation(
        self,
        action: str,
        logical_path: WorkspacePath,
    ) -> None:
        if os.name == "nt":
            return
        try:
            current_root = capture_root_identity(self._root)
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"workspace root moved after anchored {action}: {logical_path}: {exc}",
                path=logical_path,
            ) from exc
        if current_root != self._anchored_root_identity:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"workspace root identity changed after anchored {action}: {logical_path}",
                path=logical_path,
            )

    def _write_atomic(self, candidate: Path, content: bytes, logical_path: WorkspacePath) -> None:
        del candidate
        try:
            write_source_anchored(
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
        self._revalidate_posix_root_after_mutation("write", logical_path)

    def delete(self, path: WorkspacePath) -> None:
        self._ensure_active()
        candidate = self._resolve_workspace_path(path, allow_missing=True)
        try:
            if not candidate.exists():
                return
            if not candidate.is_file():
                raise WorkspaceError(
                    WorkspaceErrorKind.DELETE_FAILED,
                    f"workspace delete only supports files: {path}",
                    path=path,
                )
            remove_file_anchored(self._root, self._anchored_root_identity, path.parts)
            self._revalidate_posix_root_after_mutation("delete", path)
        except WorkspaceError:
            raise
        except AnchoredPathError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"unsafe workspace path during anchored delete: {path}: {exc}",
                path=path,
            ) from exc
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.DELETE_FAILED,
                f"failed to delete {path}: {exc}",
                path=path,
            ) from exc

    def _remove_empty_directory_tree(self, candidate: Path, logical_path: WorkspacePath) -> None:
        del candidate
        try:
            remove_empty_tree_anchored(
                self._root,
                self._anchored_root_identity,
                logical_path.parts,
            )
        except AnchoredPathError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"unsafe workspace directory cleanup during restore: {logical_path}: {exc}",
                path=logical_path,
            ) from exc
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.DELETE_FAILED,
                f"failed to remove workspace directory tree {logical_path}: {exc}",
                path=logical_path,
            ) from exc

    def _store_blob(self, digest: str, content: bytes) -> None:
        try:
            self._validate_state_root_identity()
            store_blob_anchored(
                self._blob_root,
                self._anchored_blob_identity,
                digest,
                content,
            )
        except (AnchoredPathError, OSError) as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"failed to persist snapshot blob {digest}: {exc}",
            ) from exc

    def _read_blob(self, digest: str, path: WorkspacePath) -> bytes:
        try:
            self._validate_state_root_identity()
            content = read_blob_anchored(
                self._blob_root,
                self._anchored_blob_identity,
                digest,
            )
        except (AnchoredPathError, OSError) as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob is missing/unreadable for {path}: {digest}: {exc}",
                path=path,
            ) from exc
        if hashlib.sha256(content).hexdigest() != digest:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob hash mismatch for {path}: {digest}",
                path=path,
            )
        return content

    def cleanup(self) -> None:
        if self._cleaned:
            return
        try:
            if os.name == "nt":
                cleanup_owned_state(
                    self._state_root,
                    self._anchored_state_identity,
                    self._anchored_blob_identity,
                    self._ownership_marker.name,
                    self._workspace_id + "\n",
                )
            else:
                cleanup_owned_state_contents(
                    self._state_root,
                    self._anchored_state_identity,
                    self._anchored_blob_identity,
                    self._ownership_marker.name,
                    self._workspace_id + "\n",
                )
        except (AnchoredPathError, OSError, UnicodeError) as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                f"workspace snapshot state is unsafe for cleanup: {exc}",
            ) from exc
        self._finish_cleanup_state()

    def _restore_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        self._ensure_active()
        target = snapshot.by_path()
        restore_bytes = {
            path: self._read_blob(item.sha256, path)
            for path, item in sorted(target.items(), key=lambda pair: pair[0].value)
        }
        current = self._scan_current(include_bytes=False)
        try:
            for path in sorted(
                set(current) - set(target), key=lambda item: item.value, reverse=True
            ):
                self.delete(path)
            for path, item in sorted(target.items(), key=lambda pair: pair[0].value):
                candidate = self._resolve_workspace_path(path, allow_missing=True)
                if candidate.is_dir():
                    self._remove_empty_directory_tree(candidate, path)
                self._write_atomic(candidate, restore_bytes[path], path)
            restored = self._scan_current(include_bytes=False)
        except WorkspaceError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.RESTORE_FAILED,
                f"failed restoring snapshot {snapshot.snapshot_id}: {exc}",
                path=exc.path,
            ) from exc
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.RESTORE_FAILED,
                f"failed restoring snapshot {snapshot.snapshot_id}: {exc}",
            ) from exc

        expected = {path: (item.sha256, item.size) for path, item in target.items()}
        actual = {path: (digest, size) for path, (digest, size, _) in restored.items()}
        if actual != expected:
            raise WorkspaceError(
                WorkspaceErrorKind.RESTORE_FAILED,
                f"restored bytes do not match snapshot {snapshot.snapshot_id}",
            )
