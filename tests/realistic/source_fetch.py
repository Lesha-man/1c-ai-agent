from __future__ import annotations

import hashlib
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


def fetch_pinned_source(
    repository: str,
    revision: str,
    destination: Path,
    *,
    source_subdir: str,
    omitted_source_paths: tuple[str, ...],
    omitted_archive_blobs: dict[str, str],
) -> Path:
    repository = "/".join(_validated_repository(repository))
    revision = _validated_revision(revision)
    source_subdir = _validated_relative_path(source_subdir, "source subdirectory")
    omitted_source_paths = _validated_omitted_paths(omitted_source_paths)
    omitted_archive_blobs = _validated_blob_map(omitted_archive_blobs)
    destination = Path(destination)
    if destination.exists():
        raise RealisticSourceFetchError(
            f"realistic source destination already exists: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="realistic-source-", dir=destination.parent
    ) as temporary:
        archive = Path(temporary) / "source.zip"
        stage = Path(temporary) / "source"
        _download_archive(source_archive_url(repository, revision), archive)
        extract_sanitized_source_archive(
            archive,
            stage,
            source_subdir=source_subdir,
            omitted_source_paths=omitted_source_paths,
            omitted_archive_blobs=omitted_archive_blobs,
        )
        stage.replace(destination)
    return destination.resolve()


def extract_source_archive(archive: Path, destination: Path) -> Path:
    archive = Path(archive)
    destination = Path(destination)
    if destination.exists():
        raise RealisticSourceFetchError(
            f"realistic source destination already exists: {destination}"
        )
    with zipfile.ZipFile(archive, metadata_encoding="utf-8") as source_zip:
        members = _validated_members(source_zip)
        _extract_members(source_zip, members, destination, ())
    return destination


def extract_sanitized_source_archive(
    archive: Path,
    destination: Path,
    *,
    source_subdir: str,
    omitted_source_paths: tuple[str, ...],
    omitted_archive_blobs: dict[str, str],
) -> Path:
    archive = Path(archive)
    destination = Path(destination)
    if destination.exists():
        raise RealisticSourceFetchError(
            f"realistic source destination already exists: {destination}"
        )
    source_subdir = _validated_relative_path(source_subdir, "source subdirectory")
    omitted_source_paths = _validated_omitted_paths(omitted_source_paths)
    omitted_archive_blobs = _validated_blob_map(omitted_archive_blobs)
    source_parts = PurePosixPath(source_subdir).parts
    omitted_parts = tuple(PurePosixPath(path).parts for path in omitted_source_paths)

    with zipfile.ZipFile(archive, metadata_encoding="utf-8") as source_zip:
        members = _validated_members(source_zip)
        _verify_omitted_blobs(
            source_zip,
            members,
            source_parts,
            omitted_parts,
            omitted_archive_blobs,
        )
        checkout_omissions = tuple((*source_parts, *path) for path in omitted_parts)
        _extract_members(source_zip, members, destination, checkout_omissions)
    return destination


def _verify_omitted_blobs(
    source_zip: zipfile.ZipFile,
    members: tuple[tuple[zipfile.ZipInfo, tuple[str, ...]], ...],
    source_parts: tuple[str, ...],
    omitted_parts: tuple[tuple[str, ...], ...],
    expected_blobs: dict[str, str],
) -> None:
    actual: dict[str, str] = {}
    for info, relative_parts in members:
        if info.is_dir() or relative_parts[: len(source_parts)] != source_parts:
            continue
        source_relative = relative_parts[len(source_parts) :]
        if not _path_is_omitted(source_relative, omitted_parts):
            continue
        path = PurePosixPath(*source_relative).as_posix()
        actual[path] = _zip_blob_sha(source_zip, info)
    if set(actual) != set(expected_blobs):
        raise RealisticSourceFetchError(
            "source archive sanitization members disagree with the manifest"
        )
    for path, expected in expected_blobs.items():
        if actual[path] != expected:
            raise RealisticSourceFetchError(
                f"source archive sanitization blob disagrees with the manifest: {path}"
            )


def _zip_blob_sha(source_zip: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    digest = hashlib.sha1(usedforsecurity=False)
    digest.update(b"blob " + str(info.file_size).encode("ascii") + b"\x00")
    total = 0
    with source_zip.open(info, "r") as source:
        while chunk := source.read(_COPY_CHUNK_BYTES):
            total += len(chunk)
            digest.update(chunk)
    if total != info.file_size:
        raise RealisticSourceFetchError(
            f"source archive member size changed: {info.filename}"
        )
    return digest.hexdigest()


def _extract_members(
    source_zip: zipfile.ZipFile,
    members: tuple[tuple[zipfile.ZipInfo, tuple[str, ...]], ...],
    destination: Path,
    omitted_paths: tuple[tuple[str, ...], ...],
) -> None:
    destination.mkdir(parents=True)
    try:
        for info, relative_parts in members:
            if not relative_parts or _path_is_omitted(relative_parts, omitted_paths):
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


def _path_is_omitted(
    relative_parts: tuple[str, ...],
    omitted_paths: tuple[tuple[str, ...], ...],
) -> bool:
    return any(relative_parts[: len(path)] == path for path in omitted_paths)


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
            raise RealisticSourceFetchError(f"source archive contains an unsafe path: {raw_name}")
        if any(":" in part for part in parts):
            raise RealisticSourceFetchError(
                f"source archive contains a Windows-unsafe path: {raw_name}"
            )

        mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if file_type == stat.S_IFLNK:
            raise RealisticSourceFetchError(f"source archive contains a symbolic link: {raw_name}")
        if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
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


def _validated_omitted_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    validated = tuple(
        _validated_relative_path(path, "source sanitization path") for path in paths
    )
    if len(set(validated)) != len(validated):
        raise RealisticSourceFetchError("source sanitization paths must be unique")
    return validated


def _validated_blob_map(blobs: dict[str, str]) -> dict[str, str]:
    if not blobs:
        raise RealisticSourceFetchError("source sanitization blobs must not be empty")
    return {
        _validated_relative_path(path, "source sanitization blob path"): _validated_sha(
            sha, "source sanitization blob SHA"
        )
        for path, sha in blobs.items()
    }


def _validated_relative_path(value: str, label: str) -> str:
    if not value or "\\" in value or "\x00" in value or ":" in value:
        raise RealisticSourceFetchError(f"{label} must be a normalized relative path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or path.as_posix() != value
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise RealisticSourceFetchError(f"{label} must be a normalized relative path")
    return value


def _validated_sha(value: str, label: str) -> str:
    if len(value) != 40 or any(char not in "0123456789abcdef" for char in value):
        raise RealisticSourceFetchError(f"{label} must be a full lowercase Git SHA")
    return value


def _download_archive(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    total = 0
    try:
        with (
            urllib.request.urlopen(request, timeout=120) as response,
            destination.open("xb") as output,
        ):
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
        raise RealisticSourceFetchError("source repository must be a GitHub owner/repository slug")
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
    "extract_sanitized_source_archive",
    "extract_source_archive",
    "fetch_pinned_source",
    "source_archive_url",
]
