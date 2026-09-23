from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

from agent.change_policy import MutationTarget
from tools.workspace import (
    DiffStat,
    SnapshotFile,
    SnapshotId,
    WorkspaceDiff,
    WorkspaceError,
    WorkspaceErrorKind,
    WorkspacePath,
    WorkspaceSnapshot,
)

from .cow_workspace import CopyOnWriteFilesystemWorkspace

_BASE_PREFIX = "base_configuration"
_EXTENSION_PREFIX = "extension"
_POLICY_PREFIX = "policy"
_POLICY_PATH = WorkspacePath(f"{_POLICY_PREFIX}/change-target.sha256")
_COMPOSITE_PREFIX = "scoped-v1"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class ScopedRuntimeWorkspace:
    """One durable Workspace contract over independent base and extension source scopes."""

    def __init__(
        self,
        base_root: Path,
        extension_root: Path,
        *,
        base_state_root: Path,
        extension_state_root: Path,
    ) -> None:
        self._base = CopyOnWriteFilesystemWorkspace(base_root, state_root=base_state_root)
        try:
            self._extension = CopyOnWriteFilesystemWorkspace(
                extension_root,
                state_root=extension_state_root,
            )
        except BaseException:
            self._base.cleanup()
            raise
        self._target = MutationTarget.BASE_CONFIGURATION
        self._policy_fingerprint: str | None = None
        self._policy_target: MutationTarget | None = None
        self._task_baseline: WorkspaceSnapshot | None = None

    @classmethod
    def reopen(
        cls,
        base_root: Path,
        extension_root: Path,
        *,
        base_state_root: Path,
        extension_state_root: Path,
        workspace_id: str,
        snapshots: tuple[WorkspaceSnapshot, ...],
        task_baseline: WorkspaceSnapshot,
    ) -> ScopedRuntimeWorkspace:
        base_id, extension_id = _parse_workspace_id(workspace_id)
        split = {
            item.snapshot_id: _split_snapshot(item, base_id, extension_id) for item in snapshots
        }
        if task_baseline.snapshot_id not in split:
            split[task_baseline.snapshot_id] = _split_snapshot(
                task_baseline,
                base_id,
                extension_id,
            )
        base_snapshots = tuple(parts[0] for parts in split.values())
        extension_snapshots = tuple(parts[1] for parts in split.values())
        fingerprints = {parts[2] for parts in split.values() if parts[2] is not None}
        if len(fingerprints) > 1:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "persisted scoped snapshots disagree on policy provenance",
            )
        base_baseline, extension_baseline, baseline_policy = _split_snapshot(
            task_baseline,
            base_id,
            extension_id,
        )
        if baseline_policy is not None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "task baseline cannot contain a selected mutation policy",
            )

        self = cls.__new__(cls)
        self._base = CopyOnWriteFilesystemWorkspace.reopen(
            base_root,
            state_root=base_state_root,
            workspace_id=base_id,
            snapshots=base_snapshots,
            task_baseline=base_baseline,
        )
        self._extension = CopyOnWriteFilesystemWorkspace.reopen(
            extension_root,
            state_root=extension_state_root,
            workspace_id=extension_id,
            snapshots=extension_snapshots,
            task_baseline=extension_baseline,
        )
        self._target = MutationTarget.BASE_CONFIGURATION
        self._policy_fingerprint = next(iter(fingerprints), None)
        self._policy_target = None
        self._task_baseline = task_baseline
        return self

    @property
    def workspace_id(self) -> str:
        return f"{_COMPOSITE_PREFIX}.{self._base.workspace_id}.{self._extension.workspace_id}"

    @property
    def root(self) -> Path:
        # Runtime identity and discovery remain anchored to the vendor/base source.
        return self._base.root

    @property
    def state_root(self) -> Path:
        return self._base.state_root

    @property
    def extension_root(self) -> Path:
        return self._extension.root

    @property
    def mutation_target(self) -> MutationTarget:
        return self._target

    @property
    def policy_fingerprint(self) -> str | None:
        return self._policy_fingerprint

    def public_diff_path(self, path: WorkspacePath) -> WorkspacePath:
        """Return the public diff identity for one logical path in the selected scope."""

        if not isinstance(path, WorkspacePath):
            raise TypeError("public diff path requires a WorkspacePath")
        if self._target is MutationTarget.EXTENSION:
            return WorkspacePath(f"{_EXTENSION_PREFIX}/{path.value}")
        return path

    def bind_target(self, target: MutationTarget) -> None:
        if not isinstance(target, MutationTarget):
            raise TypeError("mutation target must be a MutationTarget")
        self._target = target

    def bind_policy(self, fingerprint: str, target: MutationTarget) -> None:
        normalized = _policy_digest(fingerprint)
        if not isinstance(target, MutationTarget):
            raise TypeError("mutation target must be a MutationTarget")
        if self._policy_fingerprint is not None and self._policy_fingerprint != normalized:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "mutation policy fingerprint changed after target selection",
            )
        if self._policy_target is not None and self._policy_target is not target:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "mutation policy target changed after target selection",
            )
        self._policy_fingerprint = normalized
        self._policy_target = target
        self._target = target

    def extension_has(self, path: WorkspacePath) -> bool:
        try:
            self._extension.read_bytes(path)
        except WorkspaceError as exc:
            if exc.kind is WorkspaceErrorKind.INVALID_PATH and exc.path == path:
                candidate = self._extension.root.joinpath(*path.parts)
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    return False
                except OSError as cause:
                    raise WorkspaceError(
                        WorkspaceErrorKind.READ_FAILED,
                        f"failed to confirm extension path ownership: {path}",
                        path=path,
                    ) from cause
            raise
        return True

    def create_task_baseline(self) -> WorkspaceSnapshot:
        if self._task_baseline is not None:
            return self._task_baseline
        if self._policy_fingerprint is not None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "task baseline must be created before mutation policy selection",
            )
        snapshot = self._combine(
            self._base.create_task_baseline(),
            self._extension.create_task_baseline(),
        )
        self._task_baseline = snapshot
        return snapshot

    def create_attempt_snapshot(self) -> WorkspaceSnapshot:
        return self._combine(
            self._base.create_attempt_snapshot(),
            self._extension.create_attempt_snapshot(),
        )

    def read_bytes(self, path: WorkspacePath) -> bytes:
        return self._selected().read_bytes(path)

    def prepare_mutation(
        self,
        path: WorkspacePath,
        check: Callable[[], None] | None = None,
    ) -> None:
        self._selected().prepare_mutation(path, check)

    def prepare_mutation_root(
        self,
        root: WorkspacePath,
        check: Callable[[], None] | None = None,
    ) -> None:
        self._selected().prepare_mutation_root(root, check)

    def write_bytes(self, path: WorkspacePath, content: bytes) -> None:
        self._selected().write_bytes(path, content)

    def delete(self, path: WorkspacePath) -> None:
        self._selected().delete(path)

    def diff(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> WorkspaceDiff:
        diff, _ = self.diff_with_scope_summary(
            snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )
        return diff

    def diff_with_scope_summary(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        context_lines: int = 3,
        max_patch_chars: int = 200_000,
    ) -> tuple[WorkspaceDiff, dict[str, object]]:
        """Compute one exact scoped diff and its structural report provenance together."""

        base_snapshot, extension_snapshot, _ = _split_snapshot(
            snapshot,
            self._base.workspace_id,
            self._extension.workspace_id,
        )
        base = self._base.diff(
            base_snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )
        extension = self._extension.diff(
            extension_snapshot,
            context_lines=context_lines,
            max_patch_chars=max_patch_chars,
        )
        # Preserve direct-mode report compatibility: base paths remain workspace-relative.
        # Extension paths are explicitly namespaced so the two mutable scopes cannot be confused.
        stats = base.stats + tuple(
            _prefix_stat(item, _EXTENSION_PREFIX) for item in extension.stats
        )
        patch = base.patch + _prefix_patch(extension.patch, _EXTENSION_PREFIX)
        truncated = base.truncated or extension.truncated or len(patch) > max_patch_chars
        if len(patch) > max_patch_chars:
            patch = patch[:max_patch_chars]
        diff = WorkspaceDiff(snapshot.snapshot_id, stats, patch, truncated)
        base_paths = [item.path.value for item in base.stats]
        extension_paths = [f"{_EXTENSION_PREFIX}/{item.path.value}" for item in extension.stats]
        scopes: dict[str, object] = {
            MutationTarget.BASE_CONFIGURATION.value: {
                "changed_files": len(base_paths),
                "paths": base_paths,
            },
            MutationTarget.EXTENSION.value: {
                "changed_files": len(extension_paths),
                "paths": extension_paths,
            },
        }
        return diff, scopes

    def diff_scope_summary(self, snapshot: WorkspaceSnapshot) -> dict[str, object]:
        """Report scope provenance structurally, never by parsing namespaced path strings."""

        _, scopes = self.diff_with_scope_summary(snapshot, max_patch_chars=1)
        return scopes

    def scope_snapshot_matches(
        self,
        snapshot: WorkspaceSnapshot,
        target: MutationTarget,
    ) -> bool | None:
        base_snapshot, extension_snapshot, _ = _split_snapshot(
            snapshot,
            self._base.workspace_id,
            self._extension.workspace_id,
        )
        if target is MutationTarget.EXTENSION:
            return self._extension.quick_snapshot_matches(extension_snapshot)
        return self._base.quick_snapshot_matches(base_snapshot)

    def prepare_full_rollback(self, snapshot: WorkspaceSnapshot) -> None:
        base_snapshot, extension_snapshot, _ = _split_snapshot(
            snapshot,
            self._base.workspace_id,
            self._extension.workspace_id,
        )
        self._base.prepare_full_rollback(base_snapshot)
        self._extension.prepare_full_rollback(extension_snapshot)

    def rollback_attempt(self, snapshot: WorkspaceSnapshot) -> None:
        base_snapshot, extension_snapshot, _ = _split_snapshot(
            snapshot,
            self._base.workspace_id,
            self._extension.workspace_id,
        )
        errors: list[Exception] = []
        for workspace, scoped_snapshot in (
            (self._base, base_snapshot),
            (self._extension, extension_snapshot),
        ):
            try:
                workspace.rollback_attempt(scoped_snapshot)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            primary = errors[0]
            for extra in errors[1:]:
                primary.add_note(f"other scope rollback also failed: {type(extra).__name__}")
            raise WorkspaceError(
                WorkspaceErrorKind.RESTORE_FAILED,
                "failed restoring all configured mutation scopes",
            ) from primary

    def rollback_task(self) -> None:
        if self._task_baseline is None:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_UNKNOWN,
                "scoped task baseline has not been created",
            )
        self.rollback_attempt(self._task_baseline)

    def cleanup(self) -> None:
        errors: list[Exception] = []
        for workspace in (self._base, self._extension):
            try:
                workspace.cleanup()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            primary = errors[0]
            for extra in errors[1:]:
                primary.add_note(f"other scope cleanup also failed: {type(extra).__name__}")
            raise primary

    def _selected(self) -> CopyOnWriteFilesystemWorkspace:
        if self._target is MutationTarget.EXTENSION:
            return self._extension
        return self._base

    def _combine(
        self,
        base: WorkspaceSnapshot,
        extension: WorkspaceSnapshot,
    ) -> WorkspaceSnapshot:
        items: list[SnapshotFile] = [
            *(_prefix_file(item, _BASE_PREFIX) for item in base.files),
            *(_prefix_file(item, _EXTENSION_PREFIX) for item in extension.files),
        ]
        if self._policy_fingerprint is not None:
            items.append(SnapshotFile(_POLICY_PATH, self._policy_fingerprint, 0))
        files = tuple(sorted(items, key=lambda item: item.path.value))
        return WorkspaceSnapshot(
            SnapshotId(_manifest_digest(files)),
            self.workspace_id,
            files,
        )


def copy_extension_source(template_root: Path | None, destination: Path) -> None:
    """Create one task-owned extension scope without following links/reparse points."""

    destination = Path(os.path.abspath(destination))
    if destination.exists() or destination.is_symlink():
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            f"task extension destination already exists: {destination}",
        )
    parent = destination.parent
    if not _real_directory(parent):
        raise WorkspaceError(
            WorkspaceErrorKind.INVALID_PATH,
            f"task extension parent is unavailable: {parent}",
        )

    source: Path | None = None
    if template_root is not None:
        source = Path(os.path.abspath(template_root))
        if not _real_directory(source):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                f"extension template must be a real directory: {source}",
            )
        if _paths_overlap(source, destination):
            raise WorkspaceError(
                WorkspaceErrorKind.INVALID_PATH,
                "extension template must not overlap the task-owned destination",
            )

    destination.mkdir()
    if source is None:
        return

    try:
        for current, directories, filenames in os.walk(source, followlinks=False):
            current_path = Path(current)
            current_info = current_path.lstat()
            if _link_like(current_info):
                raise WorkspaceError(
                    WorkspaceErrorKind.LINK_ESCAPE,
                    "extension template contains a link/reparse point",
                )
            relative_dir = current_path.relative_to(source)
            for name in list(directories):
                child = current_path / name
                info = child.lstat()
                if _link_like(info) or not stat.S_ISDIR(info.st_mode):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"unsafe extension template directory: {child}",
                    )
                logical = WorkspacePath((relative_dir / name).as_posix())
                (destination / logical.value).mkdir(exist_ok=False)
            for name in filenames:
                child = current_path / name
                info = child.lstat()
                if _link_like(info) or not stat.S_ISREG(info.st_mode):
                    raise WorkspaceError(
                        WorkspaceErrorKind.LINK_ESCAPE,
                        f"unsafe extension template file: {child}",
                    )
                logical = WorkspacePath((relative_dir / name).as_posix())
                target = destination / logical.value
                data = child.read_bytes()
                with target.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
    except BaseException:
        _remove_new_tree(destination)
        raise


def remove_task_extension_source(root: Path) -> None:
    root = Path(os.path.abspath(root))
    if not root.exists():
        return
    if not _real_directory(root):
        raise WorkspaceError(
            WorkspaceErrorKind.LINK_ESCAPE,
            "task extension source root is unsafe for cleanup",
        )
    for current, directories, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        if _link_like(current_path.lstat()):
            raise WorkspaceError(
                WorkspaceErrorKind.LINK_ESCAPE,
                "task extension source contains a link/reparse point",
            )
        for name in (*directories, *filenames):
            if _link_like((current_path / name).lstat()):
                raise WorkspaceError(
                    WorkspaceErrorKind.LINK_ESCAPE,
                    "task extension source contains a link/reparse point",
                )
    shutil.rmtree(root)


def _remove_new_tree(root: Path) -> None:
    if not root.exists():
        return
    # This path was created by copy_extension_source in the same call and never exposed.
    shutil.rmtree(root)


def _parse_workspace_id(value: str) -> tuple[str, str]:
    parts = value.split(".")
    if len(parts) != 3 or parts[0] != _COMPOSITE_PREFIX:
        raise WorkspaceError(
            WorkspaceErrorKind.SNAPSHOT_CORRUPT,
            "persisted scoped workspace identity is invalid",
        )
    for item in parts[1:]:
        if len(item) != 32 or any(char not in "0123456789abcdef" for char in item):
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                "persisted scoped child workspace identity is invalid",
            )
    return parts[1], parts[2]


def _split_snapshot(
    snapshot: WorkspaceSnapshot,
    base_id: str,
    extension_id: str,
) -> tuple[WorkspaceSnapshot, WorkspaceSnapshot, str | None]:
    base_files: list[SnapshotFile] = []
    extension_files: list[SnapshotFile] = []
    policy_fingerprint: str | None = None
    for item in snapshot.files:
        if item.path.parts[0] == _BASE_PREFIX:
            base_files.append(_unprefix_file(item, _BASE_PREFIX))
        elif item.path.parts[0] == _EXTENSION_PREFIX:
            extension_files.append(_unprefix_file(item, _EXTENSION_PREFIX))
        elif item.path == _POLICY_PATH:
            if policy_fingerprint is not None or item.size != 0:
                raise WorkspaceError(
                    WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                    "scoped snapshot contains invalid policy provenance",
                )
            policy_fingerprint = _policy_digest(item.sha256)
        else:
            raise WorkspaceError(
                WorkspaceErrorKind.SNAPSHOT_CORRUPT,
                f"scoped snapshot contains unknown root: {item.path}",
            )
    base_tuple = tuple(sorted(base_files, key=lambda item: item.path.value))
    extension_tuple = tuple(sorted(extension_files, key=lambda item: item.path.value))
    return (
        WorkspaceSnapshot(SnapshotId(_manifest_digest(base_tuple)), base_id, base_tuple),
        WorkspaceSnapshot(
            SnapshotId(_manifest_digest(extension_tuple)),
            extension_id,
            extension_tuple,
        ),
        policy_fingerprint,
    )


def _prefix_file(item: SnapshotFile, prefix: str) -> SnapshotFile:
    return SnapshotFile(
        WorkspacePath(f"{prefix}/{item.path.value}"),
        item.sha256,
        item.size,
    )


def _unprefix_file(item: SnapshotFile, prefix: str) -> SnapshotFile:
    parts = item.path.parts
    if len(parts) < 2 or parts[0] != prefix:
        raise WorkspaceError(
            WorkspaceErrorKind.SNAPSHOT_CORRUPT,
            f"invalid {prefix} snapshot path: {item.path}",
        )
    return SnapshotFile(WorkspacePath("/".join(parts[1:])), item.sha256, item.size)


def _prefix_stat(item: DiffStat, prefix: str) -> DiffStat:
    return DiffStat(
        WorkspacePath(f"{prefix}/{item.path.value}"),
        item.kind,
        item.added_lines,
        item.removed_lines,
        item.before_size,
        item.after_size,
    )


def _prefix_patch(patch: str, prefix: str) -> str:
    if not patch:
        return ""
    output: list[str] = []
    for line in patch.splitlines(keepends=True):
        for marker in ("--- a/", "+++ b/"):
            if line.startswith(marker):
                line = marker + prefix + "/" + line[len(marker) :]
                break
        if line.startswith("Binary files a/"):
            line = line.replace("Binary files a/", f"Binary files a/{prefix}/", 1).replace(
                " and b/",
                f" and b/{prefix}/",
                1,
            )
        output.append(line)
    return "".join(output)


def _manifest_digest(files: tuple[SnapshotFile, ...]) -> str:
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.path.value.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(item.sha256.encode("ascii"))
        digest.update(b"\x00")
        digest.update(str(item.size).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _policy_digest(value: str) -> str:
    normalized = value.casefold()
    if len(normalized) != 64 or any(char not in "0123456789abcdef" for char in normalized):
        raise WorkspaceError(
            WorkspaceErrorKind.SNAPSHOT_CORRUPT,
            "mutation policy fingerprint must be a SHA-256 digest",
        )
    return normalized


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _paths_overlap(left: Path, right: Path) -> bool:
    left_real = Path(os.path.realpath(os.path.abspath(left)))
    right_real = Path(os.path.realpath(os.path.abspath(right)))
    return (
        left_real == right_real
        or left_real in right_real.parents
        or right_real in left_real.parents
    )


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


__all__ = ["ScopedRuntimeWorkspace", "copy_extension_source", "remove_task_extension_source"]
