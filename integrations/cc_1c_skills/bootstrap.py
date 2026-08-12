from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .catalog import (
    PINNED_REVISION,
    REVISION_MARKER,
    UPSTREAM_REPOSITORY,
    SkillCatalog,
    SkillCatalogError,
)

_ARCHIVE_URL = f"https://api.github.com/repos/{UPSTREAM_REPOSITORY}/tarball/{PINNED_REVISION}"
_LATEST_URL = f"https://api.github.com/repos/{UPSTREAM_REPOSITORY}/commits/main"
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
_MAX_MEMBER_BYTES = 8 * 1024 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WINDOWS_FORBIDDEN_PATH_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_NAMES = frozenset({"AUX", "CLOCK$", "CON", "CONIN$", "CONOUT$", "NUL", "PRN"})
_WINDOWS_DEVICE_SUFFIXES = frozenset("123456789¹²³")
_SKILL_PREFIXES = (
    PurePosixPath(".claude/skills"),
    PurePosixPath(".agents/skills"),
    PurePosixPath(".codex/skills"),
    PurePosixPath("skills"),
)
_KEEP_FILES = {"LICENSE", "LICENSE.md", "LICENSE.txt"}

HttpGet = Callable[[str, int], bytes]


class SkillBootstrapError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class UpdateCheck:
    repository: str
    pinned_revision: str
    upstream_revision: str

    @property
    def update_available(self) -> bool:
        return self.upstream_revision != self.pinned_revision


def materialize(
    destination: Path,
    *,
    http_get: HttpGet | None = None,
) -> Path:
    """Materialize only the pinned skill content; never mutate an existing other revision."""

    destination = Path(os.path.abspath(os.fspath(destination)))
    if destination.exists() or destination.is_symlink():
        existing = _validate_existing_destination(destination)
        if existing == PINNED_REVISION:
            _validate_existing_catalog(destination)
            return destination
        raise SkillBootstrapError(
            f"destination already contains revision {existing or '<empty>'}; "
            f"refusing to replace it with {PINNED_REVISION}"
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    getter = http_get or _http_get
    archive = getter(_ARCHIVE_URL, _MAX_ARCHIVE_BYTES)
    temp_root = Path(tempfile.mkdtemp(prefix=".cc-1c-skills-", dir=destination.parent))
    try:
        _extract_pinned_archive(archive, temp_root)
        (temp_root / REVISION_MARKER).write_bytes((PINNED_REVISION + "\n").encode("ascii"))
        os.replace(temp_root, destination)
        return destination
    except Exception as exc:
        try:
            shutil.rmtree(temp_root)
        except OSError as cleanup_exc:
            raise SkillBootstrapError(
                f"materialization failed ({exc}); additionally failed to remove partial "
                f"materialization {temp_root}: {cleanup_exc}"
            ) from exc
        raise


def _validate_existing_catalog(destination: Path) -> None:
    try:
        SkillCatalog(destination)
    except SkillCatalogError as exc:
        raise SkillBootstrapError(
            f"existing pinned materialization is invalid: {destination}: {exc}"
        ) from exc


def check_for_update(*, http_get: HttpGet | None = None) -> UpdateCheck:
    getter = http_get or _http_get
    payload = getter(_LATEST_URL, 256 * 1024)
    try:
        decoded = json.loads(payload.decode("utf-8"))
        revision = decoded["sha"]
    except (UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise SkillBootstrapError("GitHub update response has no valid commit sha") from exc
    if not isinstance(revision, str) or not _is_commit_sha(revision):
        raise SkillBootstrapError("GitHub update response contains an invalid commit sha")
    return UpdateCheck(
        repository=UPSTREAM_REPOSITORY,
        pinned_revision=PINNED_REVISION,
        upstream_revision=revision.lower(),
    )


def _validate_existing_destination(destination: Path) -> str:
    try:
        info = destination.lstat()
    except OSError as exc:
        raise SkillBootstrapError(
            f"cannot inspect existing destination: {destination}: {exc}"
        ) from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise SkillBootstrapError(f"existing destination must be a real directory: {destination}")

    marker = destination / REVISION_MARKER
    try:
        marker_info = marker.lstat()
    except OSError as exc:
        raise SkillBootstrapError(
            f"destination exists but has no readable {REVISION_MARKER}: {destination}"
        ) from exc
    if (
        not stat.S_ISREG(marker_info.st_mode)
        or stat.S_ISLNK(marker_info.st_mode)
        or getattr(marker_info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise SkillBootstrapError(f"{REVISION_MARKER} must be a regular non-link file")
    try:
        return marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise SkillBootstrapError(
            f"destination exists but has no readable {REVISION_MARKER}: {destination}"
        ) from exc


def _http_get(url: str, max_bytes: int) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "onec-ai-agent-cc-1c-skills-bootstrap",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30.0) as response:
            content_length = response.headers.get("Content-Length")
            if content_length is not None and int(content_length) > max_bytes:
                raise SkillBootstrapError(f"download exceeds {max_bytes} bytes")
            payload = bytes(response.read(max_bytes + 1))
    except (OSError, ValueError) as exc:
        raise SkillBootstrapError(f"could not download pinned cc-1c-skills data: {exc}") from exc
    if len(payload) > max_bytes:
        raise SkillBootstrapError(f"download exceeds {max_bytes} bytes")
    return payload


def _extract_pinned_archive(archive: bytes, destination: Path) -> None:
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
            saw_skill_root = _extract_members(bundle, destination)
    except tarfile.TarError as exc:
        raise SkillBootstrapError("pinned cc-1c-skills archive is not a valid gzip tar") from exc
    if not saw_skill_root:
        raise SkillBootstrapError("pinned archive contains no supported skill root")


def _extract_members(bundle: tarfile.TarFile, destination: Path) -> bool:
    total = 0
    saw_skill_root = False
    seen: set[PurePosixPath] = set()
    seen_portable_targets: set[str] = set()
    for member in bundle:
        relative = _member_relative_path(member.name, is_directory=member.isdir())
        if relative is None or not _should_materialize(relative):
            continue
        if relative in seen:
            raise SkillBootstrapError(f"duplicate archive member: {relative.as_posix()}")
        portable_target = _portable_archive_target_key(relative)
        if portable_target in seen_portable_targets:
            raise SkillBootstrapError(
                f"archive members alias the same portable target: {relative.as_posix()}"
            )
        seen.add(relative)
        seen_portable_targets.add(portable_target)
        if member.issym() or member.islnk() or member.isdev() or member.isfifo():
            raise SkillBootstrapError(f"unsafe archive member type: {relative.as_posix()}")
        target = destination.joinpath(*relative.parts)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            if relative in _SKILL_PREFIXES:
                saw_skill_root = True
            continue
        if not member.isfile():
            raise SkillBootstrapError(f"unsupported archive member type: {relative.as_posix()}")
        if member.size < 0 or member.size > _MAX_MEMBER_BYTES:
            raise SkillBootstrapError(f"archive member exceeds size bound: {relative.as_posix()}")
        total += member.size
        if total > _MAX_EXTRACTED_BYTES:
            raise SkillBootstrapError("pinned cc-1c-skills archive exceeds extraction budget")
        source = bundle.extractfile(member)
        if source is None:
            raise SkillBootstrapError(f"archive member cannot be read: {relative.as_posix()}")
        data = source.read(_MAX_MEMBER_BYTES + 1)
        if len(data) != member.size or len(data) > _MAX_MEMBER_BYTES:
            raise SkillBootstrapError(
                f"archive member size changed while reading: {relative.as_posix()}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if any(relative == prefix or relative.is_relative_to(prefix) for prefix in _SKILL_PREFIXES):
            saw_skill_root = True
    return saw_skill_root


def _member_relative_path(name: str, *, is_directory: bool = False) -> PurePosixPath | None:
    raw = PurePosixPath(name.replace("\\", "/"))
    if raw.is_absolute() or ".." in raw.parts:
        raise SkillBootstrapError(f"unsafe archive path: {name!r}")
    if len(raw.parts) < 2:
        if is_directory and len(raw.parts) == 1:
            return None
        raise SkillBootstrapError(f"unsafe archive path: {name!r}")
    relative = PurePosixPath(*raw.parts[1:])
    if str(relative) == ".":
        return None
    return relative


def _portable_archive_target_key(path: PurePosixPath) -> str:
    normalized_parts: list[str] = []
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
            raise SkillBootstrapError(f"unsafe portable archive path: {path.as_posix()!r}")
        normalized_parts.append(part.casefold())
    return "/".join(normalized_parts)


def _is_windows_reserved_component(component: str) -> bool:
    basename = component.split(".", 1)[0].rstrip(" .").upper()
    if basename in _WINDOWS_RESERVED_NAMES:
        return True
    return (
        len(basename) == 4
        and basename[:3] in {"COM", "LPT"}
        and basename[3] in _WINDOWS_DEVICE_SUFFIXES
    )


def _should_materialize(path: PurePosixPath) -> bool:
    if path.as_posix() in _KEEP_FILES:
        return True
    return any(path == prefix or path.is_relative_to(prefix) for prefix in _SKILL_PREFIXES)


def _is_commit_sha(value: str) -> bool:
    return len(value) == 40 and all(char in "0123456789abcdefABCDEF" for char in value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the pinned cc-1c-skills materialization")
    subparsers = parser.add_subparsers(dest="command", required=True)
    materialize_parser = subparsers.add_parser("materialize")
    materialize_parser.add_argument("destination", type=Path)
    subparsers.add_parser("check-update")
    args = parser.parse_args(argv)

    if args.command == "materialize":
        path = materialize(args.destination)
        print(f"materialized {UPSTREAM_REPOSITORY}@{PINNED_REVISION} at {path}")
        return 0

    result = check_for_update()
    state = "update-available" if result.update_available else "current"
    print(
        f"{state}: pinned={result.pinned_revision} upstream={result.upstream_revision} "
        f"repository={result.repository}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
