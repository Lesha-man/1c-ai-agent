from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_JOB_OBJECT_QUERY = 0x0004
_JOB_OBJECT_TERMINATE = 0x0008
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_ulong),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _BasicAccountingInformation(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.c_ulong),
        ("TotalProcesses", ctypes.c_ulong),
        ("ActiveProcesses", ctypes.c_ulong),
        ("TotalTerminatedProcesses", ctypes.c_ulong),
    ]


def _kernel32() -> Any:
    if os.name != "nt":
        raise OSError("Windows Job Objects are only available on Windows")
    loader = getattr(ctypes, "WinDLL")
    kernel32 = loader("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.OpenJobObjectW.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.OpenJobObjectW.restype = ctypes.c_void_p
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel32.TerminateJobObject.restype = ctypes.c_int
    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_ulong,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    kernel32.QueryInformationJobObject.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


def _raise_last_error(action: str) -> None:
    get_last_error = getattr(ctypes, "get_last_error")
    code = int(get_last_error())
    format_error = getattr(ctypes, "FormatError")
    raise OSError(code, f"{action}: {format_error(code)}")


def _set_kill_on_close(kernel32: Any, handle: Any, *, enabled: bool) -> None:
    limits = _ExtendedLimitInformation()
    if enabled:
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        handle,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    ):
        _raise_last_error("SetInformationJobObject failed")


def _create_and_assign_job(name: str) -> tuple[Any, Any]:
    kernel32 = _kernel32()
    handle = kernel32.CreateJobObjectW(None, name)
    if not handle:
        _raise_last_error("CreateJobObjectW failed")
    try:
        _set_kill_on_close(kernel32, handle, enabled=True)
    except OSError:
        kernel32.CloseHandle(handle)
        raise
    current = kernel32.GetCurrentProcess()
    if not kernel32.AssignProcessToJobObject(handle, current):
        kernel32.CloseHandle(handle)
        _raise_last_error("AssignProcessToJobObject failed")
    return kernel32, handle


def _active_processes(kernel32: Any, handle: Any) -> int:
    info = _BasicAccountingInformation()
    if not kernel32.QueryInformationJobObject(
        handle,
        _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
        None,
    ):
        _raise_last_error("QueryInformationJobObject failed")
    return int(info.ActiveProcesses)


def _write_marker(path: Path, value: str) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(value)
        stream.flush()


def terminate_named_job(name: str, timeout_seconds: float = 10.0) -> bool:
    """Terminate one exact named Job Object and confirm that it has no active processes."""
    kernel32 = _kernel32()
    handle = kernel32.OpenJobObjectW(
        _JOB_OBJECT_QUERY | _JOB_OBJECT_TERMINATE,
        False,
        name,
    )
    if not handle:
        return False
    try:
        if not kernel32.TerminateJobObject(handle, 1):
            return False
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                active = _active_processes(kernel32, handle)
            except OSError:
                return False
            if active == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    finally:
        kernel32.CloseHandle(handle)


def _main(argv: list[str]) -> int:
    if os.name != "nt" or len(argv) < 5:
        return 126
    job_name = argv[1]
    ready_path = Path(argv[2])
    go_path = Path(argv[3])
    target = argv[4:]
    kernel32, job_handle = _create_and_assign_job(job_name)
    try:
        _write_marker(ready_path, job_name)
        deadline = time.monotonic() + 10.0
        while not go_path.exists():
            if time.monotonic() >= deadline:
                return 125
            time.sleep(0.01)
        child = subprocess.Popen(target)
        exit_code = int(child.wait())
        while _active_processes(kernel32, job_handle) > 1:
            time.sleep(0.01)
        # The wrapper itself is also in the Job. Disable kill-on-close only after
        # every target descendant has gone so normal handle closure preserves the
        # target exit code; abnormal wrapper exit keeps the protective kill policy.
        _set_kill_on_close(kernel32, job_handle, enabled=False)
        return exit_code
    finally:
        kernel32.CloseHandle(job_handle)


if __name__ == "__main__":
    try:
        raise SystemExit(_main(sys.argv))
    except OSError as exc:
        print(f"owned job wrapper failed: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(127) from exc
