from __future__ import annotations

import shutil
import stat
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_EXPANDED_BYTES = 1024 * 1024 * 1024
_COPY_CHUNK_BYTES = 1024 * 1024
_USER_AGENT = "1c-ai-agent-realistic-source-fetch/1"


class RealisticSourceFetchError(ValueError):
    """Raised when a pinned source archive cannot be fetched safely."""


def source_archive_url(repository: str, revision: str) -> str:
    owner, name = _validated_repository(repository)
    revision = _validated_revision(revision)
    return f"https://codeload.github.com/{owner}/{name}/zip/{revision}"


def fetch_pinned_source(repository: str, revision: str, destination: Path) -> Path:
    destination = Path(destination)
    if destination.exists():
        raise RealisticSourceFetchError(
            f"realistic source destination already exists: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = source_archive_url(repository, revision)

    with tempfile.TemporaryDirectory(
        prefix="realistic-source-", dir=destination.parent
    ) as temporary:
        archive = Path(temporary) / "source.zip"
        stage = Path(temporary) / "source"
        _download_archive(url, archive)
        extract_source_archive(archive, stage)
        stage.replace(destination)
    return destination.resolve()


def extract_source_archive(archive: Path, destination: Path) -> Path:
    archive = Path(archive)
    destination = Path(destination)
    if destination.exists():
        raise RealisticSourceFetchError(
            f"realistic source destination already exists: {destination}"
        )

    with zipfile.ZipFile(archive) as source_zip:
        members = _validated_members(source_zip)
        destination.mkdir(parents=True)
        try:
            for info, relative_parts in members:
                if not relative_parts:
                    continue
                target = destination.joinpath(*relative_parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with source_zip.open(info, "r") as source, target.open("xb") as sink:
                    shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            raise
    return destination


def _validated_members(
    source_zip: zipfile.ZipFile,
) -> tuple[tuple[zipfile.ZipInfo, tuple[str, ...]], ...]:
    validated: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    roots: set[str] = set()
    seen: set[tuple[str, ...]] = set()
    expanded_bytes = 0

    for info in source_zip.infolist():
        raw_name = info.filename
        if not raw_name or "\x00" in raw_name or "\\" in raw_name:
            raise RealisticSourceFetchError("source archive contains an invalid path")
        path = PurePosixPath(raw_name)
        parts = path.parts
        if path.is_absolute() or not parts or any(part in {"", ".", ".."} for part in parts):
            raise RealisticSourceFetchError(
                f"source archive contains an unsafe path: {raw_name}"
            )
        if any(":" in part for part in parts):
            raise RealisticSourceFetchError(
                f"source archive contains a Windows-unsafe path: {raw_name}"
            )

        mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if file_type == stat.S_IFLNK:
            raise RealisticSourceFetchError(
                f"source archive contains a symbolic link: {raw_name}"
            )
        allowed_types = {0, stat.S_IFREG, stat.S_IFDIR}
        if file_type not in allowed_types:
            raise RealisticSourceFetchError(
                f"source archive contains an unsupported entry: {raw_name}"
            )

        roots.add(parts[0])
        relative_parts = tuple(parts[1:])
        if relative_parts:
            normalized = tuple(part.casefold() for part in relative_parts)
            if normalized in seen:
                raise RealisticSourceFetchError(
                    f"source archive contains a colliding path: {raw_name}"
                )
            seen.add(normalized)
        if not info.is_dir():
            expanded_bytes += info.file_size
            if expanded_bytes > _MAX_EXPANDED_BYTES:
                raise RealisticSourceFetchError("source archive expands beyond the safety limit")
        validated.append((info, relative_parts))

    if len(roots) != 1:
        raise RealisticSourceFetchError(
            "source archive must contain exactly one top-level directory"
        )
    return tuple(validated)


def _download_archive(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            with destination.open("xb") as output:
                while chunk := response.read(_COPY_CHUNK_BYTES):
                    total += len(chunk)
                    if total > _MAX_ARCHIVE_BYTES:
                        raise RealisticSourceFetchError(
                            "source archive download exceeds the safety limit"
                        )
                    output.write(chunk)
    except OSError as exc:
        raise RealisticSourceFetchError("failed to download pinned source archive") from exc


def _validated_repository(repository: str) -> tuple[str, str]:
    parts = repository.split("/")
    if len(parts) != 2 or any(not _safe_slug(part) for part in parts):
        raise RealisticSourceFetchError(
            "source repository must be a GitHub owner/repository slug"
        )
    return parts[0], parts[1]


def _safe_slug(value: str) -> bool:
    return bool(value) and all(char.isalnum() or char in "-_." for char in value)


def _validated_revision(revision: str) -> str:
    if len(revision) != 40 or any(char not in "0123456789abcdef" for char in revision):
        raise RealisticSourceFetchError(
            "source revision must be a full lowercase Git commit SHA"
        )
    return revision


__all__ = [
    "RealisticSourceFetchError",
    "extract_source_archive",
    "fetch_pinned_source",
    "source_archive_url",
]
