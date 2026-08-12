from __future__ import annotations

import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast


class AnchoredPathError(OSError):
    """The anchored path stopped referring to a safe workspace directory."""


RootIdentity = tuple[int, int]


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


def _posix_write(
    root: Path, expected_identity: RootIdentity, parts: tuple[str, ...], content: bytes
) -> None:
    directory = getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    opened: list[int] = []
    parent_fd: int | None = None
    temp_name: str | None = None
    try:
        current = os.open(root, os.O_RDONLY | directory | nofollow)
        opened.append(current)
        info = os.fstat(current)
        if (int(info.st_dev), int(info.st_ino)) != expected_identity:
            raise AnchoredPathError("workspace root identity changed before anchored write")

        for part in parts[:-1]:
            try:
                child = os.open(part, os.O_RDONLY | directory | nofollow, dir_fd=current)
            except FileNotFoundError:
                os.mkdir(part, dir_fd=current)
                child = os.open(part, os.O_RDONLY | directory | nofollow, dir_fd=current)
            if not stat.S_ISDIR(os.fstat(child).st_mode):
                os.close(child)
                raise AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child)
            current = child
        parent_fd = current

        target = parts[-1]
        try:
            target_info = os.stat(target, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            target_info = None
        if target_info is not None and not stat.S_ISREG(target_info.st_mode):
            raise AnchoredPathError(f"workspace write target is not a regular file: {target}")

        for _ in range(16):
            temp_name = f".onec-agent-write-{uuid.uuid4().hex}"
            try:
                fd = os.open(
                    temp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
                    0o600,
                    dir_fd=parent_fd,
                )
            except FileExistsError:
                continue
            break
        else:
            raise OSError("could not allocate an anchored temporary file")

        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        temp_name = None
    finally:
        if temp_name is not None and parent_fd is not None:
            try:
                os.unlink(temp_name, dir_fd=parent_fd)
            except OSError:
                pass
        for fd in reversed(opened):
            try:
                os.close(fd)
            except OSError:
                pass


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

    class FILE_RENAME_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", wintypes.BYTE),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.ULONG),
            ("FileName", wintypes.WCHAR * 1),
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
    NtSetInformationFile = ntdll.NtSetInformationFile
    NtSetInformationFile.restype = wintypes.LONG
    RtlNtStatusToDosError = ntdll.RtlNtStatusToDosError
    RtlNtStatusToDosError.restype = wintypes.ULONG

    return SimpleNamespace(
        ctypes=ctypes,
        wintypes=wintypes,
        UNICODE_STRING=UNICODE_STRING,
        OBJECT_ATTRIBUTES=OBJECT_ATTRIBUTES,
        IO_STATUS_BLOCK=IO_STATUS_BLOCK,
        BY_HANDLE_FILE_INFORMATION=BY_HANDLE_FILE_INFORMATION,
        FILE_RENAME_INFORMATION=FILE_RENAME_INFORMATION,
        FILE_DISPOSITION_INFO=FILE_DISPOSITION_INFO,
        CreateFileW=CreateFileW,
        CloseHandle=CloseHandle,
        GetFileInformationByHandle=GetFileInformationByHandle,
        SetFileInformationByHandle=SetFileInformationByHandle,
        NtCreateFile=NtCreateFile,
        NtSetInformationFile=NtSetInformationFile,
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
    desired = 0x0001 | 0x0020 | 0x0080 | 0x00100000
    if writable:
        desired |= 0x0002 | 0x0004
    share = 0x0001 | 0x0002 | (0 if writable else 0x0004)
    handle = api.CreateFileW(
        str(root),
        desired,
        share,
        None,
        3,
        0x02000000 | 0x00200000,
        None,
    )
    if handle == api.ctypes.c_void_p(-1).value:
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    try:
        attributes = int(_win_info(api, handle).dwFileAttributes)
    except Exception:
        api.CloseHandle(handle)
        raise
    if not attributes & 0x10 or attributes & 0x400:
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
    root: Path, expected_identity: RootIdentity, parts: tuple[str, ...]
) -> Iterator[tuple[Any, Any]]:
    api = _win_api()
    root_handle = _win_open_root(api, root, writable=True)
    opened = [root_handle]
    try:
        if _win_identity(api, root_handle) != expected_identity:
            raise AnchoredPathError("workspace root identity changed before anchored write")
        current = root_handle
        desired = 0x0001 | 0x0002 | 0x0004 | 0x0020 | 0x0080 | 0x00100000
        options = 0x00000001 | 0x00000020 | 0x00200000
        for part in parts:
            child = _win_open_relative(
                api,
                current,
                part,
                desired=desired,
                disposition=3,
                options=options,
            )
            try:
                attributes = int(_win_info(api, child).dwFileAttributes)
            except Exception:
                api.CloseHandle(child)
                raise
            if not attributes & 0x10 or attributes & 0x400:
                api.CloseHandle(child)
                raise AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child)
            current = child
        yield api, current
    finally:
        for handle in reversed(opened):
            api.CloseHandle(handle)


def _win_write(
    root: Path, expected_identity: RootIdentity, parts: tuple[str, ...], content: bytes
) -> None:
    import msvcrt

    with _windows_open_parent(root, expected_identity, parts[:-1]) as (api, parent):
        desired = 0x0002 | 0x0080 | 0x00010000 | 0x00100000
        options = 0x00000040 | 0x00000020 | 0x00200000
        temp_handle = None
        for _ in range(16):
            try:
                temp_handle = _win_open_relative(
                    api,
                    parent,
                    f".onec-agent-write-{uuid.uuid4().hex}",
                    desired=desired,
                    disposition=2,
                    options=options,
                )
            except OSError as exc:
                if getattr(exc, "winerror", None) in {80, 183}:
                    continue
                raise
            break
        if temp_handle is None:
            raise OSError("could not allocate an anchored temporary file")

        fd = msvcrt.open_osfhandle(int(temp_handle.value), os.O_WRONLY)
        renamed = False
        try:
            view = memoryview(content)
            while view:
                written = os.write(fd, view[: 1024 * 1024])
                if written <= 0:
                    raise OSError("anchored workspace write made no progress")
                view = view[written:]
            os.fsync(fd)
            native_handle = api.wintypes.HANDLE(msvcrt.get_osfhandle(fd))
            _win_rename(api, native_handle, parent, parts[-1])
            renamed = True
        finally:
            if not renamed:
                _win_mark_delete(api, api.wintypes.HANDLE(msvcrt.get_osfhandle(fd)))
            os.close(fd)


def _win_rename(api: Any, handle: Any, parent: Any, target: str) -> None:
    encoded = target.encode("utf-16-le")
    offset = api.FILE_RENAME_INFORMATION.FileName.offset
    size = offset + len(encoded)
    buffer = api.ctypes.create_string_buffer(size)
    info = api.ctypes.cast(
        buffer, api.ctypes.POINTER(api.FILE_RENAME_INFORMATION)
    ).contents
    info.ReplaceIfExists = 1
    info.RootDirectory = parent
    info.FileNameLength = len(encoded)
    api.ctypes.memmove(api.ctypes.addressof(buffer) + offset, encoded, len(encoded))
    io_status = api.IO_STATUS_BLOCK()
    status = int(
        api.NtSetInformationFile(
            handle,
            api.ctypes.byref(io_status),
            buffer,
            size,
            10,
        )
    )
    if status < 0:
        raise _win_error(api, status)


def _win_mark_delete(api: Any, handle: Any) -> None:
    disposition = api.FILE_DISPOSITION_INFO(DeleteFile=1)
    api.SetFileInformationByHandle(
        handle,
        4,
        api.ctypes.byref(disposition),
        api.ctypes.sizeof(disposition),
    )
