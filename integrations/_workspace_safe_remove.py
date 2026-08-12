from __future__ import annotations

import os
import sys
from pathlib import Path

from . import _workspace_atomic as atomic
from ._workspace_linux_remove import remove_linux_empty_tree, remove_linux_file


def remove_file_anchored(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> None:
    if not parts:
        raise atomic.AnchoredPathError("anchored delete requires a relative file path")
    if os.name == "nt":
        atomic.delete_anchored(root, expected_identity, parts)
        return
    if len(parts) == 1:
        atomic.delete_anchored(root, expected_identity, parts)
        return
    if sys.platform.startswith("linux"):
        remove_linux_file(root, expected_identity, parts)
        return
    raise atomic.AnchoredPathError(
        "nested POSIX deletion requires Linux Landlock or Windows handle confinement"
    )


def remove_empty_tree_anchored(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> None:
    if not parts:
        raise atomic.AnchoredPathError("empty-tree removal requires a relative directory path")
    if os.name == "nt":
        _win_remove_empty_tree(root, expected_identity, parts)
        return
    if sys.platform.startswith("linux"):
        remove_linux_empty_tree(root, expected_identity, parts)
        return
    raise atomic.AnchoredPathError(
        "safe empty-tree removal requires Linux Landlock or Windows handle confinement"
    )


def _win_remove_empty_directory(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> None:
    with atomic._windows_open_parent(
        root,
        expected_identity,
        parts[:-1],
        create_missing=False,
    ) as (api, parent):
        handle = atomic._win_open_relative(
            api,
            parent,
            parts[-1],
            desired=(
                atomic._FILE_LIST_DIRECTORY
                | atomic._FILE_READ_ATTRIBUTES
                | atomic._DELETE
                | atomic._SYNCHRONIZE
            ),
            disposition=atomic._FILE_OPEN,
            options=(
                atomic._FILE_DIRECTORY_FILE
                | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                | atomic._FILE_OPEN_REPARSE_POINT
            ),
        )
        try:
            attributes = int(atomic._win_info(api, handle).dwFileAttributes)
            if (
                not attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
                or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise atomic.AnchoredPathError(
                    "workspace shape-conflict target is not a safe directory"
                )
            atomic._win_mark_delete(api, handle)
        finally:
            api.CloseHandle(handle)


def _win_remove_empty_tree(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> None:
    candidate = root.joinpath(*parts)
    directories: list[tuple[str, ...]] = []
    for directory, dir_names, file_names in os.walk(
        candidate,
        topdown=False,
        followlinks=False,
    ):
        if file_names:
            raise atomic.AnchoredPathError(
                "workspace shape-conflict tree still contains files during directory cleanup"
            )
        directory_path = Path(directory)
        try:
            relative = directory_path.relative_to(root)
        except ValueError as exc:
            raise atomic.AnchoredPathError(
                "workspace shape-conflict traversal escaped the root"
            ) from exc
        directories.append(relative.parts)
        # Names are intentionally not mutated through these path objects. Each actual removal
        # below re-opens the current relative directory through held root/parent handles.
        del dir_names

    if not directories:
        raise atomic.AnchoredPathError("workspace shape-conflict directory disappeared")
    for relative_parts in directories:
        _win_remove_empty_directory(root, expected_identity, relative_parts)
