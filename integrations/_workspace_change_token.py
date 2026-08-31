from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from typing import Any

_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_BASIC_INFO_CLASS = 0
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _FileBasicInfo(ctypes.Structure):
    _fields_ = (
        ("CreationTime", ctypes.c_longlong),
        ("LastAccessTime", ctypes.c_longlong),
        ("LastWriteTime", ctypes.c_longlong),
        ("ChangeTime", ctypes.c_longlong),
        ("FileAttributes", wintypes.DWORD),
    )


def file_change_token(path: Path, info: os.stat_result) -> int:
    """Return the host's content/metadata change-generation token for one file.

    POSIX exposes inode change time as ``st_ctime_ns``. Python maps ``st_ctime`` to
    creation time on Windows, so use native ``FILE_BASIC_INFO.ChangeTime`` there.
    Unlike last-write time, ChangeTime is advanced by normal content replacement even
    when a caller restores the prior mtime, which makes it suitable for the cheap
    post-exact-snapshot stale-candidate guard.
    """

    if os.name != "nt":
        return int(info.st_ctime_ns)
    return _windows_change_time(path)


def _windows_change_time(path: Path) -> int:
    create_file, get_file_information, close_handle, get_last_error = _windows_api()
    native = _extended_windows_path(path)
    handle = create_file(
        native,
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        error = int(get_last_error())
        raise OSError(error, "failed to open workspace file for ChangeTime", str(path))
    try:
        basic = _FileBasicInfo()
        if not get_file_information(
            handle,
            _FILE_BASIC_INFO_CLASS,
            ctypes.byref(basic),
            ctypes.sizeof(basic),
        ):
            error = int(get_last_error())
            raise OSError(error, "failed to read workspace file ChangeTime", str(path))
        return int(basic.ChangeTime)
    finally:
        close_handle(handle)


@lru_cache(maxsize=1)
def _windows_api() -> tuple[Any, Any, Any, Any]:
    win_dll = getattr(ctypes, "WinDLL", None)
    get_last_error = getattr(ctypes, "get_last_error", None)
    if win_dll is None or get_last_error is None:
        raise OSError("Windows native file metadata API is unavailable")
    kernel32 = win_dll("kernel32", use_last_error=True)

    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE

    get_file_information = kernel32.GetFileInformationByHandleEx
    get_file_information.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    get_file_information.restype = wintypes.BOOL

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    return create_file, get_file_information, close_handle, get_last_error


def _extended_windows_path(path: Path) -> str:
    raw = os.path.abspath(path)
    if raw.startswith("\\\\?\\"):
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


__all__ = ["file_change_token"]
