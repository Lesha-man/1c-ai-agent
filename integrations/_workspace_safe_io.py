from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
import sys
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
        _win_write_source(root, expected_identity, parts, content)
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


def _linux_ensure_parents(root_fd: int, parts: tuple[str, ...]) -> None:
    if not parts:
        return
    directory_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    first_missing: int | None = None
    for index in range(len(parts)):
        try:
            fd = _linux_open_beneath(root_fd, parts[: index + 1], directory_flags)
        except FileNotFoundError:
            first_missing = index
            break
        else:
            os.close(fd)
    if first_missing is None:
        return
    if first_missing != 0:
        raise atomic.AnchoredPathError(
            "cannot safely create a missing Linux parent below a pre-existing movable directory"
        )
    if len(parts) != 1:
        raise atomic.AnchoredPathError(
            "cannot safely create multiple Linux parent levels without a root-beneath mkdir primitive"
        )

    part = parts[0]
    try:
        os.mkdir(part, 0o755, dir_fd=root_fd)
    except FileExistsError as exc:
        raise atomic.AnchoredPathError(
            "workspace parent appeared concurrently during Linux creation"
        ) from exc
    check_fd = _linux_open_beneath(root_fd, parts, directory_flags)
    os.close(check_fd)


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


def _linux_revalidate_open_target(root_fd: int, parts: tuple[str, ...], fd: int) -> None:
    check_flags = getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_CLOEXEC", 0)
    try:
        check_fd = _linux_open_beneath(root_fd, parts, check_flags)
    except FileNotFoundError as exc:
        raise atomic.AnchoredPathError(
            "Linux workspace write target moved outside the root during mutation"
        ) from exc
    try:
        opened = os.fstat(fd)
        current = os.fstat(check_fd)
        _require_single_link_regular(current, "workspace write target after mutation")
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise atomic.AnchoredPathError(
                "Linux workspace write target identity changed during mutation"
            )
    finally:
        os.close(check_fd)


def _linux_write_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    root_fd = _linux_root_fd(root, expected_identity)
    base_flags = os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    directory_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    parent_was_present = True
    try:
        if parts[:-1]:
            try:
                parent_fd = _linux_open_beneath(root_fd, parts[:-1], directory_flags)
            except FileNotFoundError:
                parent_was_present = False
            else:
                os.close(parent_fd)
        try:
            fd = _linux_open_beneath(root_fd, parts, base_flags)
        except FileNotFoundError:
            if not parent_was_present:
                _linux_ensure_parents(root_fd, parts[:-1])
            try:
                fd = _linux_open_beneath(
                    root_fd,
                    parts,
                    base_flags | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
            except FileNotFoundError as exc:
                if parent_was_present:
                    raise atomic.AnchoredPathError(
                        "observed Linux workspace parent disappeared before final write"
                    ) from exc
                raise
        try:
            _require_single_link_regular(os.fstat(fd), "workspace write target")
            os.ftruncate(fd, 0)
            _write_all(fd, content)
            os.fsync(fd)
            _linux_revalidate_open_target(root_fd, parts, fd)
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


def _win_validated_fd(api: Any, handle: Any, label: str, flags: int) -> int:
    import msvcrt

    try:
        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, label)
        return msvcrt.open_osfhandle(int(handle.value), flags)
    except Exception:
        api.CloseHandle(handle)
        raise


def _win_read_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> bytes:
    with atomic._windows_open_parent(
        root,
        expected_identity,
        parts[:-1],
        create_missing=False,
    ) as (api, parent):
        handle = _win_open_read_handle(api, parent, parts[-1])
        fd = _win_validated_fd(api, handle, "workspace read target", os.O_RDONLY)
        try:
            return _read_all(fd)
        finally:
            os.close(fd)


def _win_write_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    with atomic._windows_open_parent(
        root,
        expected_identity,
        parts[:-1],
        create_missing=True,
    ) as (api, parent):
        handle = atomic._win_open_relative(
            api,
            parent,
            parts[-1],
            desired=(atomic._FILE_WRITE_DATA | atomic._FILE_READ_ATTRIBUTES | atomic._SYNCHRONIZE),
            disposition=atomic._FILE_OPEN_IF,
            options=(
                atomic._FILE_NON_DIRECTORY_FILE
                | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                | atomic._FILE_OPEN_REPARSE_POINT
            ),
        )
        fd = _win_validated_fd(api, handle, "workspace write target", os.O_WRONLY)
        try:
            os.ftruncate(fd, 0)
            _write_all(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)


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
    api, root_handle = _win_open_blob_root(blob_root, expected_identity, writable=False)
    try:
        handle = _win_open_read_handle(api, root_handle, digest)
        fd = _win_validated_fd(api, handle, "snapshot blob", os.O_RDONLY)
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

        try:
            info = atomic._win_info(api, handle)
            _win_require_single_link_regular(info, "new snapshot blob")
            fd = msvcrt.open_osfhandle(int(handle.value), os.O_WRONLY)
        except Exception:
            with contextlib.suppress(OSError):
                atomic._win_mark_delete(api, handle)
            api.CloseHandle(handle)
            raise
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
