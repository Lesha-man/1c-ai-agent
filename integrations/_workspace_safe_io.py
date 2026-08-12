from __future__ import annotations

import errno
import hashlib
import os
import stat
import sys
import uuid
from pathlib import Path
from typing import Any

from . import _workspace_atomic as atomic

_IS_LINUX = sys.platform.startswith("linux")


def read_source_anchored(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> bytes:
    if not parts:
        raise atomic.AnchoredPathError("anchored read requires a relative file path")
    if os.name == "nt":
        return _win_read_source(root, expected_identity, parts)
    return _linux_read_source(root, expected_identity, parts)


def write_source_anchored(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    if not parts:
        raise atomic.AnchoredPathError("anchored write requires a relative file path")
    if os.name == "nt":
        _win_replace_source(root, expected_identity, parts, content)
        return
    _linux_write_source(root, expected_identity, parts, content)


def read_blob_anchored(
    blob_root: Path,
    expected_identity: atomic.RootIdentity,
    digest: str,
) -> bytes:
    if os.name == "nt":
        return _win_read_blob(blob_root, expected_identity, digest)
    root_fd = atomic._posix_open_root(blob_root, expected_identity)
    try:
        return _read_blob_from_fd(root_fd, digest)
    finally:
        os.close(root_fd)


def store_blob_anchored(
    blob_root: Path,
    expected_identity: atomic.RootIdentity,
    digest: str,
    content: bytes,
) -> None:
    if hashlib.sha256(content).hexdigest() != digest:
        raise atomic.AnchoredPathError("snapshot blob content does not match its digest")
    if os.name == "nt":
        _win_store_blob(blob_root, expected_identity, digest, content)
        return

    root_fd = atomic._posix_open_root(blob_root, expected_identity)
    try:
        try:
            fd = os.open(
                digest,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=root_fd,
            )
        except FileExistsError:
            existing = _read_blob_from_fd(root_fd, digest)
            if hashlib.sha256(existing).hexdigest() != digest:
                raise atomic.AnchoredPathError("existing snapshot blob is corrupt")
            return

        try:
            _require_single_link_regular(os.fstat(fd), "new snapshot blob")
            _write_all(fd, content)
            os.fsync(fd)
        except Exception:
            try:
                os.unlink(digest, dir_fd=root_fd)
            except OSError:
                pass
            raise
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _linux_root_fd(root: Path, expected_identity: atomic.RootIdentity) -> int:
    if not _IS_LINUX:
        raise atomic.AnchoredPathError(
            "safe POSIX source I/O requires Linux openat2; fallback is fail-closed"
        )
    return atomic._posix_open_root(root, expected_identity)


def _linux_open_beneath(
    root_fd: int,
    parts: tuple[str, ...],
    flags: int,
    mode: int = 0,
) -> int:
    try:
        return atomic._linux_open_beneath(root_fd, "/".join(parts), flags, mode)
    except OSError as exc:
        if exc.errno == errno.ENOSYS:
            raise atomic.AnchoredPathError(
                "Linux openat2 is unavailable; unsafe fallback is disabled"
            ) from exc
        if exc.errno in {errno.EXDEV, errno.ELOOP, errno.EAGAIN}:
            raise atomic.AnchoredPathError(
                "source path changed or escaped during anchored I/O"
            ) from exc
        raise


def _linux_read_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> bytes:
    root_fd = _linux_root_fd(root, expected_identity)
    try:
        fd = _linux_open_beneath(
            root_fd,
            parts,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        try:
            _require_single_link_regular(os.fstat(fd), "workspace read target")
            return _read_all(fd)
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _linux_write_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    root_fd = _linux_root_fd(root, expected_identity)
    base_flags = os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        try:
            fd = _linux_open_beneath(root_fd, parts, base_flags)
        except FileNotFoundError:
            fd = _linux_open_beneath(
                root_fd,
                parts,
                base_flags | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        try:
            _require_single_link_regular(os.fstat(fd), "workspace write target")
            os.ftruncate(fd, 0)
            _write_all(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _require_single_link_regular(info: os.stat_result, label: str) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise atomic.AnchoredPathError(f"{label} is not a regular file")
    if int(info.st_nlink) != 1:
        raise atomic.AnchoredPathError(f"{label} has multiple hard links")


def _read_all(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _write_all(fd: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        written = os.write(fd, view[: 1024 * 1024])
        if written <= 0:
            raise OSError("anchored file write made no progress")
        view = view[written:]


def _win_read_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> bytes:
    import msvcrt

    with atomic._windows_open_parent(
        root,
        expected_identity,
        parts[:-1],
        create_missing=False,
    ) as (api, parent):
        handle = _win_open_read_handle(api, parent, parts[-1])
        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, "workspace read target")
        fd = msvcrt.open_osfhandle(int(handle.value), os.O_RDONLY)
        try:
            return _read_all(fd)
        finally:
            os.close(fd)


def _win_replace_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    import msvcrt

    with atomic._windows_open_parent(
        root,
        expected_identity,
        parts[:-1],
        create_missing=True,
    ) as (api, parent):
        handle = None
        temp_name = ""
        for _ in range(16):
            temp_name = f".onec-agent-write-{uuid.uuid4().hex}"
            try:
                handle = atomic._win_open_relative(
                    api,
                    parent,
                    temp_name,
                    desired=(
                        atomic._FILE_WRITE_DATA
                        | atomic._FILE_READ_ATTRIBUTES
                        | atomic._DELETE
                        | atomic._SYNCHRONIZE
                    ),
                    disposition=2,
                    options=(
                        atomic._FILE_NON_DIRECTORY_FILE
                        | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                        | atomic._FILE_OPEN_REPARSE_POINT
                    ),
                )
            except OSError as exc:
                if getattr(exc, "winerror", None) in {80, 183}:
                    continue
                raise
            break
        if handle is None:
            raise OSError("could not allocate an anchored temporary file")

        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, "temporary workspace write file")
        fd = msvcrt.open_osfhandle(int(handle.value), os.O_WRONLY)
        wrote = False
        try:
            _write_all(fd, content)
            os.fsync(fd)
            wrote = True
        finally:
            if not wrote:
                try:
                    atomic._win_mark_delete(
                        api,
                        api.wintypes.HANDLE(msvcrt.get_osfhandle(fd)),
                    )
                except OSError:
                    pass
            os.close(fd)
        if not wrote:
            return

        try:
            _win_rename_relative(api, parent, temp_name, parts[-1])
        except OSError:
            try:
                atomic._win_delete_relative(api, parent, temp_name)
            except OSError:
                pass
            raise


def _win_rename_relative(api: Any, parent: Any, source_name: str, target_name: str) -> None:
    handle = atomic._win_open_relative(
        api,
        parent,
        source_name,
        desired=atomic._DELETE | atomic._FILE_READ_ATTRIBUTES | atomic._SYNCHRONIZE,
        disposition=atomic._FILE_OPEN,
        options=(
            atomic._FILE_NON_DIRECTORY_FILE
            | atomic._FILE_SYNCHRONOUS_IO_NONALERT
            | atomic._FILE_OPEN_REPARSE_POINT
        ),
    )
    try:
        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, "temporary workspace write file")
        encoded_name = target_name.encode("utf-16-le")
        pointer_size = api.ctypes.sizeof(api.wintypes.HANDLE)
        root_offset = pointer_size
        length_offset = root_offset + pointer_size
        name_offset = length_offset + api.ctypes.sizeof(api.wintypes.ULONG)
        rename_info = api.ctypes.create_string_buffer(name_offset + len(encoded_name))
        api.ctypes.c_ubyte.from_buffer(rename_info, 0).value = 1
        root_slot = api.wintypes.HANDLE.from_buffer(rename_info, root_offset)
        root_slot.value = parent.value
        api.wintypes.ULONG.from_buffer(rename_info, length_offset).value = len(encoded_name)
        api.ctypes.memmove(
            api.ctypes.addressof(rename_info) + name_offset,
            encoded_name,
            len(encoded_name),
        )

        ntdll = api.ctypes.WinDLL("ntdll", use_last_error=True)
        nt_set_information_file = ntdll.NtSetInformationFile
        nt_set_information_file.restype = api.wintypes.LONG
        io_status = api.IO_STATUS_BLOCK()
        status = int(
            nt_set_information_file(
                handle,
                api.ctypes.byref(io_status),
                api.ctypes.byref(rename_info),
                api.ctypes.sizeof(rename_info),
                10,
            )
        )
        if status < 0:
            raise atomic._win_error(api, status)
    finally:
        api.CloseHandle(handle)


def _win_open_read_handle(api: Any, parent: Any, name: str) -> Any:
    return atomic._win_open_relative(
        api,
        parent,
        name,
        desired=0x0001 | atomic._FILE_READ_ATTRIBUTES | atomic._SYNCHRONIZE,
        disposition=atomic._FILE_OPEN,
        options=(
            atomic._FILE_NON_DIRECTORY_FILE
            | atomic._FILE_SYNCHRONOUS_IO_NONALERT
            | atomic._FILE_OPEN_REPARSE_POINT
        ),
    )


def _win_require_single_link_regular(info: Any, label: str) -> None:
    attributes = int(info.dwFileAttributes)
    if (
        attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
        or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise atomic.AnchoredPathError(f"{label} is not a regular non-reparse file")
    if int(info.nNumberOfLinks) != 1:
        raise atomic.AnchoredPathError(f"{label} has multiple hard links")


def _win_open_blob_root(
    blob_root: Path,
    expected_identity: atomic.RootIdentity,
    *,
    writable: bool,
) -> tuple[Any, Any]:
    api = atomic._win_api()
    handle = atomic._win_open_root(api, blob_root, writable=writable)
    if atomic._win_identity(api, handle) != expected_identity:
        api.CloseHandle(handle)
        raise atomic.AnchoredPathError("snapshot blob directory identity changed")
    return api, handle


def _win_read_blob(
    blob_root: Path,
    expected_identity: atomic.RootIdentity,
    digest: str,
) -> bytes:
    import msvcrt

    api, root_handle = _win_open_blob_root(blob_root, expected_identity, writable=False)
    try:
        handle = _win_open_read_handle(api, root_handle, digest)
        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, "snapshot blob")
        fd = msvcrt.open_osfhandle(int(handle.value), os.O_RDONLY)
        try:
            return _read_all(fd)
        finally:
            os.close(fd)
    finally:
        api.CloseHandle(root_handle)


def _win_store_blob(
    blob_root: Path,
    expected_identity: atomic.RootIdentity,
    digest: str,
    content: bytes,
) -> None:
    import msvcrt

    api, root_handle = _win_open_blob_root(blob_root, expected_identity, writable=True)
    try:
        try:
            handle = atomic._win_open_relative(
                api,
                root_handle,
                digest,
                desired=(
                    atomic._FILE_WRITE_DATA
                    | atomic._FILE_READ_ATTRIBUTES
                    | atomic._DELETE
                    | atomic._SYNCHRONIZE
                ),
                disposition=2,
                options=(
                    atomic._FILE_NON_DIRECTORY_FILE
                    | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                    | atomic._FILE_OPEN_REPARSE_POINT
                ),
            )
        except OSError as exc:
            if getattr(exc, "winerror", None) not in {80, 183}:
                raise
            existing = _win_read_blob(blob_root, expected_identity, digest)
            if hashlib.sha256(existing).hexdigest() != digest:
                raise atomic.AnchoredPathError("existing snapshot blob is corrupt")
            return

        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, "new snapshot blob")
        fd = msvcrt.open_osfhandle(int(handle.value), os.O_WRONLY)
        keep = False
        try:
            _write_all(fd, content)
            os.fsync(fd)
            keep = True
        finally:
            if not keep:
                try:
                    atomic._win_mark_delete(
                        api,
                        api.wintypes.HANDLE(msvcrt.get_osfhandle(fd)),
                    )
                except OSError:
                    pass
            os.close(fd)
    finally:
        api.CloseHandle(root_handle)


def _read_blob_from_fd(root_fd: int, digest: str) -> bytes:
    fd = os.open(
        digest,
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=root_fd,
    )
    try:
        _require_single_link_regular(os.fstat(fd), "snapshot blob")
        return _read_all(fd)
    finally:
        os.close(fd)
