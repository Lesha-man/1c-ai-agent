from __future__ import annotations

import hashlib
import os
import socket
import stat
from pathlib import Path

_REPARSE_POINT = 0x400


def absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def require_child(path: Path, parent: Path, field: str) -> None:
    try:
        path.relative_to(parent)
    except ValueError as exc:
        raise ValueError(f"{field} must be inside disposable run_root") from exc
    if path == parent:
        raise ValueError(f"{field} must not equal disposable run_root")
    require_real_directory(parent, "disposable run_root")
    current = path.parent
    while current != parent:
        try:
            info = current.lstat()
        except FileNotFoundError:
            current = current.parent
            continue
        except OSError as exc:
            raise ValueError(f"{field} ancestor could not be validated") from exc
        _require_real_directory_info(info, f"{field} ancestor")
        current = current.parent


def require_real_directory(path: Path, field: str) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"{field} must be a real non-link directory") from exc
    _require_real_directory_info(info, field)


def require_real_file(path: Path, field: str) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"{field} must be a real non-link file") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise ValueError(f"{field} must be a real non-link file")


def _require_real_directory_info(info: os.stat_result, field: str) -> None:
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise ValueError(f"{field} must be a real non-link directory")


def runtime_matches_pinned_source(pinned_root: Path, runtime_root: Path) -> bool:
    pairs = (
        (
            pinned_root / ".claude" / "skills" / "web-test" / "scripts",
            runtime_root / "web-test",
        ),
        (
            pinned_root / ".claude" / "skills" / "web-publish" / "scripts",
            runtime_root / "web-publish",
        ),
    )
    for source, runtime in pairs:
        if not source.is_dir() or not runtime.is_dir():
            return False
        source_files = {
            path.relative_to(source).as_posix(): path
            for path in source.rglob("*")
            if path.is_file()
        }
        runtime_files = {
            path.relative_to(runtime).as_posix(): path
            for path in runtime.rglob("*")
            if path.is_file() and "node_modules" not in path.relative_to(runtime).parts
        }
        if set(source_files) != set(runtime_files):
            return False
        for relative, source_path in source_files.items():
            runtime_path = runtime_files[relative]
            try:
                source_info = source_path.lstat()
                runtime_info = runtime_path.lstat()
            except OSError:
                return False
            if source_path.is_symlink() or runtime_path.is_symlink():
                return False
            if (
                getattr(source_info, "st_file_attributes", 0) & _REPARSE_POINT
                or getattr(runtime_info, "st_file_attributes", 0) & _REPARSE_POINT
            ):
                return False
            if source_info.st_size != runtime_info.st_size:
                return False
            if sha256_file(source_path) != sha256_file(runtime_path):
                return False
    return True


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def port_available(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()
