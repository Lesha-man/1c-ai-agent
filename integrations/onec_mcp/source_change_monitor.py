from __future__ import annotations

import ctypes
import os
from collections.abc import Callable
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

_FILE_LIST_DIRECTORY = 0x0001
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_NOTIFY_FILTER = (
    0x00000001  # FILE_NOTIFY_CHANGE_FILE_NAME
    | 0x00000002  # FILE_NOTIFY_CHANGE_DIR_NAME
    | 0x00000008  # FILE_NOTIFY_CHANGE_SIZE
    | 0x00000010  # FILE_NOTIFY_CHANGE_LAST_WRITE
    | 0x00000040  # FILE_NOTIFY_CHANGE_CREATION
)
_BUFFER_BYTES = 64 * 1024


def _kernel32() -> Any:
    if os.name != "nt":
        raise OSError("recursive source change notifications are only available on Windows")
    loader = getattr(ctypes, "WinDLL")  # noqa: B009
    kernel32 = loader("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.ReadDirectoryChangesW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.ReadDirectoryChangesW.restype = ctypes.c_int
    kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CancelIoEx.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


class SourceTreeChangeMonitor:
    """Coalesce recursive Windows source changes into an index invalidation generation.

    The monitor is an optimization for an active runtime session, not an integrity proof.
    A fresh runtime still reconciles the persistent index against the complete source
    shape before use. If the native watcher itself fails, ``failed`` stays true so the
    transport falls back to a full metadata reconciliation before every indexed search.
    """

    def __init__(self, source_root: Path, on_change: Callable[[], None]) -> None:
        self._on_change = on_change
        self._closed = Event()
        self._failed = Event()
        self._version_lock = Lock()
        self._close_lock = Lock()
        self._version = 0
        self._kernel32: Any | None = None
        self._handle: Any | None = None
        self._thread: Thread | None = None

        if os.name != "nt":
            return
        try:
            kernel32 = _kernel32()
            handle = kernel32.CreateFileW(
                str(source_root),
                _FILE_LIST_DIRECTORY,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_BACKUP_SEMANTICS,
                None,
            )
        except OSError:
            self._failed.set()
            return
        invalid_handle = ctypes.c_void_p(-1).value
        if not handle or handle == invalid_handle:
            self._failed.set()
            return

        self._kernel32 = kernel32
        self._handle = handle
        self._thread = Thread(
            target=self._watch,
            name="onec-source-change-monitor",
            daemon=True,
        )
        self._thread.start()

    @property
    def version(self) -> int:
        with self._version_lock:
            return self._version

    @property
    def failed(self) -> bool:
        return self._failed.is_set()

    def close(self) -> None:
        with self._close_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            kernel32 = self._kernel32
            handle = self._handle
            thread = self._thread
            if kernel32 is None or handle is None:
                return
            kernel32.CancelIoEx(handle, None)
            if thread is not None:
                thread.join(timeout=1.0)
            kernel32.CloseHandle(handle)
            self._handle = None

    def _watch(self) -> None:
        kernel32 = self._kernel32
        handle = self._handle
        if kernel32 is None or handle is None:
            return
        buffer = ctypes.create_string_buffer(_BUFFER_BYTES)
        returned = ctypes.c_ulong()
        while not self._closed.is_set():
            returned.value = 0
            ok = kernel32.ReadDirectoryChangesW(
                handle,
                buffer,
                len(buffer),
                True,
                _NOTIFY_FILTER,
                ctypes.byref(returned),
                None,
                None,
            )
            if not ok:
                if self._closed.is_set():
                    return
                self._failed.set()
                self._signal_change()
                return
            # A zero-byte completion can mean the native notification buffer overflowed.
            # The index invalidation always performs a complete metadata reconciliation,
            # so treating it exactly like an ordinary change is conservative and safe.
            self._signal_change()

    def _signal_change(self) -> None:
        with self._version_lock:
            self._version += 1
        try:
            self._on_change()
        except Exception:  # noqa: BLE001
            self._failed.set()


__all__ = ["SourceTreeChangeMonitor"]
