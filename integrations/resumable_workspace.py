from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence
from pathlib import Path

from tools.workspace import (
    SnapshotFile,
    SnapshotId,
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from . import _workspace_impl as _impl
from ._workspace_atomic import AnchoredPathError, capture_root_identity
from ._workspace_bounded_diff import bounded_snapshot_diff
from ._workspace_change_token import file_change_token
from ._workspace_safe_io import read_source_anchored
from ._workspace_state_init import StateInitializationIdentity
from .workspace import FilesystemWorkspace

_MetadataIdentity = tuple[int, int, int, int, int]
_MetadataShape = dict[WorkspacePath, _MetadataIdentity]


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
        self._snapshot_metadata_shapes = {}
        self._validate_reopened_snapshots(snapshots, task_baseline)
        return self

    def _create_snapshot(self) -> WorkspaceSnapshot:
        """Create exact content state while rereading only files whose generation changed."""

        base = self._latest_stable_snapshot()
        if base is None:
            return self._create_full_snapshot()
        expected_shape = self._metadata_cache().get(base.snapshot_id)
        if expected_shape is None:
            return self._create_full_snapshot()

        before = self._scan_metadata_shape()
        previous = base.by_path()
        files: list[SnapshotFile] = []
        for path in sorted(before, key=lambda item: item.value):
            identity = before[path]
            prior = previous.get(path)
            if prior is not None and expected_shape.get(path) == identity:
                files.append(prior)
                continue
            content = self.read_bytes(path)
            if len(content) != identity[0]:
                return self._create_full_snapshot()
            digest = hashlib.sha256(content).hexdigest()
            self._store_blob(digest, content)
            files.append(SnapshotFile(path=path, sha256=digest, size=len(content)))

        after = self._scan_metadata_shape()
        if before != after:
            return self._create_full_snapshot()

        file_tuple = tuple(files)
        snapshot_id = SnapshotId(self._manifest_digest(file_tuple))
        snapshot = WorkspaceSnapshot(snapshot_id, self._workspace_id, file_tuple)
        self._known_snapshots[snapshot_id] = snapshot
        self._metadata_cache()[snapshot_id] = after
        return snapshot

    def _create_full_snapshot(self) -> WorkspaceSnapshot:
        before = self._scan_metadata_shape()
        snapshot = super()._create_snapshot()
        after = self._scan_metadata_shape()
        cache = self._metadata_cache()
        if before == after:
            cache[snapshot.snapshot_id] = after
        else:
            cache.pop(snapshot.snapshot_id, None)
        return snapshot

    def _latest_stable_snapshot(self) -> WorkspaceSnapshot | None:
        cache = self._metadata_cache()
        for snapshot_id in reversed(tuple(self._known_snapshots)):
            if snapshot_id in cache:
                return self._known_snapshots[snapshot_id]
        return None

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        current = self.create_attempt_snapshot()
        return bounded_snapshot_diff(
            self,
            snapshot,
            current,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )

    def diff_with_current_snapshot(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> tuple[WorkspaceDiff, WorkspaceSnapshot]:
        """Capture current exact state once, then diff immutable owned snapshots."""

        current = self.create_attempt_snapshot()
        return (
            bounded_snapshot_diff(
                self,
                snapshot,
                current,
                context_lines=context_lines,
                max_patch_chars=max_patch_chars,
            ),
            current,
        )

    def quick_snapshot_matches(self, snapshot: WorkspaceSnapshot) -> bool | None:
        """Cheap filesystem-generation guard for known exact snapshots.

        The cached shape is published only around a stable exact SHA capture. POSIX
        inode change time and Windows native ChangeTime then detect ordinary external
        content/metadata mutation without rereading every file byte. Reopen/restore,
        mutation boundaries and final evidence remain exact SHA-backed operations.
        """

        expected = self._metadata_cache().get(snapshot.snapshot_id)
        if expected is None:
            return None
        self._require_snapshot(snapshot)
        return self._scan_metadata_shape() == expected

    def _metadata_cache(self) -> dict[SnapshotId, _MetadataShape]:
        cache = getattr(self, "_snapshot_metadata_shapes", None)
        if cache is None:
            cache = {}
            self._snapshot_metadata_shapes = cache
        return cache

    def _validated_blob_cache(self) -> set[str]:
        """Digests already exact-validated against this owned blob store in-process."""

        cache = getattr(self, "_validated_snapshot_blobs", None)
        if cache is None:
            cache = set()
            self._validated_snapshot_blobs = cache
        return cache

    def _store_blob(self, digest: str, content: bytes) -> None:
        cache = self._validated_blob_cache()
        if digest in cache:
            return
        super()._store_blob(digest, content)
        cache.add(digest)

    def _read_blob(self, digest: str, path: WorkspacePath) -> bytes:
        # Reopen/restore remain exact trust boundaries. A successful exact read also
        # establishes that later snapshots in this process need not reread the same
        # immutable content-addressed blob merely to discover that it still exists.
        content = super()._read_blob(digest, path)
        self._validated_blob_cache().add(digest)
        return content

    def _scan_metadata_shape(self) -> _MetadataShape:
        self._ensure_active()
        found: _MetadataShape = {}
        for base in self._scan_bases():
            if not base.exists():
                continue
            if self._is_link_like(base):
                relative = self._relative_path(base)
                raise WorkspaceError(
                    WorkspaceErrorKind.LINK_ESCAPE,
                    f"link/reparse point is not allowed in workspace observation: {relative}",
                    path=relative,
                )
            if base.is_file():
                self._add_metadata_file(base, found)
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
                    self._add_metadata_file(child, found)
        return found

    def _add_metadata_file(self, candidate: Path, found: _MetadataShape) -> None:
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
        if self._stat_is_link_like(info) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace observation entry is non-regular: {path}",
                path=path,
            )
        try:
            change_token = file_change_token(candidate, info)
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"failed to inspect change generation for {path}: {exc}",
                path=path,
            ) from exc
        found[path] = (
            int(info.st_size),
            int(info.st_mtime_ns),
            change_token,
            int(info.st_dev),
            int(info.st_ino),
        )

    def _finish_cleanup_state(self) -> None:
        super()._finish_cleanup_state()
        self._metadata_cache().clear()
        self._validated_blob_cache().clear()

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
