from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Self

from . import _workspace_atomic as atomic


class StateInitializationIdentity(tuple[int, int]):
    """Blob path identity carrying the native identities established during bootstrap."""

    state_native_identity: atomic.RootIdentity
    blob_native_identity: atomic.RootIdentity

    def __new__(
        cls,
        path_blob_identity: atomic.RootIdentity,
        state_native_identity: atomic.RootIdentity,
        blob_native_identity: atomic.RootIdentity,
    ) -> Self:
        instance = super().__new__(cls, path_blob_identity)
        instance.state_native_identity = state_native_identity
        instance.blob_native_identity = blob_native_identity
        return instance


def initialize_owned_state(
    state_root: Path,
    expected_path_identity: atomic.RootIdentity,
    marker_name: str,
    marker_value: str,
) -> StateInitializationIdentity:
    """Initialize state through the recorded directory and preserve path/native identities."""
    marker_bytes = marker_value.encode("ascii")
    if os.name == "nt":
        return _win_initialize_owned_state(
            state_root,
            expected_path_identity,
            marker_name,
            marker_bytes,
        )
    return _posix_initialize_owned_state(
        state_root,
        expected_path_identity,
        marker_name,
        marker_bytes,
    )


def _write_all(fd: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("workspace-state initialization write made no progress")
        view = view[written:]


def _posix_initialize_owned_state(
    state_root: Path,
    expected_path_identity: atomic.RootIdentity,
    marker_name: str,
    marker_bytes: bytes,
) -> StateInitializationIdentity:
    state_fd = atomic._posix_open_root(state_root, expected_path_identity)
    try:
        state_identity = atomic._identity(os.fstat(state_fd))
        marker_fd = os.open(
            marker_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=state_fd,
        )
        try:
            _write_all(marker_fd, marker_bytes)
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)

        os.mkdir("blobs", 0o700, dir_fd=state_fd)
        blob_fd = os.open(
            "blobs",
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=state_fd,
        )
        try:
            info = os.fstat(blob_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise atomic.AnchoredPathError("snapshot blob store is not a real directory")
            blob_identity = atomic._identity(info)
        finally:
            os.close(blob_fd)
        os.fsync(state_fd)
        return StateInitializationIdentity(blob_identity, state_identity, blob_identity)
    finally:
        os.close(state_fd)


def _win_initialize_owned_state(
    state_root: Path,
    expected_path_identity: atomic.RootIdentity,
    marker_name: str,
    marker_bytes: bytes,
) -> StateInitializationIdentity:
    import msvcrt

    api = atomic._win_api()
    # writable=True intentionally denies delete sharing. Once this handle is open the state
    # pathname cannot be renamed or replaced until ownership bootstrap finishes.
    state_handle = atomic._win_open_root(api, state_root, writable=True)
    try:
        path_info = state_root.lstat()
        if atomic._identity(path_info) != expected_path_identity:
            raise atomic.AnchoredPathError(
                "workspace state path identity changed before ownership initialization"
            )
        state_identity = atomic._win_identity(api, state_handle)

        marker_handle = atomic._win_open_relative(
            api,
            state_handle,
            marker_name,
            desired=(atomic._FILE_WRITE_DATA | atomic._FILE_READ_ATTRIBUTES | atomic._SYNCHRONIZE),
            disposition=2,
            options=(
                atomic._FILE_NON_DIRECTORY_FILE
                | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                | atomic._FILE_OPEN_REPARSE_POINT
            ),
        )
        try:
            open_osfhandle = getattr(msvcrt, "open_osfhandle")
            marker_fd = int(
                open_osfhandle(
                    int(marker_handle.value),
                    os.O_WRONLY | getattr(os, "O_BINARY", 0),
                )
            )
        except Exception:
            api.CloseHandle(marker_handle)
            raise
        try:
            _write_all(marker_fd, marker_bytes)
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)

        blob_handle = atomic._win_open_relative(
            api,
            state_handle,
            "blobs",
            desired=(
                atomic._FILE_LIST_DIRECTORY
                | atomic._FILE_ADD_FILE
                | atomic._FILE_ADD_SUBDIRECTORY
                | atomic._FILE_TRAVERSE
                | atomic._FILE_READ_ATTRIBUTES
                | atomic._DELETE
                | atomic._SYNCHRONIZE
            ),
            disposition=2,
            options=(
                atomic._FILE_DIRECTORY_FILE
                | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                | atomic._FILE_OPEN_REPARSE_POINT
            ),
        )
        try:
            info = atomic._win_info(api, blob_handle)
            attributes = int(info.dwFileAttributes)
            if (
                not attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
                or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise atomic.AnchoredPathError("snapshot blob store is not a real directory")
            blob_identity = atomic._win_identity(api, blob_handle)
            # blob_handle also denies delete sharing, so this lstat is stable and gives the
            # same identity representation used by the base path-validation code.
            blob_path_info = (state_root / "blobs").lstat()
            path_blob_identity = atomic._identity(blob_path_info)
        finally:
            api.CloseHandle(blob_handle)
        return StateInitializationIdentity(
            path_blob_identity,
            state_identity,
            blob_identity,
        )
    finally:
        api.CloseHandle(state_handle)
