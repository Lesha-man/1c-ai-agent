from __future__ import annotations

import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Sequence
from pathlib import Path

from tools.workspace import (
    SnapshotId,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from . import _workspace_impl as _impl
from ._workspace_atomic import AnchoredPathError, capture_root_identity
from ._workspace_safe_io import read_source_anchored
from ._workspace_state_init import StateInitializationIdentity
from .workspace import FilesystemWorkspace

_SNAPSHOT_READ_WORKERS = 16


class ResumableFilesystemWorkspace(FilesystemWorkspace):
    """Filesystem workspace that can safely reopen an owned snapshot store after restart."""

    @classmethod
    def reopen(
        cls,
        workspace_root: Path,
        *,
        state_root: Path,
        workspace_id: str,
        snapshots: Sequence[WorkspaceSnapshot],
        task_baseline: WorkspaceSnapshot,
        allowed_roots: Sequence[WorkspacePath] | None = None,
        excluded_roots: Sequence[WorkspacePath] = (),
    ) -> ResumableFilesystemWorkspace:
        if len(workspace_id) != 32 or any(char not in "0123456789abcdef" for char in workspace_id):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                "reopened workspace_id must be the original lowercase UUID hex identity",
            )
        self = cls.__new__(cls)
        self._reopen_source_root(
            workspace_root,
            allowed_roots=allowed_roots,
            excluded_roots=excluded_roots,
            workspace_id=workspace_id,
        )
        self._reopen_state_root(state_root)
        self._known_snapshots = {}
        self._task_baseline = None
        self._validate_reopened_snapshots(snapshots, task_baseline)
        return self

    def _scan_current(self, *, include_bytes: bool) -> dict[WorkspacePath, tuple[str, int, bytes]]:
        """Hash the complete workspace with bounded parallel anchored reads.

        Snapshot scope stays identical to the durable workspace contract. Parallelism only removes
        the serial per-file anchored-I/O cliff seen on large hierarchical 1C configurations.
        """

        self._ensure_active()
        candidates: dict[WorkspacePath, Path] = {}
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
                self._queue_scan_candidate(base, candidates)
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
                    self._queue_scan_candidate(child, candidates)

        ordered = sorted(candidates.items(), key=lambda item: item[0].value)
        if not ordered:
            self._ensure_active()
            return {}

        workers = min(_SNAPSHOT_READ_WORKERS, len(ordered))
        if workers == 1:
            snapshots = [
                self._snapshot_scan_candidate(path, candidate, include_bytes)
                for path, candidate in ordered
            ]
        else:
            with ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix="onec-workspace-snapshot",
            ) as executor:
                futures = [
                    executor.submit(
                        self._snapshot_scan_candidate,
                        path,
                        candidate,
                        include_bytes,
                    )
                    for path, candidate in ordered
                ]
                snapshots = [future.result() for future in futures]

        self._ensure_active()
        return dict(snapshots)

    def _queue_scan_candidate(
        self,
        candidate: Path,
        candidates: dict[WorkspacePath, Path],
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
        if self._stat_is_link_like(info):
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"link/reparse file is not allowed: {path}",
                path=path,
            )
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace scan entry is non-regular: {path}",
                path=path,
            )
        candidates.setdefault(path, candidate)

    def _snapshot_scan_candidate(
        self,
        path: WorkspacePath,
        candidate: Path,
        include_bytes: bool,
    ) -> tuple[WorkspacePath, tuple[str, int, bytes]]:
        try:
            before = candidate.lstat()
            if self._stat_is_link_like(before) or not stat.S_ISREG(before.st_mode):
                raise WorkspaceError(
                    WorkspaceErrorKind.LINK_ESCAPE,
                    f"workspace scan entry became unsafe: {path}",
                    path=path,
                )
            content = read_source_anchored(
                self._root,
                self._anchored_root_identity,
                path.parts,
            )
            after = candidate.lstat()
        except WorkspaceError:
            raise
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

        if self._stat_is_link_like(after) or not stat.S_ISREG(after.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"workspace scan entry became unsafe: {path}",
                path=path,
            )
        if self._scan_identity(before) != self._scan_identity(after):
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"workspace scan entry changed while reading: {path}",
                path=path,
            )
        digest = hashlib.sha256(content).hexdigest()
        return path, (digest, len(content), content if include_bytes else b"")

    @staticmethod
    def _scan_identity(info: os.stat_result) -> tuple[int, int, int, int]:
        return (
            int(info.st_dev),
            int(info.st_ino),
            int(info.st_size),
            int(info.st_mtime_ns),
        )

    def _reopen_source_root(
        self,
        workspace_root: Path,
        *,
        allowed_roots: Sequence[WorkspacePath] | None,
        excluded_roots: Sequence[WorkspacePath],
        workspace_id: str,
    ) -> None:
        input_root = workspace_root.absolute()
        if self._is_link_like(input_root):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace root must not be a link/reparse point: {input_root}",
            )
        try:
            root = input_root.resolve(strict=True)
            root_info = root.lstat()
            anchored_root = capture_root_identity(root)
            root_after = root.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace root is unavailable during resume: {workspace_root}: {exc}",
            ) from exc
        if self._stat_is_link_like(root_after) or (root_after.st_dev, root_after.st_ino) != (
            root_info.st_dev,
            root_info.st_ino,
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                "workspace root changed while reopening",
            )
        if not stat.S_ISDIR(root_info.st_mode) or root == Path(root.anchor):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace root must be a dedicated real directory: {root}",
            )
        self._root = root
        self._root_identity = (root_info.st_dev, root_info.st_ino)
        self._anchored_root_identity = anchored_root
        self._allowed_roots = tuple(allowed_roots) if allowed_roots is not None else None
        self._excluded_roots = tuple(excluded_roots)
        self._workspace_id = workspace_id
        self._cleaned = False
        self._validate_scope_configuration()
        self._allowed_file_root_parts = frozenset(
            self._comparison_parts(item)
            for item in self._allowed_roots or ()
            if self._allowed_root_is_existing_file(item)
        )

    def _reopen_state_root(self, state_root: Path) -> None:
        requested = state_root.absolute()
        if self._is_link_like(requested):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"workspace state root is a link/reparse point: {requested}",
            )
        try:
            state = requested.resolve(strict=True)
            state_info = state.lstat()
            anchored_state = capture_root_identity(state)
            state_after = state.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"workspace state root is unavailable during resume: {requested}: {exc}",
            ) from exc
        if self._stat_is_link_like(state_after) or (state_after.st_dev, state_after.st_ino) != (
            state_info.st_dev,
            state_info.st_ino,
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "workspace state root changed while reopening",
            )
        if not stat.S_ISDIR(state_info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "workspace state root must be a real directory",
            )
        if self._paths_overlap(state, self._root):
            raise WorkspaceError(
                WorkspaceErrorKind.OUTSIDE_WORKSPACE,
                "workspace state root overlaps the mutable source workspace",
            )
        blob = state / "blobs"
        try:
            blob_info = blob.lstat()
            anchored_blob = capture_root_identity(blob)
            blob_after = blob.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"workspace blob root is unavailable during resume: {exc}",
            ) from exc
        if self._stat_is_link_like(blob_after) or (blob_after.st_dev, blob_after.st_ino) != (
            blob_info.st_dev,
            blob_info.st_ino,
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "workspace blob root changed while reopening",
            )
        if self._stat_is_link_like(blob_info) or not stat.S_ISDIR(blob_info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "workspace blob root must be a real directory",
            )
        marker_name = _impl._OWNERSHIP_MARKER
        try:
            marker = read_source_anchored(state, anchored_state, (marker_name,)).decode("ascii")
        except (AnchoredPathError, OSError, UnicodeError) as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"workspace ownership marker is unreadable during resume: {exc}",
            ) from exc
        if marker != self._workspace_id + "\n":
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "workspace ownership marker does not match persisted workspace_id",
            )
        self._state_root = state
        self._state_root_identity = (state_info.st_dev, state_info.st_ino)
        self._ownership_marker = state / marker_name
        self._blob_root = blob
        self._blob_root_identity = StateInitializationIdentity(
            (blob_info.st_dev, blob_info.st_ino),
            anchored_state,
            anchored_blob,
        )
        self._anchored_state_identity = anchored_state
        self._anchored_blob_identity = anchored_blob
        self._validate_state_root_identity()

    def _validate_reopened_snapshots(
        self,
        snapshots: Sequence[WorkspaceSnapshot],
        task_baseline: WorkspaceSnapshot,
    ) -> None:
        unique: dict[SnapshotId, WorkspaceSnapshot] = {}
        for snapshot in snapshots:
            if snapshot.workspace_id != self._workspace_id:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                    "persisted snapshot belongs to a different workspace",
                )
            if self._manifest_digest(snapshot.files) != snapshot.snapshot_id.value:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                    f"persisted snapshot manifest hash mismatch: {snapshot.snapshot_id}",
                )
            if snapshot.snapshot_id in unique and unique[snapshot.snapshot_id] != snapshot:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                    "conflicting persisted snapshots share one snapshot ID",
                )
            for item in snapshot.files:
                content = self._read_blob(item.sha256, item.path)
                if len(content) != item.size:
                    raise WorkspaceError(
                        WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                        f"snapshot blob size mismatch for {item.path}",
                        path=item.path,
                    )
            unique[snapshot.snapshot_id] = snapshot
        baseline = unique.get(task_baseline.snapshot_id)
        if baseline is None or baseline != task_baseline:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "task baseline is not present in the persisted snapshot set",
            )
        self._known_snapshots = dict(unique)
        self._task_baseline = task_baseline


__all__ = ["ResumableFilesystemWorkspace"]