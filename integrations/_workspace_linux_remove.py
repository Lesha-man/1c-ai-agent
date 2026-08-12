from __future__ import annotations

import ctypes
import os
import stat
import subprocess
import sys
from pathlib import Path

from . import _workspace_atomic as atomic

_LANDLOCK_CREATE_RULESET = 444
_LANDLOCK_ADD_RULE = 445
_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_RULE_PATH_BENEATH = 1
_LANDLOCK_ACCESS_FS_REMOVE_DIR = 1 << 4
_LANDLOCK_ACCESS_FS_REMOVE_FILE = 1 << 5
_PR_SET_NO_NEW_PRIVS = 38
_HELPER_TIMEOUT_SECONDS = 10.0


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneathAttr(ctypes.Structure):
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
        ("reserved", ctypes.c_uint32),
    ]


def remove_linux_file(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> None:
    _run_confined_helper(root, expected_identity, "file", parts)


def remove_linux_empty_tree(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> None:
    _run_confined_helper(root, expected_identity, "empty-tree", parts)


def _run_confined_helper(
    root: Path,
    expected_identity: atomic.RootIdentity,
    operation: str,
    parts: tuple[str, ...],
) -> None:
    if not sys.platform.startswith("linux"):
        raise atomic.AnchoredPathError("Landlock-confined removal is available only on Linux")
    if not parts:
        raise atomic.AnchoredPathError("sandboxed removal requires a relative workspace path")

    root_fd = atomic._posix_open_root(root, expected_identity)
    try:
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "integrations._workspace_linux_remove",
                    str(root_fd),
                    operation,
                    "/".join(parts),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                close_fds=True,
                pass_fds=(root_fd,),
                timeout=_HELPER_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise atomic.AnchoredPathError(
                f"could not run confined Linux workspace remover: {exc}"
            ) from exc
    finally:
        os.close(root_fd)

    if completed.returncode != 0:
        detail = completed.stderr.strip()[-1024:] or f"exit={completed.returncode}"
        raise atomic.AnchoredPathError(f"confined Linux workspace removal failed: {detail}")


def _restrict_removal_to_root(root_fd: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    access = _LANDLOCK_ACCESS_FS_REMOVE_DIR | _LANDLOCK_ACCESS_FS_REMOVE_FILE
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
        raise OSError(error, "Landlock ruleset creation is unavailable")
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
            raise OSError(error, "failed to add Landlock workspace-root rule")

        libc.prctl.restype = ctypes.c_int
        if int(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, "failed to enable no_new_privs for Landlock")
        if int(libc.syscall(_LANDLOCK_RESTRICT_SELF, ruleset_fd, 0)) < 0:
            error = ctypes.get_errno()
            raise OSError(error, "failed to enforce Landlock workspace-root ruleset")
    finally:
        os.close(ruleset_fd)


def _remove_file(root_fd: int, relative: str) -> None:
    target_fd = atomic._linux_open_beneath(
        root_fd,
        relative,
        getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        info = os.fstat(target_fd)
        if not stat.S_ISREG(info.st_mode):
            raise atomic.AnchoredPathError("Linux workspace delete target is not a regular file")
    finally:
        os.close(target_fd)
    os.unlink(relative, dir_fd=root_fd)


def _remove_empty_directory(directory_fd: int) -> None:
    directory_flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    for name in os.listdir(directory_fd):
        try:
            child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
        except OSError as exc:
            raise atomic.AnchoredPathError(
                "workspace shape-conflict tree contains a non-directory or unsafe entry"
            ) from exc
        try:
            _remove_empty_directory(child_fd)
        finally:
            os.close(child_fd)
        os.rmdir(name, dir_fd=directory_fd)


def _remove_empty_tree(root_fd: int, relative: str) -> None:
    parts = tuple(part for part in relative.split("/") if part)
    if not parts:
        raise atomic.AnchoredPathError("empty-tree removal requires a relative path")
    parent_parts = parts[:-1]
    directory_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    if parent_parts:
        parent_fd = atomic._linux_open_beneath(root_fd, "/".join(parent_parts), directory_flags)
    else:
        parent_fd = os.dup(root_fd)
    try:
        target_fd = os.open(
            parts[-1],
            directory_flags | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
        try:
            _remove_empty_directory(target_fd)
        finally:
            os.close(target_fd)
        os.rmdir(parts[-1], dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def _main(argv: list[str]) -> int:
    if len(argv) != 4:
        raise ValueError("workspace Linux remover requires fd, operation, and relative path")
    root_fd = int(argv[1])
    operation = argv[2]
    relative = argv[3]
    if not relative or relative.startswith("/") or ".." in relative.split("/"):
        raise ValueError("workspace Linux remover received an unsafe relative path")

    _restrict_removal_to_root(root_fd)
    if operation == "file":
        _remove_file(root_fd, relative)
    elif operation == "empty-tree":
        _remove_empty_tree(root_fd, relative)
    else:
        raise ValueError(f"unsupported workspace removal operation: {operation}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main(sys.argv))
    except (OSError, ValueError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
