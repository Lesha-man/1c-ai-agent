from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from . import _workspace_atomic as atomic

_LANDLOCK_CREATE_RULESET = 444
_LANDLOCK_ADD_RULE = 445
_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_RULE_PATH_BENEATH = 1
_LANDLOCK_ACCESS_FS_REMOVE_FILE = 1 << 5
_LANDLOCK_ACCESS_FS_MAKE_REG = 1 << 8
_LANDLOCK_ACCESS_FS_REFER = 1 << 13
_PR_SET_NO_NEW_PRIVS = 38
_AT_EMPTY_PATH = 0x1000
_HELPER_TIMEOUT_SECONDS = 10.0


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneathAttr(ctypes.Structure):
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
        ("reserved", ctypes.c_uint32),
    ]


def publish_linux_tmpfile(
    root: Path,
    expected_identity: atomic.RootIdentity,
    tmp_fd: int,
    parts: tuple[str, ...],
) -> None:
    if not sys.platform.startswith("linux"):
        raise atomic.AnchoredPathError("confined Linux publication is available only on Linux")
    if len(parts) < 2:
        raise atomic.AnchoredPathError("confined Linux publication requires a nested path")

    root_fd = atomic._posix_open_root(root, expected_identity)
    try:
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "integrations._workspace_linux_publish",
                    str(root_fd),
                    str(tmp_fd),
                    "/".join(parts),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                close_fds=True,
                pass_fds=(root_fd, tmp_fd),
                timeout=_HELPER_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise atomic.AnchoredPathError(
                f"could not run confined Linux workspace publisher: {exc}"
            ) from exc
    finally:
        os.close(root_fd)

    if completed.returncode != 0:
        detail = completed.stderr.strip()[-1024:] or f"exit={completed.returncode}"
        raise atomic.AnchoredPathError(f"confined Linux workspace publication failed: {detail}")


def _restrict_publish_to_root(root_fd: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    access = (
        _LANDLOCK_ACCESS_FS_REMOVE_FILE | _LANDLOCK_ACCESS_FS_MAKE_REG | _LANDLOCK_ACCESS_FS_REFER
    )
    ruleset_attr = _RulesetAttr(access)
    ruleset_fd = int(
        libc.syscall(
            _LANDLOCK_CREATE_RULESET,
            ctypes.byref(ruleset_attr),
            ctypes.sizeof(ruleset_attr),
            0,
        )
    )
    if ruleset_fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, "Landlock publication ruleset is unavailable")
    try:
        path_attr = _PathBeneathAttr(access, root_fd, 0)
        if (
            int(
                libc.syscall(
                    _LANDLOCK_ADD_RULE,
                    ruleset_fd,
                    _LANDLOCK_RULE_PATH_BENEATH,
                    ctypes.byref(path_attr),
                    0,
                )
            )
            < 0
        ):
            error = ctypes.get_errno()
            raise OSError(error, "failed to add Landlock workspace publication rule")

        libc.prctl.restype = ctypes.c_int
        if int(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, "failed to enable no_new_privs for Landlock publication")
        if int(libc.syscall(_LANDLOCK_RESTRICT_SELF, ruleset_fd, 0)) < 0:
            error = ctypes.get_errno()
            raise OSError(error, "failed to enforce Landlock workspace publication ruleset")
    finally:
        os.close(ruleset_fd)


def _link_tmpfile(tmp_fd: int, root_fd: int, relative: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.linkat.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    libc.linkat.restype = ctypes.c_int
    if (
        int(
            libc.linkat(
                tmp_fd,
                b"",
                root_fd,
                os.fsencode(relative),
                _AT_EMPTY_PATH,
            )
        )
        != 0
    ):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), relative)


def _publish(root_fd: int, tmp_fd: int, relative: str) -> None:
    parts = tuple(part for part in relative.split("/") if part)
    if len(parts) < 2 or ".." in parts:
        raise ValueError("confined Linux publisher received an unsafe nested path")
    parent = "/".join(parts[:-1])
    directory_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    parent_fd = atomic._linux_open_beneath(root_fd, parent, directory_flags)
    temp_relative: str | None = None
    try:
        for _ in range(8):
            candidate = "/".join((*parts[:-1], f".onec-agent-write-{uuid4().hex}.tmp"))
            try:
                _link_tmpfile(tmp_fd, root_fd, candidate)
            except FileExistsError:
                continue
            temp_relative = candidate
            break
        if temp_relative is None:
            raise atomic.AnchoredPathError("could not publish a unique confined Linux temp file")

        os.replace(
            temp_relative,
            relative,
            src_dir_fd=root_fd,
            dst_dir_fd=root_fd,
        )
        temp_relative = None
        os.fsync(parent_fd)
    finally:
        if temp_relative is not None:
            try:
                os.unlink(temp_relative, dir_fd=root_fd)
            except OSError:
                pass
        os.close(parent_fd)


def _main(argv: list[str]) -> int:
    if len(argv) != 4:
        raise ValueError("workspace Linux publisher requires root fd, tmp fd, and relative path")
    root_fd = int(argv[1])
    tmp_fd = int(argv[2])
    relative = argv[3]
    if not relative or relative.startswith("/") or ".." in relative.split("/"):
        raise ValueError("workspace Linux publisher received an unsafe relative path")

    _restrict_publish_to_root(root_fd)
    _publish(root_fd, tmp_fd, relative)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main(sys.argv))
    except (OSError, ValueError, atomic.AnchoredPathError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
