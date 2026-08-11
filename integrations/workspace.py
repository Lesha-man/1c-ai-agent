from __future__ import annotations

import difflib
import hashlib
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Iterable, Sequence
from pathlib import Path

from tools.workspace import (
    ChangeKind,
    DiffStat,
    SnapshotFile,
    SnapshotId,
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_PATCH_TRUNCATION_MARKER = "\n... [patch truncated]\n"
_OWNERSHIP_MARKER = ".onec-agent-workspace-owned"


class FilesystemWorkspace:
    """Git-independent, content-addressed recoverable source workspace."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        state_root: Path | None = None,
        allowed_roots: Sequence[WorkspacePath] | None = None,
        excluded_roots: Sequence[WorkspacePath] = (),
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
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace root is unavailable: {workspace_root}: {exc}",
            ) from exc
        if not stat.S_ISDIR(root_info.st_mode) or root == Path(root.anchor):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace root must be a dedicated real directory: {root}",
            )

        self._root = root
        self._root_identity = (root_info.st_dev, root_info.st_ino)
        self._allowed_roots = tuple(allowed_roots) if allowed_roots is not None else None
        self._excluded_roots = tuple(excluded_roots)
        self._workspace_id = uuid.uuid4().hex
        self._cleaned = False
        self._validate_scope_configuration()

        self._state_root = self._create_state_root(state_root)
        try:
            state_info = self._state_root.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"failed to inspect owned workspace state {self._state_root}: {exc}",
            ) from exc
        if self._stat_is_link_like(state_info) or not stat.S_ISDIR(state_info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"owned workspace state must be a real directory: {self._state_root}",
            )
        self._state_root_identity = (state_info.st_dev, state_info.st_ino)
        self._ownership_marker = self._state_root / _OWNERSHIP_MARKER
        try:
            self._ownership_marker.write_text(self._workspace_id + "\n", encoding="ascii")
            self._blob_root = self._state_root / "blobs"
            self._blob_root.mkdir()
            blob_info = self._blob_root.lstat()
        except OSError as exc:
            self._remove_new_state_best_effort()
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"failed to initialize owned workspace state {self._state_root}: {exc}",
            ) from exc
        if self._stat_is_link_like(blob_info) or not stat.S_ISDIR(blob_info.st_mode):
            self._remove_new_state_best_effort()
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"snapshot blob store must be a real directory: {self._blob_root}",
            )
        self._blob_root_identity = (blob_info.st_dev, blob_info.st_ino)

        self._known_snapshots: dict[SnapshotId, WorkspaceSnapshot] = {}
        self._task_baseline: WorkspaceSnapshot | None = None

    @property
    def workspace_root(self) -> Path:
        return self._root

    @property
    def state_root(self) -> Path:
        return self._state_root

    def create_task_baseline(self) -> WorkspaceSnapshot:
        self._ensure_active()
        if self._task_baseline is not None:
            return self._task_baseline
        baseline = self._create_snapshot()
        self._task_baseline = baseline
        return baseline

    def create_attempt_snapshot(self) -> WorkspaceSnapshot:
        self._ensure_active()
        return self._create_snapshot()

    def read_bytes(self, path: WorkspacePath) -> bytes:
        self._ensure_active()
        candidate = self._resolve_workspace_path(path)
        try:
            if not candidate.is_file():
                raise FileNotFoundError(candidate)
            return candidate.read_bytes()
        except WorkspaceError:
            raise
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"failed to read {path}: {exc}",
                path=path,
            ) from exc

    def write_bytes(self, path: WorkspacePath, content: bytes) -> None:
        self._ensure_active()
        candidate = self._resolve_workspace_path(path, allow_missing=True)
        try:
            self._write_atomic(candidate, content, path)
        except WorkspaceError:
            raise
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.WRITE_FAILED,
                f"failed to write {path}: {exc}",
                path=path,
            ) from exc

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
            candidate.unlink()
        except WorkspaceError:
            raise
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.DELETE_FAILED,
                f"failed to delete {path}: {exc}",
                path=path,
            ) from exc

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        self._ensure_active()
        if context_lines < 0:
            raise ValueError("context_lines must not be negative")
        if max_patch_chars < 1:
            raise ValueError("max_patch_chars must be positive")
        base = self._require_snapshot(snapshot)
        current = self._scan_current(include_bytes=True)
        before = base.by_path()
        paths = sorted(set(before) | set(current), key=lambda item: item.value)

        stats: list[DiffStat] = []
        patch_parts: list[str] = []
        for path in paths:
            before_file = before.get(path)
            current_file = current.get(path)
            if before_file is not None and current_file is not None:
                current_digest, current_size, current_bytes = current_file
                if before_file.sha256 == current_digest:
                    continue
                kind = ChangeKind.MODIFIED
                before_bytes = self._read_blob(before_file.sha256, path)
                after_bytes = current_bytes
                before_size = before_file.size
                after_size = current_size
            elif before_file is not None:
                kind = ChangeKind.DELETED
                before_bytes = self._read_blob(before_file.sha256, path)
                after_bytes = b""
                before_size = before_file.size
                after_size = 0
            else:
                assert current_file is not None
                kind = ChangeKind.ADDED
                _, current_size, current_bytes = current_file
                before_bytes = b""
                after_bytes = current_bytes
                before_size = 0
                after_size = current_size

            patch, added, removed = self._file_patch(
                path,
                kind,
                before_bytes,
                after_bytes,
                context_lines,
            )
            patch_parts.append(patch)
            stats.append(
                DiffStat(
                    path=path,
                    kind=kind,
                    added_lines=added,
                    removed_lines=removed,
                    before_size=before_size,
                    after_size=after_size,
                )
            )

        full_patch = "".join(patch_parts)
        truncated = len(full_patch) > max_patch_chars
        if truncated:
            marker = _PATCH_TRUNCATION_MARKER[:max_patch_chars]
            keep = max_patch_chars - len(marker)
            full_patch = full_patch[:keep] + marker

        return WorkspaceDiff(
            base_snapshot=base.snapshot_id,
            stats=tuple(stats),
            patch=full_patch,
            truncated=truncated,
        )

    def rollback_attempt(self, snapshot: WorkspaceSnapshot) -> None:
        self._restore_snapshot(self._require_snapshot(snapshot))

    def rollback_task(self) -> None:
        self._ensure_active()
        if self._task_baseline is None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "task baseline has not been created",
            )
        self._restore_snapshot(self._task_baseline)

    def cleanup(self) -> None:
        if self._cleaned:
            return
        try:
            state_info = self._state_root.lstat()
        except FileNotFoundError:
            self._finish_cleanup_state()
            return
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                f"cannot inspect owned workspace state before cleanup: {exc}",
            ) from exc
        if (
            self._stat_is_link_like(state_info)
            or not stat.S_ISDIR(state_info.st_mode)
            or (state_info.st_dev, state_info.st_ino) != self._state_root_identity
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                "workspace-state directory identity changed; refusing recursive delete",
            )
        try:
            self._validate_state_root_identity()
        except WorkspaceError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                f"workspace snapshot state is unsafe for cleanup: {exc}",
            ) from exc
        try:
            marker = self._ownership_marker.read_text(encoding="ascii")
        except (OSError, UnicodeError) as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                f"cannot verify workspace-state ownership marker: {exc}",
            ) from exc
        if marker != self._workspace_id + "\n":
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                "workspace-state ownership marker does not match; refusing recursive delete",
            )
        try:
            shutil.rmtree(self._state_root)
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                f"failed to remove owned workspace state {self._state_root}: {exc}",
            ) from exc
        self._finish_cleanup_state()

    def _finish_cleanup_state(self) -> None:
        self._cleaned = True
        self._known_snapshots.clear()
        self._task_baseline = None

    def _remove_new_state_best_effort(self) -> None:
        try:
            info = self._state_root.lstat()
        except OSError:
            return
        identity = getattr(self, "_state_root_identity", None)
        if (
            identity is None
            or self._stat_is_link_like(info)
            or not stat.S_ISDIR(info.st_mode)
            or (info.st_dev, info.st_ino) != identity
        ):
            return
        try:
            shutil.rmtree(self._state_root)
        except OSError:
            pass

    def _ensure_active(self) -> None:
        if self._cleaned:
            raise WorkspaceError(
                WorkspaceErrorKind.CLEANUP_FAILED,
                "workspace state has already been cleaned up",
            )
        self._validate_root_identity()

    def _validate_root_identity(self) -> None:
        try:
            info = self._root.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"workspace root is no longer available: {self._root}: {exc}",
            ) from exc
        if (
            self._stat_is_link_like(info)
            or not stat.S_ISDIR(info.st_mode)
            or (info.st_dev, info.st_ino) != self._root_identity
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"workspace root changed after initialization: {self._root}",
            )

    def _validate_state_root_identity(self) -> None:
        try:
            state_info = self._state_root.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"workspace snapshot state is unavailable: {self._state_root}: {exc}",
            ) from exc
        if (
            self._stat_is_link_like(state_info)
            or not stat.S_ISDIR(state_info.st_mode)
            or (state_info.st_dev, state_info.st_ino) != self._state_root_identity
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"workspace snapshot state changed after initialization: {self._state_root}",
            )
        try:
            blob_info = self._blob_root.lstat()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob store is unavailable: {self._blob_root}: {exc}",
            ) from exc
        if (
            self._stat_is_link_like(blob_info)
            or not stat.S_ISDIR(blob_info.st_mode)
            or (blob_info.st_dev, blob_info.st_ino) != self._blob_root_identity
        ):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob store changed after initialization: {self._blob_root}",
            )

    def _validate_scope_configuration(self) -> None:
        if self._allowed_roots is not None:
            for root in self._allowed_roots:
                self._resolve_workspace_path(root, allow_missing=True, check_scope=False)
        for root in self._excluded_roots:
            self._resolve_workspace_path(root, allow_missing=True, check_scope=False)

    def _create_state_root(self, requested: Path | None) -> Path:
        if requested is None:
            candidate = Path(tempfile.mkdtemp(prefix="onec-agent-workspace-")).resolve(strict=True)
            if self._paths_overlap(candidate, self._root):
                try:
                    candidate.rmdir()
                except OSError as exc:
                    raise WorkspaceError(
                        WorkspaceErrorKind.INVALID_PATH,
                        f"automatic state_root overlaps source workspace and cannot be removed: {exc}",
                    ) from exc
                raise WorkspaceError(
                    WorkspaceErrorKind.OUTSIDE_WORKSPACE,
                    "automatic state_root overlaps source workspace; supply an external state_root",
                )
            return candidate

        candidate = requested.absolute()
        if candidate.exists() or candidate.is_symlink():
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"state_root must not already exist: {candidate}",
            )
        parent = candidate.parent
        try:
            parent_resolved = parent.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"state_root parent is unavailable: {parent}: {exc}",
            ) from exc
        candidate = parent_resolved / candidate.name
        if candidate == Path(candidate.anchor):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                "state_root cannot be a filesystem root",
            )
        if self._paths_overlap(candidate, self._root):
            raise WorkspaceError(
                WorkspaceErrorKind.OUTSIDE_WORKSPACE,
                "state_root must be outside and must not contain the source workspace",
            )
        try:
            candidate.mkdir()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"failed to create state_root {candidate}: {exc}",
            ) from exc
        return candidate

    def _create_snapshot(self) -> WorkspaceSnapshot:
        self._ensure_active()
        current = self._scan_current(include_bytes=True)
        files: list[SnapshotFile] = []
        for path in sorted(current, key=lambda item: item.value):
            digest, size, content = current[path]
            self._store_blob(digest, content)
            files.append(SnapshotFile(path=path, sha256=digest, size=size))
        file_tuple = tuple(files)
        snapshot_id = SnapshotId(self._manifest_digest(file_tuple))
        snapshot = WorkspaceSnapshot(snapshot_id, self._workspace_id, file_tuple)
        self._known_snapshots[snapshot_id] = snapshot
        return snapshot

    def _require_snapshot(self, snapshot: WorkspaceSnapshot) -> WorkspaceSnapshot:
        self._ensure_active()
        if snapshot.workspace_id != self._workspace_id:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "snapshot belongs to a different workspace",
            )
        known = self._known_snapshots.get(snapshot.snapshot_id)
        if known is None or known != snapshot:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                f"snapshot is not known to this workspace: {snapshot.snapshot_id}",
            )
        if self._manifest_digest(snapshot.files) != snapshot.snapshot_id.value:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot manifest failed integrity validation: {snapshot.snapshot_id}",
            )
        return snapshot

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
                candidate = self._resolve_workspace_path(path)
                candidate.unlink()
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

    def _remove_empty_directory_tree(self, candidate: Path, logical_path: WorkspacePath) -> None:
        for directory, dir_names, _ in os.walk(
            candidate,
            topdown=False,
            onerror=self._raise_walk_error,
            followlinks=False,
        ):
            directory_path = Path(directory)
            if self._is_link_like(directory_path):
                raise WorkspaceError(
                    WorkspaceErrorKind.LINK_ESCAPE,
                    f"link/reparse directory blocks restore: {logical_path}",
                    path=logical_path,
                )
            for name in dir_names:
                child = directory_path / name
                if self._is_link_like(child):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"link/reparse directory blocks restore: {logical_path}",
                        path=logical_path,
                    )
            directory_path.rmdir()

    def _scan_current(self, *, include_bytes: bool) -> dict[WorkspacePath, tuple[str, int, bytes]]:
        self._ensure_active()
        found: dict[WorkspacePath, tuple[str, int, bytes]] = {}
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
                self._add_scanned_file(base, found, include_bytes)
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
                    self._add_scanned_file(child, found, include_bytes)
        return found

    @staticmethod
    def _raise_walk_error(exc: OSError) -> None:
        raise WorkspaceError(
            WorkspaceErrorKind.READ_FAILED,
            f"workspace traversal failed: {exc}",
        ) from exc

    def _scan_bases(self) -> tuple[Path, ...]:
        if self._allowed_roots is None:
            return (self._root,)
        return tuple(
            self._resolve_workspace_path(root, allow_missing=True, check_scope=False)
            for root in self._allowed_roots
            if not self._is_excluded(root)
        )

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
            content = candidate.read_bytes()
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.READ_FAILED,
                f"failed to snapshot {path}: {exc}",
                path=path,
            ) from exc
        digest = hashlib.sha256(content).hexdigest()
        found[path] = (digest, len(content), content if include_bytes else b"")

    def _resolve_workspace_path(
        self,
        path: WorkspacePath,
        *,
        allow_missing: bool = False,
        check_scope: bool = True,
    ) -> Path:
        if check_scope and (not self._is_approved(path) or self._is_excluded(path)):
            raise WorkspaceError(
                WorkspaceErrorKind.OUTSIDE_WORKSPACE,
                f"path is outside the approved workspace scope: {path}",
                path=path,
            )
        candidate = self._root.joinpath(*path.parts)
        current = self._root
        for index, part in enumerate(path.parts):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                info = None
            except OSError as exc:
                raise WorkspaceError(
                    WorkspaceErrorKind.READ_FAILED,
                    f"failed to inspect workspace path {path}: {exc}",
                    path=path,
                ) from exc
            if info is not None:
                if self._stat_is_link_like(info):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"link/reparse point is not allowed in workspace path: {path}",
                        path=path,
                    )
            elif not allow_missing and index == len(path.parts) - 1:
                raise WorkspaceError(
                    WorkspaceErrorKind.INVALID_PATH,
                    f"workspace path does not exist: {path}",
                    path=path,
                )
        return candidate

    def _relative_path(self, path: Path) -> WorkspacePath:
        try:
            relative = path.relative_to(self._root).as_posix()
        except ValueError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.OUTSIDE_WORKSPACE,
                f"path escaped workspace root: {path}",
            ) from exc
        try:
            return WorkspacePath(relative)
        except ValueError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"workspace contains a non-portable path: {relative!r}",
            ) from exc

    def _is_approved(self, path: WorkspacePath) -> bool:
        if self._allowed_roots is None:
            return True
        return any(path.is_within(root) for root in self._allowed_roots)

    def _is_traversable(self, path: WorkspacePath) -> bool:
        if self._allowed_roots is None:
            return True
        return self._is_approved(path) or any(root.is_within(path) for root in self._allowed_roots)

    def _is_excluded(self, path: WorkspacePath) -> bool:
        return any(path.is_within(root) for root in self._excluded_roots)

    def _write_atomic(self, candidate: Path, content: bytes, logical_path: WorkspacePath) -> None:
        self._ensure_parent_dirs(logical_path)
        if candidate.exists() and not candidate.is_file():
            raise WorkspaceError(
                WorkspaceErrorKind.WRITE_FAILED,
                f"workspace write target is not a file: {logical_path}",
                path=logical_path,
            )
        fd, temp_name = tempfile.mkstemp(prefix=".onec-agent-write-", dir=candidate.parent)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, candidate)
        finally:
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass

    def _ensure_parent_dirs(self, path: WorkspacePath) -> None:
        current = self._root
        for part in path.parts[:-1]:
            current = current / part
            relative = self._relative_path(current)
            if not self._is_traversable(relative) or self._is_excluded(relative):
                raise WorkspaceError(
                    WorkspaceErrorKind.OUTSIDE_WORKSPACE,
                    f"parent is outside approved workspace traversal scope: {relative}",
                    path=path,
                )
            if current.exists():
                if self._is_link_like(current) or not current.is_dir():
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"unsafe workspace parent: {relative}",
                        path=path,
                    )
            else:
                current.mkdir()

    def _snapshot_blob_info(
        self,
        blob: Path,
        digest: str,
        *,
        path: WorkspacePath | None = None,
    ) -> os.stat_result | None:
        try:
            info = blob.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob cannot be inspected: {digest}: {exc}",
                path=path,
            ) from exc
        if self._stat_is_link_like(info) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob is not a regular owned file: {digest}",
                path=path,
            )
        return info

    def _store_blob(self, digest: str, content: bytes) -> None:
        self._validate_state_root_identity()
        blob = self._blob_root / digest
        if self._snapshot_blob_info(blob, digest) is not None:
            try:
                existing_content = blob.read_bytes()
            except OSError as exc:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                    f"existing snapshot blob is unreadable: {digest}: {exc}",
                ) from exc
            if hashlib.sha256(existing_content).hexdigest() != digest:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                    f"existing snapshot blob is corrupt: {digest}",
                )
            return

        fd: int | None = None
        temp_path: Path | None = None
        try:
            fd, temp_name = tempfile.mkstemp(prefix="blob-", dir=self._blob_root)
            temp_path = Path(temp_name)
            handle = os.fdopen(fd, "wb")
            fd = None
            with handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, blob)
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"failed to persist snapshot blob {digest}: {exc}",
            ) from exc
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass

    def _read_blob(self, digest: str, path: WorkspacePath) -> bytes:
        self._validate_state_root_identity()
        blob = self._blob_root / digest
        if self._snapshot_blob_info(blob, digest, path=path) is None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"snapshot blob is missing for {path}: {digest}",
                path=path,
            )
        try:
            content = blob.read_bytes()
        except OSError as exc:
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

    @staticmethod
    def _manifest_digest(files: Iterable[SnapshotFile]) -> str:
        digest = hashlib.sha256()
        for item in files:
            digest.update(item.path.value.encode("utf-8"))
            digest.update(b"\x00")
            digest.update(item.sha256.encode("ascii"))
            digest.update(b"\x00")
            digest.update(str(item.size).encode("ascii"))
            digest.update(b"\n")
        return digest.hexdigest()

    @staticmethod
    def _decode_text(content: bytes) -> str | None:
        encodings: list[str] = []
        if content.startswith((b"\xff\xfe", b"\xfe\xff")):
            encodings.append("utf-16")
        elif content.startswith(b"\xef\xbb\xbf"):
            encodings.append("utf-8-sig")
        encodings.append("utf-8")
        for encoding in encodings:
            try:
                return content.decode(encoding)
            except UnicodeDecodeError:
                continue
        return None

    def _file_patch(
        self,
        path: WorkspacePath,
        kind: ChangeKind,
        before: bytes,
        after: bytes,
        context_lines: int,
    ) -> tuple[str, int, int]:
        if kind is ChangeKind.ADDED:
            fromfile, tofile = "/dev/null", f"b/{path.value}"
        elif kind is ChangeKind.DELETED:
            fromfile, tofile = f"a/{path.value}", "/dev/null"
        else:
            fromfile, tofile = f"a/{path.value}", f"b/{path.value}"

        before_text = self._decode_text(before)
        after_text = self._decode_text(after)
        if before_text is None or after_text is None:
            return f"Binary files {fromfile} and {tofile} differ\n", 0, 0

        diff_lines = list(
            difflib.unified_diff(
                before_text.splitlines(keepends=True),
                after_text.splitlines(keepends=True),
                fromfile=fromfile,
                tofile=tofile,
                n=context_lines,
            )
        )
        if not diff_lines:
            before_digest = hashlib.sha256(before).hexdigest()
            after_digest = hashlib.sha256(after).hexdigest()
            return (
                (
                    f"--- {fromfile}\n"
                    f"+++ {tofile}\n"
                    f"Byte/state change ({kind.value}): "
                    f"before_sha256={before_digest} after_sha256={after_digest}\n"
                ),
                0,
                0,
            )

        content_lines = diff_lines[2:] if len(diff_lines) >= 2 else diff_lines
        added = sum(1 for line in content_lines if line.startswith("+"))
        removed = sum(1 for line in content_lines if line.startswith("-"))

        patch_lines: list[str] = []
        for line in diff_lines:
            has_line_ending = line.endswith(("\n", "\r"))
            patch_lines.append(line if has_line_ending else line + "\n")
            if not has_line_ending and line.startswith(("+", "-", " ")):
                patch_lines.append("\\ No newline at end of file\n")
        return "".join(patch_lines), added, removed

    @staticmethod
    def _stat_is_link_like(info: os.stat_result) -> bool:
        attributes = getattr(info, "st_file_attributes", 0)
        return stat.S_ISLNK(info.st_mode) or bool(attributes & _REPARSE_POINT)

    @classmethod
    def _is_link_like(cls, path: Path) -> bool:
        try:
            info = path.lstat()
        except OSError:
            return False
        return cls._stat_is_link_like(info)

    @classmethod
    def _paths_overlap(cls, first: Path, second: Path) -> bool:
        return cls._is_relative_to(first, second) or cls._is_relative_to(second, first)

    @staticmethod
    def _is_relative_to(path: Path, parent: Path) -> bool:
        try:
            path.relative_to(parent)
        except ValueError:
            return False
        return True
