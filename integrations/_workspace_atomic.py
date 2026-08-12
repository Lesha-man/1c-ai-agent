from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast


class AnchoredPathError(OSError):
    """A filesystem path stopped referring to a safe workspace object."""


RootIdentity = tuple[int, int]

_FILE_OPEN = 1
_FILE_OPEN_IF = 3
_FILE_DIRECTORY_FILE = 0x00000001
_FILE_NON_DIRECTORY_FILE = 0x00000040
_FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
_FILE_OPEN_REPARSE_POINT = 0x00200000
_DELETE = 0x00010000
_SYNCHRONIZE = 0x00100000
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_WRITE_DATA = 0x0002
_FILE_LIST_DIRECTORY = 0x0001
_FILE_ADD_FILE = 0x0002
_FILE_ADD_SUBDIRECTORY = 0x0004
_FILE_TRAVERSE = 0x0020
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def capture_root_identity(root: Path) -> RootIdentity:
    if os.name != "nt":
        info = root.lstat()
        return int(info.st_dev), int(info.st_ino)
    api = _win_api()
    handle = _win_open_root(api, root, writable=False)
    try:
        return _win_identity(api, handle)
    finally:
        api.CloseHandle(handle)


def write_anchored(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    if not parts:
        raise AnchoredPathError("anchored write requires a relative file path")
    if os.name == "nt":
        _win_write(root, expected_identity, parts, content)
    else:
        _posix_write(root, expected_identity, parts, content)


def delete_anchored(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
) -> bool:
    if not parts:
        raise AnchoredPathError("anchored delete requires a relative file path")
    if os.name == "nt":
        return _win_delete(root, expected_identity, parts)
    return _posix_delete(root, expected_identity, parts)


def cleanup_owned_state(
    state_root: Path,
    state_identity: RootIdentity,
    blob_identity: RootIdentity,
    marker_name: str,
    marker_value: str,
) -> None:
    if os.name == "nt":
        _win_cleanup_owned_state(
            state_root,
            state_identity,
            blob_identity,
            marker_name,
            marker_value,
        )
    else:
        _posix_cleanup_owned_state(
            state_root,
            state_identity,
            blob_identity,
            marker_name,
            marker_value,
        )


def _identity(info: os.stat_result) -> RootIdentity:
    return int(info.st_dev), int(info.st_ino)


def _posix_open_root(root: Path, expected_identity: RootIdentity) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(root, flags)
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or _identity(info) != expected_identity:
        os.close(fd)
        raise AnchoredPathError("workspace root identity changed before filesystem mutation")
    return fd


def _posix_ensure_parents(root_fd: int, parts: tuple[str, ...]) -> None:
    directory = getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    current = os.dup(root_fd)
    try:
        for part in parts:
            try:
                child = os.open(part, os.O_RDONLY | directory | nofollow, dir_fd=current)
            except FileNotFoundError:
                os.mkdir(part, 0o755, dir_fd=current)
                child = os.open(part, os.O_RDONLY | directory | nofollow, dir_fd=current)
            info = os.fstat(child)
            if not stat.S_ISDIR(info.st_mode):
                os.close(child)
                raise AnchoredPathError(f"unsafe workspace parent component: {part}")
            os.close(current)
            current = child
    finally:
        os.close(current)


def _linux_open_beneath(
    root_fd: int,
    relative_path: str,
    flags: int,
    mode: int = 0,
) -> int:
    import ctypes

    class OpenHow(ctypes.Structure):
        _fields_ = [
            ("flags", ctypes.c_uint64),
            ("mode", ctypes.c_uint64),
            ("resolve", ctypes.c_uint64),
        ]

    libc = ctypes.CDLL(None, use_errno=True)
    syscall = libc.syscall
    syscall.restype = ctypes.c_long
    how = OpenHow(
        flags=flags,
        mode=mode,
        resolve=0x08 | 0x04 | 0x02,  # BENEATH | NO_SYMLINKS | NO_MAGICLINKS
    )
    result = int(
        syscall(
            437,
            root_fd,
            relative_path.encode("utf-8"),
            ctypes.byref(how),
            ctypes.sizeof(how),
        )
    )
    if result < 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), relative_path)
    return result


def _posix_open_target(root_fd: int, parts: tuple[str, ...], *, create: bool) -> int:
    relative = "/".join(parts)
    flags = (
        os.O_WRONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | os.O_TRUNC
    )
    if create:
        flags |= os.O_CREAT
    if sys.platform.startswith("linux"):
        try:
            return _linux_open_beneath(root_fd, relative, flags, 0o600 if create else 0)
        except OSError as exc:
            if exc.errno != errno.ENOSYS:
                raise
    parent_fd = _posix_open_parent(root_fd, parts[:-1])
    try:
        return os.open(
            parts[-1],
            flags | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
    finally:
        os.close(parent_fd)


def _posix_open_parent(root_fd: int, parts: tuple[str, ...]) -> int:
    if not parts:
        return os.dup(root_fd)
    relative = "/".join(parts)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
    )
    if sys.platform.startswith("linux"):
        try:
            return _linux_open_beneath(root_fd, relative, flags)
        except OSError as exc:
            if exc.errno != errno.ENOSYS:
                raise
    directory = getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    current = os.dup(root_fd)
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | directory | nofollow, dir_fd=current)
            os.close(current)
            current = child
        return current
    except Exception:
        os.close(current)
        raise


def _posix_write(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    root_fd = _posix_open_root(root, expected_identity)
    try:
        _posix_ensure_parents(root_fd, parts[:-1])
        try:
            fd = _posix_open_target(root_fd, parts, create=True)
        except OSError as exc:
            if exc.errno in {errno.EXDEV, errno.ELOOP, errno.EAGAIN}:
                raise AnchoredPathError(
                    "workspace path changed or escaped during anchored write"
                ) from exc
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise AnchoredPathError("workspace write target is not a regular file")
            view = memoryview(content)
            while view:
                written = os.write(fd, view[: 1024 * 1024])
                if written <= 0:
                    raise OSError("anchored workspace write made no progress")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _posix_delete(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
) -> bool:
    root_fd = _posix_open_root(root, expected_identity)
    try:
        try:
            parent_fd = _posix_open_parent(root_fd, parts[:-1])
        except FileNotFoundError:
            return False
        try:
            try:
                info = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(info.st_mode):
                raise AnchoredPathError("workspace delete target is not a regular file")
            if parts[:-1] and sys.platform.startswith("linux"):
                check_fd = _posix_open_parent(root_fd, parts[:-1])
                try:
                    if _identity(os.fstat(check_fd)) != _identity(os.fstat(parent_fd)):
                        raise AnchoredPathError("workspace parent moved before anchored deletion")
                finally:
                    os.close(check_fd)
            os.unlink(parts[-1], dir_fd=parent_fd)
            return True
        finally:
            os.close(parent_fd)
    finally:
        os.close(root_fd)


def _read_marker_fd(parent_fd: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AnchoredPathError("workspace ownership marker is not a regular file")
        data = os.read(fd, 4097)
        if len(data) > 4096:
            raise AnchoredPathError("workspace ownership marker is unexpectedly large")
        return data
    finally:
        os.close(fd)


def _posix_cleanup_owned_state(
    state_root: Path,
    state_identity: RootIdentity,
    blob_identity: RootIdentity,
    marker_name: str,
    marker_value: str,
) -> None:
    state_fd = _posix_open_root(state_root, state_identity)
    blob_fd: int | None = None
    try:
        try:
            blob_fd = os.open(
                "blobs",
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=state_fd,
            )
        except OSError as exc:
            raise AnchoredPathError("workspace blob directory is unavailable") from exc
        blob_info = os.fstat(blob_fd)
        if not stat.S_ISDIR(blob_info.st_mode) or _identity(blob_info) != blob_identity:
            raise AnchoredPathError("workspace blob directory identity changed before cleanup")
        try:
            marker = _read_marker_fd(state_fd, marker_name).decode("ascii")
        except UnicodeError as exc:
            raise AnchoredPathError("workspace ownership marker is not ASCII") from exc
        if marker != marker_value:
            raise AnchoredPathError("workspace ownership marker does not match")

        state_names = {entry.name for entry in os.scandir(state_fd)}
        if state_names != {marker_name, "blobs"}:
            raise AnchoredPathError("workspace state contains unexpected entries")

        for entry in os.scandir(blob_fd):
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                raise AnchoredPathError("workspace blob store contains an unexpected directory")
            os.unlink(entry.name, dir_fd=blob_fd)

        current_blob = os.stat("blobs", dir_fd=state_fd, follow_symlinks=False)
        if _identity(current_blob) != blob_identity:
            raise AnchoredPathError("workspace blob directory moved during cleanup")
        os.rmdir("blobs", dir_fd=state_fd)
        os.close(blob_fd)
        blob_fd = None
        os.unlink(marker_name, dir_fd=state_fd)

        parent_fd = os.open(
            state_root.parent,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            current_state = os.stat(
                state_root.name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
            if _identity(current_state) != state_identity:
                raise AnchoredPathError("workspace state directory moved during cleanup")
            os.rmdir(state_root.name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        if blob_fd is not None:
            os.close(blob_fd)
        os.close(state_fd)


def _win_api() -> Any:
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    class OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.POINTER(UNICODE_STRING)),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", wintypes.LPVOID),
            ("SecurityQualityOfService", wintypes.LPVOID),
        ]

    class IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BYTE)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    CreateFileW = kernel32.CreateFileW
    CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    CreateFileW.restype = wintypes.HANDLE

    CloseHandle = kernel32.CloseHandle
    CloseHandle.argtypes = [wintypes.HANDLE]
    CloseHandle.restype = wintypes.BOOL

    GetFileInformationByHandle = kernel32.GetFileInformationByHandle
    GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(BY_HANDLE_FILE_INFORMATION),
    ]
    GetFileInformationByHandle.restype = wintypes.BOOL

    SetFileInformationByHandle = kernel32.SetFileInformationByHandle
    SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    SetFileInformationByHandle.restype = wintypes.BOOL

    NtCreateFile = ntdll.NtCreateFile
    NtCreateFile.restype = wintypes.LONG
    RtlNtStatusToDosError = ntdll.RtlNtStatusToDosError
    RtlNtStatusToDosError.restype = wintypes.ULONG

    return SimpleNamespace(
        ctypes=ctypes,
        wintypes=wintypes,
        UNICODE_STRING=UNICODE_STRING,
        OBJECT_ATTRIBUTES=OBJECT_ATTRIBUTES,
        IO_STATUS_BLOCK=IO_STATUS_BLOCK,
        BY_HANDLE_FILE_INFORMATION=BY_HANDLE_FILE_INFORMATION,
        FILE_DISPOSITION_INFO=FILE_DISPOSITION_INFO,
        CreateFileW=CreateFileW,
        CloseHandle=CloseHandle,
        GetFileInformationByHandle=GetFileInformationByHandle,
        SetFileInformationByHandle=SetFileInformationByHandle,
        NtCreateFile=NtCreateFile,
        RtlNtStatusToDosError=RtlNtStatusToDosError,
    )


def _win_error(api: Any, status: int) -> OSError:
    code = int(api.RtlNtStatusToDosError(status))
    return cast(OSError, api.ctypes.WinError(code))


def _win_info(api: Any, handle: Any) -> Any:
    info = api.BY_HANDLE_FILE_INFORMATION()
    if not api.GetFileInformationByHandle(handle, api.ctypes.byref(info)):
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    return info


def _win_identity(api: Any, handle: Any) -> RootIdentity:
    info = _win_info(api, handle)
    index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    return int(info.dwVolumeSerialNumber), index


def _win_open_root(api: Any, root: Path, *, writable: bool) -> Any:
    desired = _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE
    if writable:
        desired |= _FILE_ADD_FILE | _FILE_ADD_SUBDIRECTORY | _DELETE
    share = 0x0001 | 0x0002 | (0 if writable else 0x0004)
    handle = api.CreateFileW(
        str(root),
        desired,
        share,
        None,
        3,
        0x02000000 | _FILE_OPEN_REPARSE_POINT,
        None,
    )
    if handle == api.ctypes.c_void_p(-1).value:
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    attributes = int(_win_info(api, handle).dwFileAttributes)
    if (
        not attributes & _FILE_ATTRIBUTE_DIRECTORY
        or attributes & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        api.CloseHandle(handle)
        raise AnchoredPathError(f"workspace root is not a real directory: {root}")
    return handle


def _win_open_relative(
    api: Any,
    parent: Any,
    name: str,
    *,
    desired: int,
    disposition: int,
    options: int,
) -> Any:
    name_buffer = api.ctypes.create_unicode_buffer(name)
    byte_length = len(name.encode("utf-16-le"))
    unicode_name = api.UNICODE_STRING(
        Length=byte_length,
        MaximumLength=byte_length + 2,
        Buffer=api.ctypes.cast(name_buffer, api.wintypes.LPWSTR),
    )
    attributes = api.OBJECT_ATTRIBUTES(
        Length=api.ctypes.sizeof(api.OBJECT_ATTRIBUTES),
        RootDirectory=parent,
        ObjectName=api.ctypes.pointer(unicode_name),
        Attributes=0x40,
        SecurityDescriptor=None,
        SecurityQualityOfService=None,
    )
    io_status = api.IO_STATUS_BLOCK()
    handle = api.wintypes.HANDLE()
    status = int(
        api.NtCreateFile(
            api.ctypes.byref(handle),
            desired,
            api.ctypes.byref(attributes),
            api.ctypes.byref(io_status),
            None,
            0,
            0x0001 | 0x0002,
            disposition,
            options,
            None,
            0,
        )
    )
    if status < 0:
        raise _win_error(api, status)
    return handle


@contextmanager
def _windows_open_parent(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
    *,
    create_missing: bool = True,
) -> Iterator[tuple[Any, Any]]:
    api = _win_api()
    root_handle = _win_open_root(api, root, writable=True)
    opened = [root_handle]
    try:
        if _win_identity(api, root_handle) != expected_identity:
            raise AnchoredPathError("workspace root identity changed before anchored mutation")
        current = root_handle
        desired = (
            _FILE_LIST_DIRECTORY
            | _FILE_ADD_FILE
            | _FILE_ADD_SUBDIRECTORY
            | _FILE_TRAVERSE
            | _FILE_READ_ATTRIBUTES
            | _DELETE
            | _SYNCHRONIZE
        )
        options = (
            _FILE_DIRECTORY_FILE
            | _FILE_SYNCHRONOUS_IO_NONALERT
            | _FILE_OPEN_REPARSE_POINT
        )
        disposition = _FILE_OPEN_IF if create_missing else _FILE_OPEN
        for part in parts:
            child = _win_open_relative(
                api,
                current,
                part,
                desired=desired,
                disposition=disposition,
                options=options,
            )
            attributes = int(_win_info(api, child).dwFileAttributes)
            if (
                not attributes & _FILE_ATTRIBUTE_DIRECTORY
                or attributes & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                api.CloseHandle(child)
                raise AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child)
            current = child
        yield api, current
    finally:
        for handle in reversed(opened):
            api.CloseHandle(handle)


def _win_open_target(api: Any, parent: Any, name: str, *, create: bool) -> Any:
    desired = _FILE_WRITE_DATA | _FILE_READ_ATTRIBUTES | _DELETE | _SYNCHRONIZE
    options = (
        _FILE_NON_DIRECTORY_FILE | _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_OPEN_REPARSE_POINT
    )
    return _win_open_relative(
        api,
        parent,
        name,
        desired=desired,
        disposition=_FILE_OPEN_IF if create else _FILE_OPEN,
        options=options,
    )


def _win_target_is_safe(api: Any, handle: Any) -> bool:
    attributes = int(_win_info(api, handle).dwFileAttributes)
    return not (
        attributes & _FILE_ATTRIBUTE_DIRECTORY or attributes & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _win_write(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    import msvcrt

    with _windows_open_parent(root, expected_identity, parts[:-1], create_missing=True) as (
        api,
        parent,
    ):
        handle = _win_open_target(api, parent, parts[-1], create=True)
        if not _win_target_is_safe(api, handle):
            api.CloseHandle(handle)
            raise AnchoredPathError("workspace write target is unsafe")
        fd = msvcrt.open_osfhandle(int(handle.value), os.O_WRONLY)
        try:
            os.ftruncate(fd, 0)
            view = memoryview(content)
            while view:
                written = os.write(fd, view[: 1024 * 1024])
                if written <= 0:
                    raise OSError("anchored workspace write made no progress")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)


def _win_mark_delete(api: Any, handle: Any) -> None:
    disposition = api.FILE_DISPOSITION_INFO(DeleteFile=1)
    if not api.SetFileInformationByHandle(
        handle,
        4,
        api.ctypes.byref(disposition),
        api.ctypes.sizeof(disposition),
    ):
        raise api.ctypes.WinError(api.ctypes.get_last_error())


def _win_delete_relative(api: Any, parent: Any, name: str) -> bool:
    try:
        handle = _win_open_target(api, parent, name, create=False)
    except OSError as exc:
        if getattr(exc, "winerror", None) in {2, 3}:
            return False
        raise
    try:
        if not _win_target_is_safe(api, handle):
            raise AnchoredPathError("workspace delete target is unsafe")
        _win_mark_delete(api, handle)
        return True
    finally:
        api.CloseHandle(handle)


def _win_delete(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
) -> bool:
    try:
        with _windows_open_parent(
            root,
            expected_identity,
            parts[:-1],
            create_missing=False,
        ) as (api, parent):
            return _win_delete_relative(api, parent, parts[-1])
    except OSError as exc:
        if getattr(exc, "winerror", None) in {2, 3}:
            return False
        raise


def _win_open_blob_dir(
    api: Any,
    state_handle: Any,
    expected_identity: RootIdentity,
) -> Any:
    desired = (
        _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES | _DELETE | _SYNCHRONIZE
    )
    handle = _win_open_relative(
        api,
        state_handle,
        "blobs",
        desired=desired,
        disposition=_FILE_OPEN,
        options=(
            _FILE_DIRECTORY_FILE
            | _FILE_SYNCHRONOUS_IO_NONALERT
            | _FILE_OPEN_REPARSE_POINT
        ),
    )
    attributes = int(_win_info(api, handle).dwFileAttributes)
    if (
        not attributes & _FILE_ATTRIBUTE_DIRECTORY
        or attributes & _FILE_ATTRIBUTE_REPARSE_POINT
        or _win_identity(api, handle) != expected_identity
    ):
        api.CloseHandle(handle)
        raise AnchoredPathError("workspace blob directory identity changed before cleanup")
    return handle


def _win_cleanup_owned_state(
    state_root: Path,
    state_identity: RootIdentity,
    blob_identity: RootIdentity,
    marker_name: str,
    marker_value: str,
) -> None:
    api = _win_api()
    state_handle = _win_open_root(api, state_root, writable=True)
    blob_handle = None
    delete_state = False
    delete_blob = False
    try:
        if _win_identity(api, state_handle) != state_identity:
            raise AnchoredPathError("workspace state directory identity changed before cleanup")
        blob_handle = _win_open_blob_dir(api, state_handle, blob_identity)

        marker_path = state_root / marker_name
        marker_info = marker_path.lstat()
        if (
            not stat.S_ISREG(marker_info.st_mode)
            or getattr(marker_info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise AnchoredPathError("workspace ownership marker is unsafe")
        try:
            marker = marker_path.read_text(encoding="ascii")
        except UnicodeError as exc:
            raise AnchoredPathError("workspace ownership marker is not ASCII") from exc
        if marker != marker_value:
            raise AnchoredPathError("workspace ownership marker does not match")

        state_names = {entry.name for entry in os.scandir(state_root)}
        if state_names != {marker_name, "blobs"}:
            raise AnchoredPathError("workspace state contains unexpected entries")

        for entry in os.scandir(state_root / "blobs"):
            if not _win_delete_relative(api, blob_handle, entry.name):
                raise AnchoredPathError("workspace blob disappeared during cleanup")
        _win_mark_delete(api, blob_handle)
        delete_blob = True
        api.CloseHandle(blob_handle)
        blob_handle = None
        if not _win_delete_relative(api, state_handle, marker_name):
            raise AnchoredPathError("workspace ownership marker disappeared during cleanup")
        _win_mark_delete(api, state_handle)
        delete_state = True
    finally:
        if blob_handle is not None:
            api.CloseHandle(blob_handle)
        api.CloseHandle(state_handle)
    if not delete_blob or not delete_state:
        raise AnchoredPathError("workspace cleanup did not delete the owned state")
