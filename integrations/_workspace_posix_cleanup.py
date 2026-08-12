from __future__ import annotations

import os
import stat
from pathlib import Path

from . import _workspace_atomic as atomic


def cleanup_owned_state_contents(
    state_root: Path,
    state_identity: atomic.RootIdentity,
    blob_identity: atomic.RootIdentity,
    marker_name: str,
    marker_value: str,
) -> None:
    """Delete only anchored owned contents; retain final POSIX directory inodes.

    POSIX has no unlinkat/rmdir equivalent that removes an already-open directory by identity.
    Retaining both the empty blob directory and its run-owned state parent avoids stat(name) ->
    rmdir(name) check/use races that could delete concurrently substituted caller directories.
    """
    state_fd = atomic._posix_open_root(state_root, state_identity)
    blob_fd: int | None = None
    try:
        try:
            blob_fd = os.open(
                "blobs",
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=state_fd,
            )
        except OSError as exc:
            raise atomic.AnchoredPathError("workspace blob directory is unavailable") from exc
        blob_info = os.fstat(blob_fd)
        if not stat.S_ISDIR(blob_info.st_mode) or atomic._identity(blob_info) != blob_identity:
            raise atomic.AnchoredPathError(
                "workspace blob directory identity changed before cleanup"
            )

        try:
            marker = atomic._read_marker_fd(state_fd, marker_name).decode("ascii")
        except UnicodeError as exc:
            raise atomic.AnchoredPathError("workspace ownership marker is not ASCII") from exc
        if marker != marker_value:
            raise atomic.AnchoredPathError("workspace ownership marker does not match")

        state_names = {entry.name for entry in os.scandir(state_fd)}
        if state_names != {marker_name, "blobs"}:
            raise atomic.AnchoredPathError("workspace state contains unexpected entries")

        for entry in os.scandir(blob_fd):
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                raise atomic.AnchoredPathError(
                    "workspace blob store contains an unexpected directory"
                )
            os.unlink(entry.name, dir_fd=blob_fd)

        current_blob = os.stat("blobs", dir_fd=state_fd, follow_symlinks=False)
        if atomic._identity(current_blob) != blob_identity:
            raise atomic.AnchoredPathError("workspace blob directory moved during cleanup")
        if os.listdir(blob_fd):
            raise atomic.AnchoredPathError("workspace blob directory is not empty after cleanup")

        os.unlink(marker_name, dir_fd=state_fd)
        if set(os.listdir(state_fd)) != {"blobs"}:
            raise atomic.AnchoredPathError("workspace state has unexpected entries after cleanup")
    finally:
        if blob_fd is not None:
            os.close(blob_fd)
        os.close(state_fd)
