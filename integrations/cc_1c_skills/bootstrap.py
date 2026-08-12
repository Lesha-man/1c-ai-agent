from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .catalog import PINNED_REVISION, REVISION_MARKER, UPSTREAM_REPOSITORY

_ARCHIVE_URL = f"https://api.github.com/repos/{UPSTREAM_REPOSITORY}/tarball/{PINNED_REVISION}"
_LATEST_URL = f"https://api.github.com/repos/{UPSTREAM_REPOSITORY}/commits/main"
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
_MAX_MEMBER_BYTES = 8 * 1024 * 1024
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

    destination = destination.resolve()
    if destination.exists():
        marker = destination / REVISION_MARKER
        try:
            existing = marker.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as exc:
            raise SkillBootstrapError(
                f"destination exists but has no readable {REVISION_MARKER}: {destination}"
            ) from exc
        if existing == PINNED_REVISION:
            return destination
        raise SkillBootstrapError(
            f"destination already contains revision {existing or '<empty>'}; "
            f"refusing to replace it with {PINNED_REVISION}"
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    getter = http_get or _http_get
    archive = getter(_ARCHIVE_URL, _MAX_ARCHIVE_BYTES)
    temp_root = Path(tempfile.mkdtemp(prefix=".cc-1c-skills-", dir=destination.parent))
    committed = False
    try:
        _extract_pinned_archive(archive, temp_root)
        (temp_root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
        os.replace(temp_root, destination)
        committed = True
        return destination
    finally:
        if not committed:
            shutil.rmtree(temp_root, ignore_errors=True)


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
        with urllib.request.urlopen(request, timeout=30.0) as response:  # noqa: S310
            content_length = response.headers.get("Content-Length")
            if content_length is not None and int(content_length) > max_bytes:
                raise SkillBootstrapError(f"download exceeds {max_bytes} bytes")
            payload = response.read(max_bytes + 1)
    except (OSError, ValueError) as exc:
        raise SkillBootstrapError(f"could not download pinned cc-1c-skills data: {exc}") from exc
    if len(payload) > max_bytes:
        raise SkillBootstrapError(f"download exceeds {max_bytes} bytes")
    return payload


def _extract_pinned_archive(archive: bytes, destination: Path) -> None:
    total = 0
    saw_skill_root = False
    try:
        bundle = tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz")
    except tarfile.TarError as exc:
        raise SkillBootstrapError("pinned cc-1c-skills archive is not a valid gzip tar") from exc

    with bundle:
        for member in bundle:
            relative = _member_relative_path(member.name)
            if relative is None or not _should_materialize(relative):
                continue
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
                raise SkillBootstrapError(f"archive member size changed while reading: {relative.as_posix()}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if any(relative == prefix or relative.is_relative_to(prefix) for prefix in _SKILL_PREFIXES):
                saw_skill_root = True

    if not saw_skill_root:
        raise SkillBootstrapError("pinned archive contains no supported skill root")


def _member_relative_path(name: str) -> PurePosixPath | None:
    raw = PurePosixPath(name.replace("\\", "/"))
    if raw.is_absolute() or ".." in raw.parts or len(raw.parts) < 2:
        raise SkillBootstrapError(f"unsafe archive path: {name!r}")
    relative = PurePosixPath(*raw.parts[1:])
    if str(relative) == ".":
        return None
    return relative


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
