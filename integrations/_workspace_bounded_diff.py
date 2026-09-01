from __future__ import annotations

import difflib
import hashlib
from typing import Protocol

from tools.workspace import (
    ChangeKind,
    DiffStat,
    WorkspaceDiff,
    WorkspacePath,
    WorkspaceSnapshot,
)

_PATCH_TRUNCATION_MARKER = "\n... [patch truncated]\n"


class _DiffWorkspace(Protocol):
    def _ensure_active(self) -> None: ...

    def _require_snapshot(self, snapshot: WorkspaceSnapshot) -> WorkspaceSnapshot: ...

    def _scan_current(
        self,
        *,
        include_bytes: bool,
    ) -> dict[WorkspacePath, tuple[str, int, bytes]]: ...

    def _read_blob(self, digest: str, path: WorkspacePath) -> bytes: ...

    def _decode_text(self, content: bytes) -> str | None: ...


def bounded_diff(
    workspace: _DiffWorkspace,
    snapshot: WorkspaceSnapshot,
    *,
    context_lines: int,
    max_patch_chars: int,
) -> WorkspaceDiff:
    workspace._ensure_active()
    if context_lines < 0:
        raise ValueError("context_lines must not be negative")
    if max_patch_chars < 1:
        raise ValueError("max_patch_chars must be positive")

    base = workspace._require_snapshot(snapshot)
    current = workspace._scan_current(include_bytes=True)
    before = base.by_path()
    paths = sorted(set(before) | set(current), key=lambda item: item.value)

    stats: list[DiffStat] = []
    patch_parts: list[str] = []
    retained_chars = 0
    truncated = False
    for path in paths:
        before_file = before.get(path)
        current_file = current.get(path)
        if before_file is not None and current_file is not None:
            current_digest, current_size, current_bytes = current_file
            if before_file.sha256 == current_digest:
                continue
            kind = ChangeKind.MODIFIED
            before_bytes = workspace._read_blob(before_file.sha256, path)
            after_bytes = current_bytes
            before_size = before_file.size
            after_size = current_size
        elif before_file is not None:
            kind = ChangeKind.DELETED
            before_bytes = workspace._read_blob(before_file.sha256, path)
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

        remaining = max(0, max_patch_chars - retained_chars)
        patch, added, removed, patch_truncated = _bounded_file_patch(
            workspace,
            path,
            kind,
            before_bytes,
            after_bytes,
            context_lines,
            remaining,
        )
        if patch:
            patch_parts.append(patch)
            retained_chars += len(patch)
        truncated = truncated or patch_truncated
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


def bounded_snapshot_diff(
    workspace: _DiffWorkspace,
    baseline: WorkspaceSnapshot,
    current: WorkspaceSnapshot,
    *,
    context_lines: int,
    max_patch_chars: int,
) -> WorkspaceDiff:
    """Build the same bounded diff from two exact owned snapshots without rescanning source."""

    workspace._ensure_active()
    if context_lines < 0:
        raise ValueError("context_lines must not be negative")
    if max_patch_chars < 1:
        raise ValueError("max_patch_chars must be positive")

    base = workspace._require_snapshot(baseline)
    observed = workspace._require_snapshot(current)
    before = base.by_path()
    after = observed.by_path()
    paths = sorted(set(before) | set(after), key=lambda item: item.value)

    stats: list[DiffStat] = []
    patch_parts: list[str] = []
    retained_chars = 0
    truncated = False
    for path in paths:
        before_file = before.get(path)
        current_file = after.get(path)
        if before_file is not None and current_file is not None:
            if before_file.sha256 == current_file.sha256:
                continue
            kind = ChangeKind.MODIFIED
            before_bytes = workspace._read_blob(before_file.sha256, path)
            after_bytes = workspace._read_blob(current_file.sha256, path)
            before_size = before_file.size
            after_size = current_file.size
        elif before_file is not None:
            kind = ChangeKind.DELETED
            before_bytes = workspace._read_blob(before_file.sha256, path)
            after_bytes = b""
            before_size = before_file.size
            after_size = 0
        else:
            assert current_file is not None
            kind = ChangeKind.ADDED
            before_bytes = b""
            after_bytes = workspace._read_blob(current_file.sha256, path)
            before_size = 0
            after_size = current_file.size

        remaining = max(0, max_patch_chars - retained_chars)
        patch, added, removed, patch_truncated = _bounded_file_patch(
            workspace,
            path,
            kind,
            before_bytes,
            after_bytes,
            context_lines,
            remaining,
        )
        if patch:
            patch_parts.append(patch)
            retained_chars += len(patch)
        truncated = truncated or patch_truncated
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


def _bounded_file_patch(
    workspace: _DiffWorkspace,
    path: WorkspacePath,
    kind: ChangeKind,
    before: bytes,
    after: bytes,
    context_lines: int,
    max_chars: int,
) -> tuple[str, int, int, bool]:
    if kind is ChangeKind.ADDED:
        fromfile, tofile = "/dev/null", f"b/{path.value}"
    elif kind is ChangeKind.DELETED:
        fromfile, tofile = f"a/{path.value}", "/dev/null"
    else:
        fromfile, tofile = f"a/{path.value}", f"b/{path.value}"

    retained: list[str] = []
    retained_chars = 0
    truncated = False

    def retain(text: str) -> None:
        nonlocal retained_chars, truncated
        remaining = max_chars - retained_chars
        if remaining <= 0:
            if text:
                truncated = True
            return
        if len(text) > remaining:
            retained.append(text[:remaining])
            retained_chars += remaining
            truncated = True
            return
        retained.append(text)
        retained_chars += len(text)

    before_text = workspace._decode_text(before)
    after_text = workspace._decode_text(after)
    if before_text is None or after_text is None:
        retain(f"Binary files {fromfile} and {tofile} differ\n")
        return "".join(retained), 0, 0, truncated

    added = 0
    removed = 0
    saw_diff = False
    for index, line in enumerate(
        difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=fromfile,
            tofile=tofile,
            n=context_lines,
        )
    ):
        saw_diff = True
        if index >= 2:
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1

        has_line_ending = line.endswith(("\n", "\r"))
        retain(line if has_line_ending else line + "\n")
        if not has_line_ending and line.startswith(("+", "-", " ")):
            retain("\\ No newline at end of file\n")

    if not saw_diff:
        before_digest = hashlib.sha256(before).hexdigest()
        after_digest = hashlib.sha256(after).hexdigest()
        retain(
            f"--- {fromfile}\n"
            f"+++ {tofile}\n"
            f"Byte/state change ({kind.value}): "
            f"before_sha256={before_digest} after_sha256={after_digest}\n"
        )

    return "".join(retained), added, removed, truncated
