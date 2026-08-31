from __future__ import annotations

import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from itertools import repeat
from pathlib import Path
from time import monotonic

from tools.onec import OperationControls
from tools.workspace import (
    SnapshotFile,
    SnapshotId,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from ._workspace_atomic import AnchoredPathError
from ._workspace_safe_io import (
    _read_all,
    _win_open_read_handle,
    _win_open_read_parent,
    _win_validated_fd,
)
from .resumable_workspace import ResumableFilesystemWorkspace
from .workspace import FilesystemWorkspace

_EXACT_SCAN_WORKERS = 16
_EXACT_BATCH_FILES = 64
_METADATA_SCAN_WORKERS = 16


class InitialBaselineCancelled(RuntimeError):
    """Controlled initial exact snapshot stopped before becoming authoritative."""


@dataclass(slots=True)
class _StopProbe:
    controls: OperationControls
    started: float

    @classmethod
    def start(cls, controls: OperationControls) -> _StopProbe:
        return cls(controls, monotonic())

    def reason(self) -> str | None:
        cancellation = self.controls.cancellation
        if cancellation is not None and cancellation.is_cancelled:
            return "was cancelled"
        deadline = self.controls.deadline
        if deadline is not None and datetime.now(deadline.tzinfo) >= deadline:
            return "exceeded its deadline"
        timeout = self.controls.timeout_seconds
        if timeout is not None and monotonic() - self.started >= timeout:
            return "exceeded its timeout"
        return None

    def check(self) -> None:
        reason = self.reason()
        if reason is not None:
            raise InitialBaselineCancelled(reason)


_MetadataIdentity = tuple[int, int, int, int, int]
_MetadataShape = dict[WorkspacePath, _MetadataIdentity]
_ExactValue = tuple[str, int, bytes]
_ExactShape = dict[WorkspacePath, _ExactValue]
_ExactItem = tuple[WorkspacePath, _ExactValue]


def capture_initial_baseline(
    workspace: ResumableFilesystemWorkspace | object,
    controls: OperationControls,
) -> WorkspaceSnapshot:
    """Capture one exact task baseline with cooperative timeout/cancellation.

    This is intentionally an initialization-only seam. Normal snapshot, checkpoint,
    rollback, reopen, and diff contracts remain owned by the workspace classes.
    Pending parallel file-hash/metadata work is cancelled once the operation controls
    stop; already-running workers finish at most their current bounded sibling batch or
    metadata probe before observing the shared stop probe.
    """

    probe = _StopProbe.start(controls)
    probe.check()
    if isinstance(workspace, ResumableFilesystemWorkspace):
        return _capture_resumable(workspace, probe)
    return _capture_scoped(workspace, probe)


def _capture_scoped(workspace: object, probe: _StopProbe) -> WorkspaceSnapshot:
    existing = getattr(workspace, "_task_baseline", None)
    if isinstance(existing, WorkspaceSnapshot):
        return existing
    if getattr(workspace, "_policy_fingerprint", None) is not None:
        raise WorkspaceError(
            WorkspaceErrorKind.SNAPSHOT_CORRUPT,
            "task baseline must be created before mutation policy selection",
        )
    base = getattr(workspace, "_base", None)
    extension = getattr(workspace, "_extension", None)
    combine = getattr(workspace, "_combine", None)
    if (
        not isinstance(base, ResumableFilesystemWorkspace)
        or not isinstance(extension, ResumableFilesystemWorkspace)
        or not callable(combine)
    ):
        raise TypeError("controlled initial baseline requires a resumable or scoped workspace")

    probe.check()
    base_snapshot = _capture_resumable(base, probe)
    probe.check()
    extension_snapshot = _capture_resumable(extension, probe)
    probe.check()
    combined = combine(base_snapshot, extension_snapshot)
    if not isinstance(combined, WorkspaceSnapshot):
        raise WorkspaceError(
            WorkspaceErrorKind.SNAPSHOT_CORRUPT,
            "scoped workspace returned an invalid combined baseline",
        )
    vars(workspace)["_task_baseline"] = combined
    return combined


def _capture_resumable(
    workspace: ResumableFilesystemWorkspace,
    probe: _StopProbe,
) -> WorkspaceSnapshot:
    existing = workspace._task_baseline
    if existing is not None:
        return existing

    workspace._ensure_active()
    before = _metadata_shape(workspace, probe)
    current = _exact_shape(workspace, probe)
    files: list[SnapshotFile] = []
    for path in sorted(current, key=lambda item: item.value):
        probe.check()
        digest, size, content = current[path]
        workspace._store_blob(digest, content)
        files.append(SnapshotFile(path=path, sha256=digest, size=size))
    probe.check()

    file_tuple = tuple(files)
    snapshot_id = SnapshotId(workspace._manifest_digest(file_tuple))
    snapshot = WorkspaceSnapshot(snapshot_id, workspace.workspace_id, file_tuple)
    after = _metadata_shape(workspace, probe)
    probe.check()

    workspace._known_snapshots[snapshot_id] = snapshot
    cache = workspace._metadata_cache()
    if before == after:
        cache[snapshot_id] = after
    else:
        cache.pop(snapshot_id, None)
    workspace._task_baseline = snapshot
    return snapshot


def _exact_shape(
    workspace: ResumableFilesystemWorkspace,
    probe: _StopProbe,
) -> _ExactShape:
    workspace._ensure_active()
    candidates: list[Path] = []
    for base in workspace._scan_bases():
        probe.check()
        if not base.exists():
            continue
        if workspace._is_link_like(base):
            relative = workspace._relative_path(base)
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
            onerror=workspace._raise_walk_error,
            followlinks=False,
        ):
            probe.check()
            directory_path = Path(directory)
            safe_dirs: list[str] = []
            for name in sorted(dir_names):
                probe.check()
                child = directory_path / name
                relative = workspace._relative_path(child)
                if workspace._is_excluded(relative):
                    continue
                if workspace._is_link_like(child):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"link/reparse directory is not allowed: {relative}",
                        path=relative,
                    )
                safe_dirs.append(name)
            dir_names[:] = safe_dirs
            for name in sorted(file_names):
                probe.check()
                child = directory_path / name
                relative = workspace._relative_path(child)
                if workspace._is_excluded(relative):
                    continue
                if workspace._is_link_like(child):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"link/reparse file is not allowed: {relative}",
                        path=relative,
                    )
                candidates.append(child)

    found: _ExactShape = {}
    if not candidates:
        return found
    batches = _exact_candidate_batches(candidates)
    worker_count = min(_EXACT_SCAN_WORKERS, len(batches))
    pool = ThreadPoolExecutor(
        max_workers=worker_count,
        thread_name_prefix="onec-initial-baseline",
    )
    try:
        iterator = pool.map(
            _scan_candidate_batch,
            repeat(workspace),
            batches,
            repeat(probe),
        )
        for items in iterator:
            probe.check()
            for path, value in items:
                if path in found:
                    raise WorkspaceError(
                        WorkspaceErrorKind.READ_FAILED,
                        f"workspace scan produced a duplicate file: {path}",
                        path=path,
                    )
                found[path] = value
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    return found


def _exact_candidate_batches(candidates: list[Path]) -> tuple[tuple[Path, ...], ...]:
    """Create bounded same-parent batches so Windows can reuse one anchored parent handle."""

    batches: list[tuple[Path, ...]] = []
    current: list[Path] = []
    current_parent: Path | None = None
    for candidate in candidates:
        parent = candidate.parent
        if current and (parent != current_parent or len(current) >= _EXACT_BATCH_FILES):
            batches.append(tuple(current))
            current = []
        if not current:
            current_parent = parent
        current.append(candidate)
    if current:
        batches.append(tuple(current))
    return tuple(batches)


def _scan_candidate_batch(
    workspace: ResumableFilesystemWorkspace,
    candidates: tuple[Path, ...],
    probe: _StopProbe,
) -> tuple[_ExactItem, ...]:
    probe.check()
    scanner = workspace._add_scanned_file
    standard_scanner = getattr(scanner, "__func__", None) is FilesystemWorkspace._add_scanned_file
    if os.name != "nt" or not standard_scanner:
        result: list[_ExactItem] = []
        for candidate in candidates:
            item = _scan_candidate(workspace, candidate, probe)
            if item is not None:
                result.append(item)
        return tuple(result)
    return _scan_windows_sibling_batch(workspace, candidates, probe)


def _scan_windows_sibling_batch(
    workspace: ResumableFilesystemWorkspace,
    candidates: tuple[Path, ...],
    probe: _StopProbe,
) -> tuple[_ExactItem, ...]:
    if not candidates:
        return ()
    paths = tuple(workspace._relative_path(candidate) for candidate in candidates)
    parent_parts = paths[0].parts[:-1]
    if any(path.parts[:-1] != parent_parts for path in paths):
        raise WorkspaceError(
            WorkspaceErrorKind.READ_FAILED,
            "workspace exact-scan batch spans multiple parent directories",
            path=paths[0],
        )

    try:
        parent_context = _win_open_read_parent(
            workspace._root,
            workspace._anchored_root_identity,
            parent_parts,
        )
        with parent_context as (api, parent):
            result: list[_ExactItem] = []
            for candidate, path in zip(candidates, paths, strict=True):
                probe.check()
                if not workspace._is_approved(path) or workspace._is_excluded(path):
                    continue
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
                    handle = _win_open_read_handle(api, parent, path.parts[-1])
                    fd = _win_validated_fd(
                        api,
                        handle,
                        "workspace read target",
                        os.O_RDONLY,
                    )
                    try:
                        content = _read_all(fd)
                    finally:
                        os.close(fd)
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
                result.append(
                    (
                        path,
                        (hashlib.sha256(content).hexdigest(), len(content), content),
                    )
                )
                probe.check()
            return tuple(result)
    except WorkspaceError:
        raise
    except AnchoredPathError as exc:
        path = paths[0]
        parent = "/".join(parent_parts) or "."
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            f"unsafe workspace scan parent {parent}: {exc}",
            path=path,
        ) from exc
    except OSError as exc:
        path = paths[0]
        parent = "/".join(parent_parts) or "."
        raise WorkspaceError(
            WorkspaceErrorKind.READ_FAILED,
            f"failed to open workspace scan parent {parent}: {exc}",
            path=path,
        ) from exc


def _scan_candidate(
    workspace: ResumableFilesystemWorkspace,
    candidate: Path,
    probe: _StopProbe,
) -> _ExactItem | None:
    probe.check()
    local: _ExactShape = {}
    workspace._add_scanned_file(candidate, local, True)
    probe.check()
    if not local:
        return None
    if len(local) != 1:
        raise WorkspaceError(
            WorkspaceErrorKind.READ_FAILED,
            "workspace scan worker returned an invalid file result",
        )
    return next(iter(local.items()))


def _metadata_shape(
    workspace: ResumableFilesystemWorkspace,
    probe: _StopProbe,
) -> _MetadataShape:
    workspace._ensure_active()
    candidates: list[Path] = []
    for base in workspace._scan_bases():
        probe.check()
        if not base.exists():
            continue
        if workspace._is_link_like(base):
            relative = workspace._relative_path(base)
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                f"link/reparse point is not allowed in workspace observation: {relative}",
                path=relative,
            )
        if base.is_file():
            candidates.append(base)
            continue
        for directory, dir_names, file_names in os.walk(
            base,
            topdown=True,
            onerror=workspace._raise_walk_error,
            followlinks=False,
        ):
            probe.check()
            directory_path = Path(directory)
            safe_dirs: list[str] = []
            for name in sorted(dir_names):
                probe.check()
                child = directory_path / name
                relative = workspace._relative_path(child)
                if workspace._is_excluded(relative):
                    continue
                if workspace._is_link_like(child):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"link/reparse directory is not allowed: {relative}",
                        path=relative,
                    )
                safe_dirs.append(name)
            dir_names[:] = safe_dirs
            for name in sorted(file_names):
                probe.check()
                child = directory_path / name
                relative = workspace._relative_path(child)
                if workspace._is_excluded(relative):
                    continue
                if workspace._is_link_like(child):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"link/reparse file is not allowed: {relative}",
                        path=relative,
                    )
                candidates.append(child)

    found: _MetadataShape = {}
    if not candidates:
        return found
    worker_count = min(_METADATA_SCAN_WORKERS, len(candidates))
    pool = ThreadPoolExecutor(
        max_workers=worker_count,
        thread_name_prefix="onec-initial-metadata",
    )
    try:
        iterator = pool.map(
            _scan_metadata_candidate,
            repeat(workspace),
            candidates,
            repeat(probe),
        )
        for item in iterator:
            probe.check()
            if item is not None:
                path, identity = item
                found[path] = identity
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    return found


def _scan_metadata_candidate(
    workspace: ResumableFilesystemWorkspace,
    candidate: Path,
    probe: _StopProbe,
) -> tuple[WorkspacePath, _MetadataIdentity] | None:
    probe.check()
    local: _MetadataShape = {}
    workspace._add_metadata_file(candidate, local)
    probe.check()
    if not local:
        return None
    if len(local) != 1:
        raise WorkspaceError(
            WorkspaceErrorKind.READ_FAILED,
            "workspace metadata worker returned an invalid file result",
        )
    return next(iter(local.items()))


__all__ = ["InitialBaselineCancelled", "capture_initial_baseline"]
