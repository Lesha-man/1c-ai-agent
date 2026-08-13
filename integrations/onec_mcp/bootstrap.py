from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .adapter import REVISION_MARKER, UPSTREAM_REPOSITORY, UPSTREAM_REVISION

_ARCHIVE_URL = f"https://api.github.com/repos/{UPSTREAM_REPOSITORY}/tarball/{UPSTREAM_REVISION}"
_MAX_ARCHIVE_BYTES = 96 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 192 * 1024 * 1024
_MAX_MEMBER_BYTES = 32 * 1024 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_EXPECTED_BLOBS: dict[PurePosixPath, str] = {
    PurePosixPath("LICENSE"): "14fac913ccf80234b1848540089a3bbcb6e5283d",
    PurePosixPath("requirements.txt"): "712b0bc3b08683261fc37f7c6862a65c26aebc9c",
    PurePosixPath("packages/mcp-1c-files/server.py"): "41dbf430c711b058fb744acb039e1a6a9ce05f34",
    PurePosixPath("packages/mcp-1c-dump/server.py"): "b69d4e811ea49f989ddd1bf321b544448f592509",
    PurePosixPath("packages/mcp-1c-load/server.py"): "8a6af05c14314e892468ce7e0c1ea147d8f15d79",
    PurePosixPath(
        "packages/shared/onec_mcp_shared/__init__.py"
    ): "d4e3a79d4fe0e2481535df07053ac3cee3360828",
    PurePosixPath(
        "packages/shared/onec_mcp_shared/adopt_check.py"
    ): "6c404ccb7f4d20bc5e1501ffce67d112cbc5a29e",
    PurePosixPath(
        "packages/shared/onec_mcp_shared/config_root.py"
    ): "635e06307b6c2457f980e4a87190614f3b302d92",
    PurePosixPath(
        "packages/shared/onec_mcp_shared/server_run.py"
    ): "386dbeeb93ad2104f2e4b032f0f1da09162657aa",
    PurePosixPath(
        "packages/shared/onec_mcp_shared/session.py"
    ): "943161740c61789c12b6e06308bfd76f7b589652",
    PurePosixPath(
        "packages/shared/onec_mcp_shared/work_gates.py"
    ): "81e5f42818002d3d28e3257db7bc0cb94ff2f9c5",
}
_EXPECTED_DIRECTORIES = frozenset(
    parent for path in _EXPECTED_BLOBS for parent in path.parents if str(parent) != "."
)
_RUNTIME_PREFIXES = (
    PurePosixPath("packages/shared"),
    PurePosixPath("packages/mcp-1c-files"),
    PurePosixPath("packages/mcp-1c-dump"),
    PurePosixPath("packages/mcp-1c-load"),
)
_WINDOWS_FORBIDDEN_PATH_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_NAMES = frozenset({"AUX", "CLOCK$", "CON", "CONIN$", "CONOUT$", "NUL", "PRN"})
_WINDOWS_DEVICE_SUFFIXES = frozenset("123456789¹²³")

HttpGet = Callable[[str, int], bytes]


class OneCMcpBootstrapError(RuntimeError):
    pass


def materialize(destination: Path, *, http_get: HttpGet | None = None) -> Path:
    """Materialize the audited executable subset of the exact pinned 1C_mcp revision."""

    destination = Path(os.path.abspath(os.fspath(destination)))
    if destination.exists() or destination.is_symlink():
        _validate_existing(destination)
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    archive = (http_get or _http_get)(_ARCHIVE_URL, _MAX_ARCHIVE_BYTES)
    temp_root = Path(tempfile.mkdtemp(prefix=".onec-mcp-", dir=destination.parent))
    try:
        _extract_pinned_archive(archive, temp_root)
        (temp_root / REVISION_MARKER).write_bytes((UPSTREAM_REVISION + "\n").encode("ascii"))
        _validate_materialization(temp_root)
        os.replace(temp_root, destination)
        return destination
    except Exception as exc:
        try:
            shutil.rmtree(temp_root)
        except OSError as cleanup_exc:
            raise OneCMcpBootstrapError(
                f"materialization failed ({exc}); additionally failed to remove partial "
                f"materialization {temp_root}: {cleanup_exc}"
            ) from exc
        raise


def _validate_existing(destination: Path) -> None:
    try:
        info = destination.lstat()
    except OSError as exc:
        raise OneCMcpBootstrapError(
            f"cannot inspect existing materialization: {destination}"
        ) from exc
    if not _is_real_directory(info):
        raise OneCMcpBootstrapError("existing 1C_mcp materialization must be a real directory")
    _validate_materialization(destination)


def _validate_materialization(destination: Path) -> None:
    marker = destination / REVISION_MARKER
    try:
        marker_info = marker.lstat()
        revision = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise OneCMcpBootstrapError(f"materialization has no readable {REVISION_MARKER}") from exc
    if not _is_real_file(marker_info):
        raise OneCMcpBootstrapError(f"{REVISION_MARKER} must be a regular non-link file")
    if revision != UPSTREAM_REVISION:
        raise OneCMcpBootstrapError(
            f"materialization revision {revision or '<empty>'} does not match pin {UPSTREAM_REVISION}"
        )

    seen: set[PurePosixPath] = set()
    stack = [destination]
    while stack:
        directory = stack.pop()
        try:
            entries = list(directory.iterdir())
        except OSError as exc:
            raise OneCMcpBootstrapError(
                f"cannot inspect materialized directory: {directory}"
            ) from exc
        for path in entries:
            relative = PurePosixPath(path.relative_to(destination).as_posix())
            if relative == PurePosixPath(REVISION_MARKER):
                continue
            try:
                info = path.lstat()
            except OSError as exc:
                raise OneCMcpBootstrapError(
                    f"cannot inspect materialized path: {relative}"
                ) from exc
            if path.name.casefold() == ".env":
                raise OneCMcpBootstrapError(
                    "materialized tree must not contain auto-loaded .env files"
                )
            if relative in _EXPECTED_DIRECTORIES:
                if not _is_real_directory(info):
                    raise OneCMcpBootstrapError(
                        f"materialized runtime directory is a link/reparse point: {relative}"
                    )
                stack.append(path)
                continue
            expected_sha = _EXPECTED_BLOBS.get(relative)
            if expected_sha is None:
                raise OneCMcpBootstrapError(
                    f"materialized tree contains an unexpected executable/runtime path: {relative}"
                )
            if not _is_real_file(info):
                raise OneCMcpBootstrapError(
                    f"required materialized path is not a regular file: {relative}"
                )
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise OneCMcpBootstrapError(f"cannot read materialized file: {relative}") from exc
            if _git_blob_sha(data) != expected_sha:
                raise OneCMcpBootstrapError(
                    f"materialized file does not match pinned upstream blob: {relative}"
                )
            seen.add(relative)

    missing = sorted(path.as_posix() for path in set(_EXPECTED_BLOBS) - seen)
    if missing:
        raise OneCMcpBootstrapError(f"pinned materialization is missing required files: {missing}")
    try:
        license_text = (destination / "LICENSE").read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError) as exc:
        raise OneCMcpBootstrapError(
            "materialized upstream LICENSE cannot be read as UTF-8"
        ) from exc
    if "MIT License" not in license_text or "Permission is hereby granted" not in license_text:
        raise OneCMcpBootstrapError("materialized upstream LICENSE is not the reviewed MIT license")


def _http_get(url: str, max_bytes: int) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "onec-ai-agent-1c-mcp-bootstrap",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30.0) as response:
            content_length = response.headers.get("Content-Length")
            if content_length is not None and int(content_length) > max_bytes:
                raise OneCMcpBootstrapError(f"download exceeds {max_bytes} bytes")
            data = bytes(response.read(max_bytes + 1))
    except (OSError, ValueError) as exc:
        raise OneCMcpBootstrapError(f"could not download pinned 1C_mcp archive: {exc}") from exc
    if len(data) > max_bytes:
        raise OneCMcpBootstrapError(f"download exceeds {max_bytes} bytes")
    return data


def _extract_pinned_archive(archive: bytes, destination: Path) -> None:
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
            _extract_members(bundle, destination)
    except tarfile.TarError as exc:
        raise OneCMcpBootstrapError("pinned 1C_mcp archive is not a valid gzip tar") from exc


def _extract_members(bundle: tarfile.TarFile, destination: Path) -> None:
    total = 0
    seen: set[PurePosixPath] = set()
    portable: set[str] = set()
    for member in bundle:
        relative = _member_relative_path(member.name, is_directory=member.isdir())
        if relative is None:
            continue
        if any(part.casefold() == ".env" for part in relative.parts) and _is_runtime_path(relative):
            raise OneCMcpBootstrapError(
                f"pinned archive contains prohibited auto-loaded env file: {relative.as_posix()}"
            )
        expected_file = relative in _EXPECTED_BLOBS
        expected_directory = relative in _EXPECTED_DIRECTORIES
        if not expected_file and not expected_directory:
            if _is_runtime_path(relative):
                raise OneCMcpBootstrapError(
                    f"pinned archive contains unexpected runtime path: {relative.as_posix()}"
                )
            continue
        if relative in seen:
            raise OneCMcpBootstrapError(f"duplicate archive member: {relative.as_posix()}")
        portable_key = _portable_target_key(relative)
        if portable_key in portable:
            raise OneCMcpBootstrapError(
                f"archive members alias the same portable target: {relative.as_posix()}"
            )
        seen.add(relative)
        portable.add(portable_key)
        if member.issym() or member.islnk() or member.isdev() or member.isfifo():
            raise OneCMcpBootstrapError(f"unsafe archive member type: {relative.as_posix()}")
        target = destination.joinpath(*relative.parts)
        if expected_directory:
            if not member.isdir():
                raise OneCMcpBootstrapError(
                    f"expected runtime directory is not a directory: {relative.as_posix()}"
                )
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not member.isfile():
            raise OneCMcpBootstrapError(f"unsupported archive member type: {relative.as_posix()}")
        if member.size < 0 or member.size > _MAX_MEMBER_BYTES:
            raise OneCMcpBootstrapError(f"archive member exceeds size bound: {relative.as_posix()}")
        total += member.size
        if total > _MAX_EXTRACTED_BYTES:
            raise OneCMcpBootstrapError("pinned 1C_mcp archive exceeds extraction budget")
        source = bundle.extractfile(member)
        if source is None:
            raise OneCMcpBootstrapError(f"archive member cannot be read: {relative.as_posix()}")
        data = source.read(_MAX_MEMBER_BYTES + 1)
        if len(data) != member.size or len(data) > _MAX_MEMBER_BYTES:
            raise OneCMcpBootstrapError(
                f"archive member size changed while reading: {relative.as_posix()}"
            )
        if _git_blob_sha(data) != _EXPECTED_BLOBS[relative]:
            raise OneCMcpBootstrapError(
                f"archive member does not match pinned upstream blob: {relative.as_posix()}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    missing = sorted(path.as_posix() for path in set(_EXPECTED_BLOBS) - seen)
    if missing:
        raise OneCMcpBootstrapError(f"pinned archive is missing required runtime files: {missing}")


def _member_relative_path(name: str, *, is_directory: bool) -> PurePosixPath | None:
    raw = PurePosixPath(name.replace("\\", "/"))
    if raw.is_absolute() or ".." in raw.parts:
        raise OneCMcpBootstrapError(f"unsafe archive path: {name!r}")
    if len(raw.parts) < 2:
        if is_directory and len(raw.parts) == 1:
            return None
        raise OneCMcpBootstrapError(f"unsafe archive path: {name!r}")
    relative = PurePosixPath(*raw.parts[1:])
    return None if str(relative) == "." else relative


def _is_runtime_path(path: PurePosixPath) -> bool:
    if path in {PurePosixPath("LICENSE"), PurePosixPath("requirements.txt")}:
        return True
    return any(path == prefix or path.is_relative_to(prefix) for prefix in _RUNTIME_PREFIXES)


def _portable_target_key(path: PurePosixPath) -> str:
    normalized: list[str] = []
    for part in path.parts:
        if (
            part.endswith((" ", "."))
            or any(
                ord(char) < 32
                or 0xD800 <= ord(char) <= 0xDFFF
                or char in _WINDOWS_FORBIDDEN_PATH_CHARS
                for char in part
            )
            or _is_windows_reserved_component(part)
        ):
            raise OneCMcpBootstrapError(f"unsafe portable archive path: {path.as_posix()!r}")
        normalized.append(part.casefold())
    return "/".join(normalized)


def _is_windows_reserved_component(component: str) -> bool:
    basename = component.split(".", 1)[0].rstrip(" .").upper()
    if basename in _WINDOWS_RESERVED_NAMES:
        return True
    return (
        len(basename) == 4
        and basename[:3] in {"COM", "LPT"}
        and basename[3] in _WINDOWS_DEVICE_SUFFIXES
    )


def _is_real_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _is_real_directory(info: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _git_blob_sha(data: bytes) -> str:
    header = b"blob " + str(len(data)).encode("ascii") + b"\0"
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()
