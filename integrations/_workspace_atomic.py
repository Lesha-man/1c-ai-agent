from __future__ import annotations

import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class AnchoredPathError(OSError):
    """The anchored path stopped referring to a safe workspace directory."""


RootIdentity = tuple[int, int]


def capture_root_identity(root: Path) -> RootIdentity | None:
    if os.name != "nt":
        return None
    api = _windows_api()
    handle = _windows_open_root(api, root, for_write=False)
    try:
        return _windows_identity(api, handle)
    finally:
        api.CloseHandle(handle)


def write_anchored(
    root: Path,
    expected_identity: RootIdentity | None,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    if not parts:
        raise AnchoredPathError("anchored write requires a relative file path")
    if os.name == "nt":
        if expected_identity is None:
            raise AnchoredPathError("Windows workspace root identity was not recorded")
        _windows_write_anchored(root, expected_identity, parts, content)
        return
    _posix_write_anchored(root, parts, content)


def _posix_write_anchored(root: Path, parts: tuple[str, ...], content: bytes) -> None:
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
    opened: list[int] = []
    temp_name: str | None = None
    parent_fd: int | None = None
    try:
        root_fd = os.open(root, os.O_RDONLY | directory_flag | nofollow_flag)
        opened.append(root_fd)
        current_fd = root_fd
        for part in parts[:-1]:
            try:
                child_fd = os.open(
                    part,
                    os.O_RDONLY | directory_flag | nofollow_flag,
                    dir_fd=current_fd,
                )
            except FileNotFoundError:
                os.mkdir(part, dir_fd=current_fd)
                child_fd = os.open(
                    part,
                    os.O_RDONLY | directory_flag | nofollow_flag,
                    dir_fd=current_fd,
                )
            info = os.fstat(child_fd)
            if not stat.S_ISDIR(info.st_mode):
                os.close(child_fd)
                raise AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child_fd)
            current_fd = child_fd
        parent_fd = current_fd
        target = parts[-1]
        try:
            target_info = os.stat(target, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            target_info = None
        if target_info is not None and not stat.S_ISREG(target_info.st_mode):
            raise AnchoredPathError(f"workspace write target is not a regular file: {target}")

        for _ in range(16):
            candidate = f".onec-agent-write-{uuid.uuid4().hex}"
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow_flag,
                    0o600,
                    dir_fd=parent_fd,
                )
            except FileExistsError:
                continue
            temp_name = candidate
            break
        else:
            raise OSError("could not allocate an anchored temporary file")

        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(
            temp_name,
            target,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        temp_name = None
    finally:
        if temp_name is not None and parent_fd is not None:
            try:
                os.unlink(temp_name, dir_fd=parent_fd)
            except OSError:
                pass
        for fd_to_close in reversed(opened):
            try:
                os.close(fd_to_close)
            except OSError:
                pass


def _windows_api() -> Any:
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

    class FILE_RENAME_INFO(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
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

    WriteFile = kernel32.WriteFile
    WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    WriteFile.restype = wintypes.BOOL

    FlushFileBuffers = kernel32.FlushFileBuffers
    FlushFileBuffers.argtypes = [wintypes.HANDLE]
    FlushFileBuffers.restype = wintypes.BOOL

    SetFileInformationByHandle = kernel32.SetFileInformationByHandle
    SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    SetFileInformationByHandle.restype = wintypes.BOOL

    NtCreateFile = ntdll.NtCreateFile
    NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.POINTER(OBJECT_ATTRIBUTES),
        ctypes.POINTER(IO_STATUS_BLOCK),
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    NtCreateFile.restype = wintypes.LONG

    RtlNtStatusToDosError = ntdll.RtlNtStatusToDosError
    RtlNtStatusToDosError.argtypes = [wintypes.LONG]
    RtlNtStatusToDosError.restype = wintypes.ULONG

    return SimpleNamespace(
        ctypes=ctypes,
        wintypes=wintypes,
        UNICODE_STRING=UNICODE_STRING,
        OBJECT_ATTRIBUTES=OBJECT_ATTRIBUTES,
        IO_STATUS_BLOCK=IO_STATUS_BLOCK,
        BY_HANDLE_FILE_INFORMATION=BY_HANDLE_FILE_INFORMATION,
        FILE_RENAME_INFO=FILE_RENAME_INFO,
        FILE_DISPOSITION_INFO=FILE_DISPOSITION_INFO,
        CreateFileW=CreateFileW,
        CloseHandle=CloseHandle,
        GetFileInformationByHandle=GetFileInformationByHandle,
        WriteFile=WriteFile,
        FlushFileBuffers=FlushFileBuffers,
        SetFileInformationByHandle=SetFileInformationByHandle,
        NtCreateFile=NtCreateFile,
        RtlNtStatusToDosError=RtlNtStatusToDosError,
    )


def _windows_open_root(api: Any, root: Path, *, for_write: bool) -> Any:
    FILE_LIST_DIRECTORY = 0x0001
    FILE_ADD_FILE = 0x0002
    FILE_ADD_SUBDIRECTORY = 0x0004
    FILE_TRAVERSE = 0x0020
    FILE_READ_ATTRIBUTES = 0x0080
    SYNCHRONIZE = 0x00100000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    desired = FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | SYNCHRONIZE
    if for_write:
        desired |= FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY
    share = FILE_SHARE_READ | FILE_SHARE_WRITE
    if not for_write:
        share |= FILE_SHARE_DELETE
    handle = api.CreateFileW(
        str(root),
        desired,
        share,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    invalid = api.ctypes.c_void_p(-1).value
    if handle == invalid:
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    info = _windows_info(api, handle)
    FILE_ATTRIBUTE_DIRECTORY = 0x10
    FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    if not (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) or (
        info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
    ):
        api.CloseHandle(handle)
        raise AnchoredPathError(f"workspace root is not a real directory: {root}")
    return handle


def _windows_info(api: Any, handle: Any) -> Any:
    info = api.BY_HANDLE_FILE_INFORMATION()
    if not api.GetFileInformationByHandle(handle, api.ctypes.byref(info)):
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    return info


def _windows_identity(api: Any, handle: Any) -> RootIdentity:
    info = _windows_info(api, handle)
    file_index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    return int(info.dwVolumeSerialNumber), file_index


def _windows_nt_error(api: Any, status: int, name: str) -> OSError:
    code = int(api.RtlNtStatusToDosError(status))
    error = api.ctypes.WinError(code)
    error.filename = name
    return error


def _windows_open_relative(
    api: Any,
    parent: Any,
    name: str,
    *,
    desired_access: int,
    disposition: int,
    options: int,
) -> Any:
    OBJ_CASE_INSENSITIVE = 0x00000040
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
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
        Attributes=OBJ_CASE_INSENSITIVE,
        SecurityDescriptor=None,
        SecurityQualityOfService=None,
    )
    io_status = api.IO_STATUS_BLOCK()
    handle = api.wintypes.HANDLE()
    status = int(
        api.NtCreateFile(
            api.ctypes.byref(handle),
            desired_access,
            api.ctypes.byref(attributes),
            api.ctypes.byref(io_status),
            None,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            disposition,
            options,
            None,
            0,
        )
    )
    if status < 0:
        raise _windows_nt_error(api, status, name)
    return handle


@contextmanager
def _windows_open_parent(
    root: Path,
    expected_identity: RootIdentity,
    parent_parts: tuple[str, ...],
) -> Iterator[tuple[Any, Any]]:
    api = _windows_api()
    root_handle = _windows_open_root(api, root, for_write=True)
    opened = [root_handle]
    try:
        if _windows_identity(api, root_handle) != expected_identity:
            raise AnchoredPathError("workspace root identity changed before anchored write")
        current = root_handle
        FILE_LIST_DIRECTORY = 0x0001
        FILE_ADD_FILE = 0x0002
        FILE_ADD_SUBDIRECTORY = 0x0004
        FILE_TRAVERSE = 0x0020
        FILE_READ_ATTRIBUTES = 0x0080
        SYNCHRONIZE = 0x00100000
        FILE_OPEN_IF = 3
        FILE_DIRECTORY_FILE = 0x00000001
        FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
        FILE_OPEN_REPARSE_POINT = 0x00200000
        desired = (
            FILE_LIST_DIRECTORY
            | FILE_ADD_FILE
            | FILE_ADD_SUBDIRECTORY
            | FILE_TRAVERSE
            | FILE_READ_ATTRIBUTES
            | SYNCHRONIZE
        )
        options = (
            FILE_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT
        )
        for part in parent_parts:
            child = _windows_open_relative(
                api,
                current,
                part,
                desired_access=desired,
                disposition=FILE_OPEN_IF,
                options=options,
            )
            info = _windows_info(api, child)
            FILE_ATTRIBUTE_DIRECTORY = 0x10
            FILE_ATTRIBUTE_REPARSE_POINT = 0x400
            if not (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) or (
                info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
            ):
                api.CloseHandle(child)
                raise AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child)
            current = child
        yield api, current
    finally:
        for handle in reversed(opened):
            api.CloseHandle(handle)


def _windows_write_anchored(
    root: Path,
    expected_identity: RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    with _windows_open_parent(root, expected_identity, parts[:-1]) as (api, parent):
        FILE_WRITE_DATA = 0x0002
        FILE_READ_ATTRIBUTES = 0x0080
        DELETE = 0x00010000
        SYNCHRONIZE = 0x00100000
        FILE_CREATE = 2
        FILE_NON_DIRECTORY_FILE = 0x00000040
        FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
        FILE_OPEN_REPARSE_POINT = 0x00200000
        desired = FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | DELETE | SYNCHRONIZE
        options = (
            FILE_NON_DIRECTORY_FILE
            | FILE_SYNCHRONOUS_IO_NONALERT
            | FILE_OPEN_REPARSE_POINT
        )
        temp_handle = None
        renamed = False
        for _ in range(16):
            temp_name = f".onec-agent-write-{uuid.uuid4().hex}"
            try:
                temp_handle = _windows_open_relative(
                    api,
                    parent,
                    temp_name,
                    desired_access=desired,
                    disposition=FILE_CREATE,
                    options=options,
                )
            except OSError as exc:
                if getattr(exc, "winerror", None) in {80, 183}:
                    continue
                raise
            break
        if temp_handle is None:
            raise OSError("could not allocate an anchored temporary file")
        try:
            offset = 0
            while offset < len(content):
                chunk = content[offset : offset + 1024 * 1024]
                buffer = api.ctypes.create_string_buffer(chunk)
                written = api.wintypes.DWORD()
                if not api.WriteFile(
                    temp_handle,
                    buffer,
                    len(chunk),
                    api.ctypes.byref(written),
                    None,
                ):
                    raise api.ctypes.WinError(api.ctypes.get_last_error())
                if written.value <= 0:
                    raise OSError("anchored workspace write made no progress")
                offset += int(written.value)
            if not api.FlushFileBuffers(temp_handle):
                raise api.ctypes.WinError(api.ctypes.get_last_error())
            _windows_rename_temp(api, temp_handle, parent, parts[-1])
            renamed = True
        finally:
            if not renamed:
                _windows_mark_delete(api, temp_handle)
            api.CloseHandle(temp_handle)


def _windows_rename_temp(api: Any, handle: Any, parent: Any, target_name: str) -> None:
    FILE_RENAME_INFO_CLASS = 3
    encoded = target_name.encode("utf-16-le")
    name_offset = api.FILE_RENAME_INFO.FileName.offset
    total_size = name_offset + len(encoded)
    buffer = api.ctypes.create_string_buffer(total_size)
    info = api.ctypes.cast(buffer, api.ctypes.POINTER(api.FILE_RENAME_INFO)).contents
    info.Flags = 1  # ReplaceIfExists
    info.RootDirectory = parent
    info.FileNameLength = len(encoded)
    api.ctypes.memmove(api.ctypes.addressof(buffer) + name_offset, encoded, len(encoded))
    if not api.SetFileInformationByHandle(
        handle,
        FILE_RENAME_INFO_CLASS,
        buffer,
        total_size,
    ):
        raise api.ctypes.WinError(api.ctypes.get_last_error())


def _windows_mark_delete(api: Any, handle: Any) -> None:
    FILE_DISPOSITION_INFO_CLASS = 4
    disposition = api.FILE_DISPOSITION_INFO(DeleteFile=1)
    api.SetFileInformationByHandle(
        handle,
        FILE_DISPOSITION_INFO_CLASS,
        api.ctypes.byref(disposition),
        api.ctypes.sizeof(disposition),
    )
