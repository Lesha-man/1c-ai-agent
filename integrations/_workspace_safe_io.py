from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
import sys
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

from . import _workspace_atomic as atomic
from ._workspace_linux_publish import publish_linux_tmpfile

__all__ = ["publish_linux_tmpfile"]

_IS_LINUX = sys.platform.startswith("linux")
_AT_EMPTY_PATH = 0x1000
_O_TMPFILE_UNAVAILABLE_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.EISDIR,
        errno.ENOSYS,
        getattr(errno, "EOPNOTSUPP", errno.EINVAL),
        getattr(errno, "ENOTSUP", errno.EINVAL),
    }
)


def _is_otmpfile_unavailable(exc: OSError) -> bool:
    return exc.errno in _O_TMPFILE_UNAVAILABLE_ERRNOS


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


def _linux_link_tmpfile(tmp_fd: int, parent_fd: int, name: str) -> None:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    linkat = libc.linkat
    linkat.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    linkat.restype = ctypes.c_int
    if int(linkat(tmp_fd, b"", parent_fd, os.fsencode(name), _AT_EMPTY_PATH)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), name)


def _linux_publish_root_level(root_fd: int, tmp_fd: int, target_name: str) -> None:
    linked_name: str | None = None
    try:
        for _ in range(8):
            candidate = f".onec-agent-write-{uuid4().hex}.tmp"
            try:
                _linux_link_tmpfile(tmp_fd, root_fd, candidate)
            except FileExistsError:
                continue
            linked_name = candidate
            break
        if linked_name is None:
            raise atomic.AnchoredPathError("could not publish a unique Linux private write inode")
        os.replace(linked_name, target_name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        linked_name = None
        os.fsync(root_fd)
    finally:
        if linked_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(linked_name, dir_fd=root_fd)


def _linux_private_replace(
    root: Path,
    expected_identity: atomic.RootIdentity,
    root_fd: int,
    parent_fd: int,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    target_name = parts[-1]
    try:
        existing = os.stat(target_name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        mode = 0o600
    else:
        if not stat.S_ISREG(existing.st_mode):
            raise atomic.AnchoredPathError("workspace write target is not a regular file")
        mode = stat.S_IMODE(existing.st_mode)

    tmp_flag = getattr(os, "O_TMPFILE", 0)
    if not tmp_flag:
        raise atomic.AnchoredPathError(
            "Linux private replacement requires O_TMPFILE; unsafe in-place fallback is disabled"
        )
    try:
        tmp_fd = os.open(
            ".",
            os.O_WRONLY | tmp_flag | getattr(os, "O_CLOEXEC", 0),
            mode,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if not _is_otmpfile_unavailable(exc):
            raise
        raise atomic.AnchoredPathError(
            f"Linux private replacement inode is unavailable: {exc}"
        ) from exc

    try:
        os.chmod(tmp_fd, mode)
        _write_all(tmp_fd, content)
        os.fsync(tmp_fd)
        if len(parts) == 1:
            _linux_publish_root_level(root_fd, tmp_fd, target_name)
        else:
            publish_linux_tmpfile(root, expected_identity, tmp_fd, parts)
        _linux_revalidate_open_target(root_fd, parts, tmp_fd)
    finally:
        os.close(tmp_fd)


def _linux_write_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    root_fd = _linux_root_fd(root, expected_identity)
    directory_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        if parts[:-1]:
            try:
                parent_fd = _linux_open_beneath(root_fd, parts[:-1], directory_flags)
            except FileNotFoundError:
                _linux_ensure_parents(root_fd, parts[:-1])
                try:
                    parent_fd = _linux_open_beneath(root_fd, parts[:-1], directory_flags)
                except FileNotFoundError as exc:
                    raise atomic.AnchoredPathError(
                        "Linux workspace parent disappeared before private replacement"
                    ) from exc
        else:
            parent_fd = os.dup(root_fd)
        try:
            _linux_private_replace(
                root,
                expected_identity,
                root_fd,
                parent_fd,
                parts,
                content,
            )
        finally:
            os.close(parent_fd)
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


def _win_binary_flags(flags: int) -> int:
    return flags | getattr(os, "O_BINARY", 0)


def _win_open_osfhandle(module: Any, handle: int, flags: int) -> int:
    return int(getattr(module, "open_osfhandle")(handle, flags))


def _win_get_osfhandle(module: Any, fd: int) -> int:
    return int(getattr(module, "get_osfhandle")(fd))


def _win_validated_fd(api: Any, handle: Any, label: str, flags: int) -> int:
    import msvcrt

    try:
        info = atomic._win_info(api, handle)
        _win_require_single_link_regular(info, label)
        return _win_open_osfhandle(msvcrt, int(handle.value), _win_binary_flags(flags))
    except Exception:
        api.CloseHandle(handle)
        raise


def _win_open_read_root(api: Any, root: Path) -> Any:
    desired = (
        atomic._FILE_LIST_DIRECTORY
        | atomic._FILE_TRAVERSE
        | atomic._FILE_READ_ATTRIBUTES
        | atomic._SYNCHRONIZE
    )
    handle = api.CreateFileW(
        str(root),
        desired,
        0x0001 | 0x0002,
        None,
        3,
        0x02000000 | atomic._FILE_OPEN_REPARSE_POINT,
        None,
    )
    if handle == api.ctypes.c_void_p(-1).value:
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    try:
        attributes = int(atomic._win_info(api, handle).dwFileAttributes)
    except Exception:
        api.CloseHandle(handle)
        raise
    if (
        not attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
        or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
    ):
        api.CloseHandle(handle)
        raise atomic.AnchoredPathError(f"workspace root is not a real directory: {root}")
    return handle


@contextlib.contextmanager
def _win_open_read_parent(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> Any:
    api = atomic._win_api()
    root_handle = _win_open_read_root(api, root)
    opened = [root_handle]
    try:
        if atomic._win_identity(api, root_handle) != expected_identity:
            raise atomic.AnchoredPathError("workspace root identity changed before anchored read")
        current = root_handle
        desired = (
            atomic._FILE_LIST_DIRECTORY
            | atomic._FILE_TRAVERSE
            | atomic._FILE_READ_ATTRIBUTES
            | atomic._SYNCHRONIZE
        )
        options = (
            atomic._FILE_DIRECTORY_FILE
            | atomic._FILE_SYNCHRONOUS_IO_NONALERT
            | atomic._FILE_OPEN_REPARSE_POINT
        )
        for part in parts:
            child = atomic._win_open_relative(
                api,
                current,
                part,
                desired=desired,
                disposition=atomic._FILE_OPEN,
                options=options,
            )
            try:
                attributes = int(atomic._win_info(api, child).dwFileAttributes)
            except Exception:
                api.CloseHandle(child)
                raise
            if (
                not attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
                or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
            ):
                api.CloseHandle(child)
                raise atomic.AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child)
            current = child
        yield api, current
    finally:
        for handle in reversed(opened):
            api.CloseHandle(handle)


def _win_read_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> bytes:
    with _win_open_read_parent(root, expected_identity, parts[:-1]) as (api, parent):
        handle = _win_open_read_handle(api, parent, parts[-1])
        fd = _win_validated_fd(api, handle, "workspace read target", os.O_RDONLY)
        try:
            return _read_all(fd)
        finally:
            os.close(fd)


def _win_validate_existing_write_target(api: Any, parent: Any, name: str) -> None:
    try:
        handle = atomic._win_open_relative(
            api,
            parent,
            name,
            desired=atomic._FILE_READ_ATTRIBUTES | atomic._SYNCHRONIZE,
            disposition=atomic._FILE_OPEN,
            options=(
                atomic._FILE_NON_DIRECTORY_FILE
                | atomic._FILE_SYNCHRONOUS_IO_NONALERT
                | atomic._FILE_OPEN_REPARSE_POINT
            ),
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) in {2, 3}:
            return
        raise
    try:
        _win_require_single_link_regular(atomic._win_info(api, handle), "workspace write target")
    finally:
        api.CloseHandle(handle)


def _win_open_publish_root(api: Any, root: Path) -> Any:
    desired = (
        atomic._FILE_LIST_DIRECTORY
        | atomic._FILE_TRAVERSE
        | atomic._FILE_READ_ATTRIBUTES
        | atomic._FILE_ADD_FILE
        | atomic._FILE_ADD_SUBDIRECTORY
        | atomic._SYNCHRONIZE
    )
    handle = api.CreateFileW(
        str(root),
        desired,
        0x0001 | 0x0002,
        None,
        3,
        0x02000000 | atomic._FILE_OPEN_REPARSE_POINT,
        None,
    )
    if handle == api.ctypes.c_void_p(-1).value:
        raise api.ctypes.WinError(api.ctypes.get_last_error())
    try:
        attributes = int(atomic._win_info(api, handle).dwFileAttributes)
    except Exception:
        api.CloseHandle(handle)
        raise
    if (
        not attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
        or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
    ):
        api.CloseHandle(handle)
        raise atomic.AnchoredPathError(f"workspace root is not a real directory: {root}")
    return handle


@contextlib.contextmanager
def _win_open_publish_parent(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
) -> Any:
    api = atomic._win_api()
    root_handle = _win_open_publish_root(api, root)
    opened = [root_handle]
    try:
        if atomic._win_identity(api, root_handle) != expected_identity:
            raise atomic.AnchoredPathError("workspace root identity changed before anchored write")
        current = root_handle
        desired = (
            atomic._FILE_LIST_DIRECTORY
            | atomic._FILE_ADD_FILE
            | atomic._FILE_ADD_SUBDIRECTORY
            | atomic._FILE_TRAVERSE
            | atomic._FILE_READ_ATTRIBUTES
            | atomic._SYNCHRONIZE
        )
        options = (
            atomic._FILE_DIRECTORY_FILE
            | atomic._FILE_SYNCHRONOUS_IO_NONALERT
            | atomic._FILE_OPEN_REPARSE_POINT
        )
        for part in parts:
            child = atomic._win_open_relative(
                api,
                current,
                part,
                desired=desired,
                disposition=atomic._FILE_OPEN_IF,
                options=options,
            )
            try:
                attributes = int(atomic._win_info(api, child).dwFileAttributes)
            except Exception:
                api.CloseHandle(child)
                raise
            if (
                not attributes & atomic._FILE_ATTRIBUTE_DIRECTORY
                or attributes & atomic._FILE_ATTRIBUTE_REPARSE_POINT
            ):
                api.CloseHandle(child)
                raise atomic.AnchoredPathError(f"unsafe workspace parent component: {part}")
            opened.append(child)
            current = child
        yield api, current
    finally:
        for handle in reversed(opened):
            api.CloseHandle(handle)


def _win_rename_private(api: Any, handle: Any, parent: Any, target: str) -> None:
    import ctypes
    from ctypes import wintypes

    class FILE_RENAME_INFORMATION(ctypes.Structure):
        _fields_: ClassVar[list[tuple[str, Any]]] = [
            ("ReplaceIfExists", wintypes.BYTE),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.ULONG),
            ("FileName", wintypes.WCHAR * 1),
        ]

    encoded = target.encode("utf-16-le")
    offset = FILE_RENAME_INFORMATION.FileName.offset
    size = offset + len(encoded)
    buffer = ctypes.create_string_buffer(size)
    info = ctypes.cast(buffer, ctypes.POINTER(FILE_RENAME_INFORMATION)).contents
    info.ReplaceIfExists = 1
    info.RootDirectory = parent
    info.FileNameLength = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))

    win_dll = getattr(ctypes, "WinDLL")
    ntdll = win_dll("ntdll", use_last_error=True)
    nt_set_information_file = ntdll.NtSetInformationFile
    nt_set_information_file.restype = wintypes.LONG
    io_status = api.IO_STATUS_BLOCK()
    status = int(
        nt_set_information_file(
            handle,
            ctypes.byref(io_status),
            buffer,
            size,
            10,
        )
    )
    if status < 0:
        raise atomic._win_error(api, status)


def _win_write_source(
    root: Path,
    expected_identity: atomic.RootIdentity,
    parts: tuple[str, ...],
    content: bytes,
) -> None:
    import msvcrt

    with _win_open_publish_parent(root, expected_identity, parts[:-1]) as (api, parent):
        _win_validate_existing_write_target(api, parent, parts[-1])
        desired = (
            atomic._FILE_WRITE_DATA
            | atomic._FILE_READ_ATTRIBUTES
            | atomic._DELETE
            | atomic._SYNCHRONIZE
        )
        options = (
            atomic._FILE_NON_DIRECTORY_FILE
            | atomic._FILE_SYNCHRONOUS_IO_NONALERT
            | atomic._FILE_OPEN_REPARSE_POINT
        )
        temp_handle = None
        for _ in range(16):
            try:
                temp_handle = atomic._win_open_relative(
                    api,
                    parent,
                    f".onec-agent-write-{uuid4().hex}.tmp",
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
            raise OSError("could not allocate an anchored Windows temporary file")

        try:
            fd = _win_open_osfhandle(
                msvcrt,
                int(temp_handle.value),
                _win_binary_flags(os.O_WRONLY),
            )
        except Exception:
            api.CloseHandle(temp_handle)
            raise
        renamed = False
        try:
            _write_all(fd, content)
            os.fsync(fd)
            native_handle = api.wintypes.HANDLE(_win_get_osfhandle(msvcrt, fd))
            _win_rename_private(api, native_handle, parent, parts[-1])
            renamed = True
        finally:
            if not renamed:
                with contextlib.suppress(OSError):
                    atomic._win_mark_delete(
                        api,
                        api.wintypes.HANDLE(_win_get_osfhandle(msvcrt, fd)),
                    )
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
    handle = (
        atomic._win_open_root(api, blob_root, writable=True)
        if writable
        else _win_open_read_root(api, blob_root)
    )
    if atomic._win_identity(api, handle) != expected_identity:
        api.CloseHandle(handle)
        raise atomic.AnchoredPathError("snapshot blob directory identity changed")
    return api, handle


def _win_read_blob_from_handle(api: Any, root_handle: Any, digest: str) -> bytes:
    handle = _win_open_read_handle(api, root_handle, digest)
    fd = _win_validated_fd(api, handle, "snapshot blob", os.O_RDONLY)
    try:
        return _read_all(fd)
    finally:
        os.close(fd)


def _win_read_blob(
    blob_root: Path,
    expected_identity: atomic.RootIdentity,
    digest: str,
) -> bytes:
    api, root_handle = _win_open_blob_root(blob_root, expected_identity, writable=False)
    try:
        return _win_read_blob_from_handle(api, root_handle, digest)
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
            existing = _win_read_blob_from_handle(api, root_handle, digest)
            if hashlib.sha256(existing).hexdigest() != digest:
                raise atomic.AnchoredPathError("existing snapshot blob is corrupt")
            return

        try:
            info = atomic._win_info(api, handle)
            _win_require_single_link_regular(info, "new snapshot blob")
            fd = _win_open_osfhandle(msvcrt, int(handle.value), _win_binary_flags(os.O_WRONLY))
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
                        api.wintypes.HANDLE(_win_get_osfhandle(msvcrt, fd)),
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
