from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

from tools.workspace import (
    SnapshotFile,
    SnapshotId,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from ._workspace_atomic import AnchoredPathError
from ._workspace_safe_io import read_source_anchored, write_source_anchored
from .resumable_workspace import ResumableFilesystemWorkspace

_Generation = tuple[int, int, int, int, int]
_Shape = dict[WorkspacePath, _Generation]
_GenerationState = tuple[_Shape, frozenset[WorkspacePath]]
_SCHEMA = 1
_GENERATION_PREFIX = ".onec-cow-generation-"
_MAP_PREFIX = ".onec-cow-map-"
_PREP_PREFIX = ".onec-cow-prep-"
_FULL_PREP_PREFIX = ".onec-cow-prepared-all-"
_MANIFEST_PATH = WorkspacePath(".onec-cow-generation-manifest")


class CopyOnWriteFilesystemWorkspace(ResumableFilesystemWorkspace):
    """Lazy generation snapshots with exact originals captured before mutation.

    On Windows the cheap generation guard intentionally uses enumeration metadata rather
    than opening every source file for ChangeTime. A hostile same-size write with a
    deliberately restored mtime can evade that guard; product-owned mutations remain
    exact because their original bytes are durably captured before the mutation starts.
    """

    def create_task_baseline(self) -> WorkspaceSnapshot:
        return self._task_baseline or self.create_lazy_task_baseline()

    def create_lazy_task_baseline(
        self,
        check: Callable[[], None] | None = None,
    ) -> WorkspaceSnapshot:
        self._ensure_active()
        if self._task_baseline is not None:
            return self._task_baseline
        guard = check or (lambda: None)
        before = self._scan_generation(guard)
        for _ in range(4):
            guard()
            after = self._scan_generation(guard)
            if before == after:
                files = tuple(
                    SnapshotFile(path, _lazy_token(path, identity[0]), identity[0])
                    for path, identity in _ordered(after)
                )
                snapshot = self._publish(files, after, frozenset(after))
                self._task_baseline = snapshot
                return snapshot
            before = after
        raise self._error("workspace generation did not stabilize during lazy baseline")

    def _create_snapshot(self) -> WorkspaceSnapshot:
        base = self._latest_stable_snapshot()
        if base is None:
            return super()._create_snapshot()
        state = self._generation_state(base)
        if state is None:
            return super()._create_snapshot()
        expected, lazy = state
        before = self._scan_generation()
        previous = base.by_path()
        files: list[SnapshotFile] = []
        next_lazy: set[WorkspacePath] = set()
        for path, identity in _ordered(before):
            prior = previous.get(path)
            if (
                prior is not None
                and expected.get(path) == identity
                and not self._prepared(base, path)
            ):
                files.append(prior)
                if path in lazy:
                    next_lazy.add(path)
                continue
            content = self.read_bytes(path)
            digest = hashlib.sha256(content).hexdigest()
            self._store_blob(digest, content)
            files.append(SnapshotFile(path, digest, len(content)))
        after = self._scan_generation()
        if before != after:
            return super()._create_full_snapshot()
        return self._publish(tuple(files), after, frozenset(next_lazy))

    def quick_snapshot_matches(self, snapshot: WorkspaceSnapshot) -> bool | None:
        state = self._generation_state(snapshot)
        if state is None:
            return super().quick_snapshot_matches(snapshot)
        self._require_snapshot(snapshot)
        return self._scan_generation() == state[0]

    def write_bytes(self, path: WorkspacePath, content: bytes) -> None:
        self.prepare_mutation(path)
        super().write_bytes(path, content)

    def delete(self, path: WorkspacePath) -> None:
        self.prepare_mutation(path)
        super().delete(path)

    def prepare_mutation(
        self,
        path: WorkspacePath,
        check: Callable[[], None] | None = None,
    ) -> None:
        guard = check or (lambda: None)
        guard()
        base = self._latest_stable_snapshot()
        if base is None:
            return
        state = self._generation_state(base)
        if state is None or self._prepared(base, path):
            return
        guard()
        shape, lazy = state
        expected = shape.get(path)
        current = self._generation_for_path(path)
        guard()
        if expected is None:
            if current is not None:
                raise self._error(f"path appeared outside mutation lifecycle: {path}", path)
        elif current != expected:
            raise self._error(f"path changed before COW preparation: {path}", path)
        elif path in lazy:
            self._materialize(base, path, expected, guard)
        guard()
        self._write_prepared(base, "path", path)
        self._prepared_paths(base).add(path)

    def prepare_mutation_root(
        self,
        root: WorkspacePath,
        check: Callable[[], None] | None = None,
    ) -> None:
        guard = check or (lambda: None)
        guard()
        base = self._latest_stable_snapshot()
        if base is None:
            return
        state = self._generation_state(base)
        if state is None or root in self._prepared_roots(base):
            return
        shape, lazy = state
        expected = {path: value for path, value in shape.items() if path.is_within(root)}
        current = self._scan_generation_root(root, guard)
        guard()
        if current != expected:
            raise self._error(f"object root changed before COW preparation: {root}", root)
        for path, identity in _ordered(expected):
            guard()
            if path in lazy:
                self._materialize(base, path, identity, guard)
        guard()
        self._write_prepared(base, "root", root)
        self._prepared_roots(base).add(root)

    def prepare_full_rollback(
        self,
        snapshot: WorkspaceSnapshot,
        check: Callable[[], None] | None = None,
    ) -> None:
        """Materialize one exact snapshot before an operation that owns full-tree rollback."""

        guard = check or (lambda: None)
        target = self._require_snapshot(snapshot)
        state = self._generation_state(target)
        if state is None:
            return
        shape, lazy = state
        guard()
        if self._scan_generation(guard) != shape:
            raise self._error("workspace changed before full rollback preparation")
        for path, identity in _ordered(shape):
            guard()
            if path in lazy:
                self._materialize(target, path, identity, guard)
        guard()
        if self._scan_generation(guard) != shape:
            raise self._error("workspace changed during full rollback preparation")
        marker = _full_prepared_bytes(target.snapshot_id)
        self._write_immutable_marker(_FULL_PREP_PREFIX + target.snapshot_id.value, marker)

    def _materialize(
        self,
        snapshot: WorkspaceSnapshot,
        path: WorkspacePath,
        identity: _Generation,
        check: Callable[[], None] | None = None,
    ) -> None:
        guard = check or (lambda: None)
        guard()
        token = _lazy_token(path, identity[0])
        item = snapshot.by_path().get(path)
        if item is None or item.sha256 != token:
            raise self._error(f"lazy snapshot entry is inconsistent: {path}", path)
        mapped = self._mapped(token)
        if mapped is not None:
            super()._read_blob(mapped, path)
            return
        guard()
        content = self.read_bytes(path)
        guard()
        if self._generation_for_path(path) != identity or len(content) != identity[0]:
            raise self._error(f"path changed while capturing COW original: {path}", path)
        digest = hashlib.sha256(content).hexdigest()
        guard()
        self._store_blob(digest, content)
        guard()
        self._write_immutable_marker(_MAP_PREFIX + token, b"map-v1 " + digest.encode() + b"\n")

    def _restore_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        state = self._generation_state(snapshot)
        if state is None:
            super()._restore_snapshot(snapshot)
            return
        self._ensure_active()
        target_shape, _ = state
        target = snapshot.by_path()
        current = self._scan_generation()
        changed = [path for path, value in target_shape.items() if current.get(path) != value]
        extras = sorted(set(current) - set(target), key=lambda item: item.value, reverse=True)
        try:
            originals = {path: self._read_blob(target[path].sha256, path) for path in changed}
            for path in extras:
                if not self._durably_prepared(snapshot, path):
                    raise self._restore_error(
                        f"refusing to remove unprepared external path: {path}", path
                    )
            for path in extras:
                super().delete(path)
            for path, content in sorted(originals.items(), key=lambda item: item[0].value):
                candidate = self._resolve_workspace_path(path, allow_missing=True)
                if candidate.is_dir():
                    self._remove_empty_directory_tree(candidate, path)
                self._write_atomic(candidate, content, path)
                if self.read_bytes(path) != content:
                    raise self._restore_error(f"COW rollback readback mismatch: {path}", path)
            restored = self._scan_generation()
            if set(restored) != set(target):
                raise self._restore_error("COW rollback restored an unexpected path set")
            self._refresh(snapshot, restored)
        except WorkspaceError as exc:
            if exc.kind is WorkspaceErrorKind.RESTORE_FAILED:
                raise
            raise self._restore_error(f"failed restoring COW snapshot: {exc}", exc.path) from exc
        except OSError as exc:
            raise self._restore_error(f"failed restoring COW snapshot: {exc}") from exc

    def _read_blob(self, digest: str, path: WorkspacePath) -> bytes:
        try:
            return super()._read_blob(digest, path)
        except WorkspaceError as original:
            if original.kind is not WorkspaceErrorKind.SNAPSHOT_CORRUPT:
                raise
            mapped = self._mapped(digest)
            if mapped is None:
                raise
            return super()._read_blob(mapped, path)

    def _validate_reopened_snapshots(
        self,
        snapshots: Sequence[WorkspaceSnapshot],
        task_baseline: WorkspaceSnapshot,
    ) -> None:
        unique: dict[SnapshotId, WorkspaceSnapshot] = {}
        for snapshot in snapshots:
            if snapshot.workspace_id != self._workspace_id:
                raise self._error("persisted snapshot belongs to another workspace")
            if self._manifest_digest(snapshot.files) != snapshot.snapshot_id.value:
                raise self._error("persisted snapshot manifest hash mismatch")
            if snapshot.snapshot_id in unique and unique[snapshot.snapshot_id] != snapshot:
                raise self._error("conflicting persisted snapshots share one ID")
            state = self._generation_state(snapshot)
            lazy = frozenset() if state is None else state[1]
            if state is not None:
                self._metadata_cache()[snapshot.snapshot_id] = dict(state[0])
            for item in snapshot.files:
                if item.path in lazy:
                    continue
                if len(super()._read_blob(item.sha256, item.path)) != item.size:
                    raise self._error(f"snapshot blob size mismatch: {item.path}", item.path)
            unique[snapshot.snapshot_id] = snapshot
        baseline = unique.get(task_baseline.snapshot_id)
        if baseline is None or baseline != task_baseline:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN, "task baseline is unavailable"
            )
        self._known_snapshots = dict(unique)
        self._task_baseline = task_baseline

    def _publish(
        self,
        files: tuple[SnapshotFile, ...],
        shape: _Shape,
        lazy: frozenset[WorkspacePath],
    ) -> WorkspaceSnapshot:
        snapshot = WorkspaceSnapshot(
            SnapshotId(self._manifest_digest(files)),
            self.workspace_id,
            files,
        )
        self._persist_generation(snapshot, shape, lazy)
        self._known_snapshots[snapshot.snapshot_id] = snapshot
        return snapshot

    def _refresh(self, snapshot: WorkspaceSnapshot, shape: _Shape) -> None:
        state = self._generation_state(snapshot)
        if state is None or set(shape) != {item.path for item in snapshot.files}:
            raise self._error("cannot refresh invalid COW generation state")
        self._persist_generation(snapshot, shape, state[1])
        self._prepared_paths(snapshot).clear()
        self._prepared_roots(snapshot).clear()
        self._known_snapshots.pop(snapshot.snapshot_id, None)
        self._known_snapshots[snapshot.snapshot_id] = snapshot

    def _persist_generation(
        self,
        snapshot: WorkspaceSnapshot,
        shape: _Shape,
        lazy: frozenset[WorkspacePath],
    ) -> None:
        payload = _generation_bytes(shape, lazy)
        digest = hashlib.sha256(payload).hexdigest()
        self._store_blob(digest, payload)
        marker = b"generation-v1 " + digest.encode() + b"\n"
        self._write_marker(_GENERATION_PREFIX + snapshot.snapshot_id.value, marker)
        self._generation_cache()[snapshot.snapshot_id] = (dict(shape), lazy)
        self._metadata_cache()[snapshot.snapshot_id] = dict(shape)

    def _generation_state(self, snapshot: WorkspaceSnapshot) -> _GenerationState | None:
        marker = self._read_marker(_GENERATION_PREFIX + snapshot.snapshot_id.value)
        if marker is None:
            return None
        digest = _digest_marker(marker, b"generation-v1 ")
        cached = self._generation_cache().get(snapshot.snapshot_id)
        if cached is not None and self._generation_digests().get(snapshot.snapshot_id) == digest:
            return cached
        payload = super()._read_blob(digest, _MANIFEST_PATH)
        state = _parse_generation(payload, snapshot)
        self._generation_cache()[snapshot.snapshot_id] = state
        self._generation_digests()[snapshot.snapshot_id] = digest
        return state

    def _mapped(self, token: str) -> str | None:
        marker = self._read_marker(_MAP_PREFIX + token)
        return None if marker is None else _digest_marker(marker, b"map-v1 ")

    def _prepared(self, snapshot: WorkspaceSnapshot, path: WorkspacePath) -> bool:
        return path in self._prepared_paths(snapshot) or any(
            path.is_within(root) for root in self._prepared_roots(snapshot)
        )

    def _durably_prepared(self, snapshot: WorkspaceSnapshot, path: WorkspacePath) -> bool:
        full_marker = self._read_marker(_FULL_PREP_PREFIX + snapshot.snapshot_id.value)
        if full_marker == _full_prepared_bytes(snapshot.snapshot_id):
            return True
        if self._prepared_marker(snapshot, "path", path):
            return True
        parts = path.parts
        return any(
            self._prepared_marker(snapshot, "root", WorkspacePath("/".join(parts[:size])))
            for size in range(1, len(parts) + 1)
        )

    def _write_prepared(self, snapshot: WorkspaceSnapshot, kind: str, path: WorkspacePath) -> None:
        content = _prepared_bytes(snapshot.snapshot_id, kind, path)
        self._write_immutable_marker(_prepared_name(snapshot.snapshot_id, kind, path), content)

    def _prepared_marker(self, snapshot: WorkspaceSnapshot, kind: str, path: WorkspacePath) -> bool:
        name = _prepared_name(snapshot.snapshot_id, kind, path)
        return self._read_marker(name) == _prepared_bytes(snapshot.snapshot_id, kind, path)

    def _scan_generation(self, check: Callable[[], None] | None = None) -> _Shape:
        self._ensure_active()
        guard = check or (lambda: None)
        found: _Shape = {}
        for base in self._scan_bases():
            guard()
            try:
                info = base.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise WorkspaceError(WorkspaceErrorKind.READ_FAILED, str(exc)) from exc
            if self._stat_is_link_like(info):
                raise self._error(f"unsafe generation root: {self._relative_path(base)}")
            if stat.S_ISREG(info.st_mode):
                self._add_generation(base, info, found)
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise self._error("generation root is not a file or directory")
            self._walk_generation_directory(base, guard, found)
        return found

    def _scan_generation_root(
        self,
        root: WorkspacePath,
        check: Callable[[], None] | None = None,
    ) -> _Shape:
        self._ensure_active()
        guard = check or (lambda: None)
        guard()
        candidate = self._resolve_workspace_path(root, allow_missing=True)
        found: _Shape = {}
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return found
        except OSError as exc:
            raise WorkspaceError(WorkspaceErrorKind.READ_FAILED, str(exc), path=root) from exc
        if self._stat_is_link_like(info):
            raise self._error(f"unsafe generation root: {root}", root)
        if stat.S_ISREG(info.st_mode):
            self._add_generation(candidate, info, found)
            return found
        if not stat.S_ISDIR(info.st_mode):
            raise self._error(f"generation root is not a file or directory: {root}", root)
        self._walk_generation_directory(candidate, guard, found)
        return found

    def _walk_generation_directory(
        self,
        base: Path,
        guard: Callable[[], None],
        found: _Shape,
    ) -> None:
        pending = [base]
        while pending:
            guard()
            directory = pending.pop()
            try:
                entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
            except OSError as exc:
                relative = self._relative_path(directory)
                raise WorkspaceError(
                    WorkspaceErrorKind.READ_FAILED,
                    str(exc),
                    path=relative,
                ) from exc
            children: list[Path] = []
            for entry in entries:
                guard()
                child = Path(entry.path)
                relative = self._relative_path(child)
                if self._is_excluded(relative):
                    continue
                try:
                    child_info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise WorkspaceError(
                        WorkspaceErrorKind.READ_FAILED,
                        str(exc),
                        path=relative,
                    ) from exc
                if self._stat_is_link_like(child_info):
                    raise self._error(f"unsafe generation entry: {relative}", relative)
                if stat.S_ISDIR(child_info.st_mode):
                    if self._is_traversable(relative):
                        children.append(child)
                elif stat.S_ISREG(child_info.st_mode):
                    self._add_generation(child, child_info, found)
                else:
                    raise self._error(f"non-regular generation entry: {relative}", relative)
            pending.extend(reversed(children))

    def _add_generation(self, candidate: Path, info: os.stat_result, found: _Shape) -> None:
        path = self._relative_path(candidate)
        if self._is_approved(path) and not self._is_excluded(path):
            found[path] = _identity(info)

    def _generation_for_path(self, path: WorkspacePath) -> _Generation | None:
        candidate = self._resolve_workspace_path(path, allow_missing=True)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkspaceError(WorkspaceErrorKind.READ_FAILED, str(exc), path=path) from exc
        if self._stat_is_link_like(info) or not stat.S_ISREG(info.st_mode):
            raise self._error(f"generation path is not a regular file: {path}", path)
        return _identity(info)

    def _read_marker(self, name: str) -> bytes | None:
        try:
            return read_source_anchored(self._blob_root, self._anchored_blob_identity, (name,))
        except OSError as exc:
            if _missing(exc):
                return None
            raise self._error(f"COW marker is unreadable: {name}") from exc

    def _write_marker(self, name: str, content: bytes) -> None:
        try:
            write_source_anchored(self._blob_root, self._anchored_blob_identity, (name,), content)
        except (AnchoredPathError, OSError) as exc:
            raise self._error(f"failed to persist COW marker: {name}") from exc
        if self._read_marker(name) != content:
            raise self._error(f"COW marker readback mismatch: {name}")

    def _write_immutable_marker(self, name: str, content: bytes) -> None:
        existing = self._read_marker(name)
        if existing is not None and existing != content:
            raise self._error(f"immutable COW marker changed: {name}")
        if existing is None:
            self._write_marker(name, content)

    def _prepared_paths(self, snapshot: WorkspaceSnapshot) -> set[WorkspacePath]:
        raw = getattr(self, "_cow_prepared_paths", None)
        if raw is None:
            raw = {}
            self._cow_prepared_paths = raw
        cache = cast(dict[SnapshotId, set[WorkspacePath]], raw)
        return cache.setdefault(snapshot.snapshot_id, set())

    def _prepared_roots(self, snapshot: WorkspaceSnapshot) -> set[WorkspacePath]:
        raw = getattr(self, "_cow_prepared_roots", None)
        if raw is None:
            raw = {}
            self._cow_prepared_roots = raw
        cache = cast(dict[SnapshotId, set[WorkspacePath]], raw)
        return cache.setdefault(snapshot.snapshot_id, set())

    def _generation_cache(self) -> dict[SnapshotId, _GenerationState]:
        raw = getattr(self, "_cow_generation_states", None)
        if raw is None:
            raw = {}
            self._cow_generation_states = raw
        return cast(dict[SnapshotId, _GenerationState], raw)

    def _generation_digests(self) -> dict[SnapshotId, str]:
        raw = getattr(self, "_cow_generation_digests", None)
        if raw is None:
            raw = {}
            self._cow_generation_digests = raw
        return cast(dict[SnapshotId, str], raw)

    def _finish_cleanup_state(self) -> None:
        super()._finish_cleanup_state()
        for name in (
            "_cow_prepared_paths",
            "_cow_prepared_roots",
            "_cow_generation_states",
            "_cow_generation_digests",
        ):
            cache = getattr(self, name, None)
            if cache is not None:
                cache.clear()

    @staticmethod
    def _error(message: str, path: WorkspacePath | None = None) -> WorkspaceError:
        return WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, message, path=path)

    @staticmethod
    def _restore_error(message: str, path: WorkspacePath | None = None) -> WorkspaceError:
        return WorkspaceError(WorkspaceErrorKind.RESTORE_FAILED, message, path=path)


def _identity(info: os.stat_result) -> _Generation:
    if os.name == "nt":
        value = int(info.st_mtime_ns)
        return int(info.st_size), value, value, 0, 0
    return (
        int(info.st_size),
        int(info.st_mtime_ns),
        int(info.st_ctime_ns),
        int(info.st_dev),
        int(info.st_ino),
    )


def _ordered(shape: _Shape) -> list[tuple[WorkspacePath, _Generation]]:
    return sorted(shape.items(), key=lambda item: item[0].value)


def _lazy_token(path: WorkspacePath, size: int) -> str:
    return hashlib.sha256(f"cow-v1\0{path.value}\0{size}".encode()).hexdigest()


def _generation_bytes(shape: _Shape, lazy: frozenset[WorkspacePath]) -> bytes:
    payload = {
        "schema_version": _SCHEMA,
        "files": [[path.value, *identity, path in lazy] for path, identity in _ordered(shape)],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def _parse_generation(payload: bytes, snapshot: WorkspaceSnapshot) -> _GenerationState:
    try:
        raw = json.loads(payload.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "invalid COW manifest") from exc
    if (
        not isinstance(raw, dict)
        or set(raw) != {"schema_version", "files"}
        or raw["schema_version"] != _SCHEMA
    ):
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "invalid COW manifest shape")
    records = raw["files"]
    if not isinstance(records, list):
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "invalid COW file records")
    by_path = snapshot.by_path()
    shape: _Shape = {}
    lazy: set[WorkspacePath] = set()
    for record in records:
        if not _valid_record(record):
            raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "invalid COW file record")
        assert isinstance(record, list)
        path_raw = record[0]
        lazy_raw = record[6]
        assert isinstance(path_raw, str)
        assert isinstance(lazy_raw, bool)
        values = record[1:6]
        assert all(isinstance(item, int) and not isinstance(item, bool) for item in values)
        identity: _Generation = (
            int(values[0]),
            int(values[1]),
            int(values[2]),
            int(values[3]),
            int(values[4]),
        )
        path = WorkspacePath(path_raw)
        item = by_path.get(path)
        if path in shape or item is None or item.size != identity[0]:
            raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "COW manifest mismatch")
        if lazy_raw:
            if item.sha256 != _lazy_token(path, identity[0]):
                raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "COW token mismatch")
            lazy.add(path)
        shape[path] = identity
    if set(shape) != set(by_path):
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "COW path-set mismatch")
    return shape, frozenset(lazy)


def _valid_record(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 7
        and isinstance(value[0], str)
        and all(isinstance(item, int) and not isinstance(item, bool) for item in value[1:6])
        and isinstance(value[6], bool)
    )


def _full_prepared_bytes(snapshot: SnapshotId) -> bytes:
    return f"prepared-all-v1\t{snapshot.value}\n".encode()


def _prepared_name(snapshot: SnapshotId, kind: str, path: WorkspacePath) -> str:
    digest = hashlib.sha256(f"{snapshot.value}\0{kind}\0{path.value}".encode()).hexdigest()
    return _PREP_PREFIX + digest


def _prepared_bytes(snapshot: SnapshotId, kind: str, path: WorkspacePath) -> bytes:
    if kind not in {"path", "root"}:
        raise ValueError("invalid COW preparation kind")
    return f"prepared-v1\t{snapshot.value}\t{kind}\t{path.value}\n".encode()


def _digest_marker(marker: bytes, prefix: bytes) -> str:
    if not marker.startswith(prefix) or not marker.endswith(b"\n"):
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "invalid COW digest marker")
    try:
        digest = marker[len(prefix) : -1].decode("ascii").casefold()
    except UnicodeDecodeError as exc:
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "non-ASCII COW marker") from exc
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise WorkspaceError(WorkspaceErrorKind.SNAPSHOT_CORRUPT, "invalid COW digest")
    return digest


def _missing(exc: OSError) -> bool:
    return getattr(exc, "errno", None) == 2 or getattr(exc, "winerror", None) in {2, 3}


__all__ = ["CopyOnWriteFilesystemWorkspace"]
