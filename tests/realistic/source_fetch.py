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
    replaced_source_blobs: dict[str, tuple[str, str]],
    replacement_payload: bytes,
    text_replacements: dict[str, tuple[str, str, str]] | None = None,
) -> Path:
    repository = "/".join(_validated_repository(repository))
    revision = _validated_revision(revision)
    source_subdir = _validated_relative_path(source_subdir, "source subdirectory")
    binary_replacements = _validated_replacements(replaced_source_blobs, replacement_payload)
    text_replacements = _validated_text_replacements(text_replacements or {})
    _validate_disjoint_paths(binary_replacements, text_replacements)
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
            replaced_source_blobs=binary_replacements,
            replacement_payload=replacement_payload,
            text_replacements=text_replacements,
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
        _extract_members(source_zip, members, destination, {}, b"", {})
    return destination


def extract_sanitized_source_archive(
    archive: Path,
    destination: Path,
    *,
    source_subdir: str,
    replaced_source_blobs: dict[str, tuple[str, str]],
    replacement_payload: bytes,
    text_replacements: dict[str, tuple[str, str, str]] | None = None,
) -> Path:
    archive = Path(archive)
    destination = Path(destination)
    if destination.exists():
        raise RealisticSourceFetchError(
            f"realistic source destination already exists: {destination}"
        )
    source_subdir = _validated_relative_path(source_subdir, "source subdirectory")
    binary_replacements = _validated_replacements(replaced_source_blobs, replacement_payload)
    text_replacements = _validated_text_replacements(text_replacements or {})
    _validate_disjoint_paths(binary_replacements, text_replacements)
    source_parts = PurePosixPath(source_subdir).parts
    binary_by_parts = {
        (*source_parts, *PurePosixPath(path).parts): values
        for path, values in binary_replacements.items()
    }
    text_by_parts = {
        (*source_parts, *PurePosixPath(path).parts): values
        for path, values in text_replacements.items()
    }

    with zipfile.ZipFile(archive, metadata_encoding="utf-8") as source_zip:
        members = _validated_members(source_zip)
        _verify_source_blobs(
            source_zip,
            members,
            source_parts,
            binary_replacements,
            text_replacements,
        )
        _extract_members(
            source_zip,
            members,
            destination,
            binary_by_parts,
            replacement_payload,
            text_by_parts,
        )
    return destination


def _verify_source_blobs(
    source_zip: zipfile.ZipFile,
    members: tuple[tuple[zipfile.ZipInfo, tuple[str, ...]], ...],
    source_parts: tuple[str, ...],
    binary_replacements: dict[str, tuple[str, str]],
    text_replacements: dict[str, tuple[str, str, str]],
) -> None:
    expected = {
        **{path: values[0] for path, values in binary_replacements.items()},
        **{path: values[0] for path, values in text_replacements.items()},
    }
    actual: dict[str, str] = {}
    for info, relative_parts in members:
        if info.is_dir() or relative_parts[: len(source_parts)] != source_parts:
            continue
        source_relative = relative_parts[len(source_parts) :]
        path = PurePosixPath(*source_relative).as_posix()
        if path in expected:
            actual[path] = _zip_blob_sha(source_zip, info)
    if set(actual) != set(expected):
        raise RealisticSourceFetchError(
            "source archive sanitization members disagree with the manifest"
        )
    for path, expected_upstream in expected.items():
        if actual[path] != expected_upstream:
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
        raise RealisticSourceFetchError(f"source archive member size changed: {info.filename}")
    return digest.hexdigest()


def _extract_members(
    source_zip: zipfile.ZipFile,
    members: tuple[tuple[zipfile.ZipInfo, tuple[str, ...]], ...],
    destination: Path,
    binary_replacements: dict[tuple[str, ...], tuple[str, str]],
    replacement_payload: bytes,
    text_replacements: dict[tuple[str, ...], tuple[str, str, str]],
) -> None:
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
            if relative_parts in binary_replacements:
                with target.open("xb") as sink:
                    sink.write(replacement_payload)
                continue
            text_spec = text_replacements.get(relative_parts)
            if text_spec is not None:
                _, before, after = text_spec
                original = source_zip.read(info)
                before_bytes = before.encode("utf-8")
                after_bytes = after.encode("utf-8")
                if original.count(before_bytes) != 1 or after_bytes in original:
                    raise RealisticSourceFetchError(
                        f"source text sanitization seed is ambiguous: {info.filename}"
                    )
                sanitized = original.replace(before_bytes, after_bytes, 1)
                with target.open("xb") as sink:
                    sink.write(sanitized)
                continue
            with source_zip.open(info, "r") as source, target.open("xb") as sink:
                shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise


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


def _validated_replacements(
    replacements: dict[str, tuple[str, str]],
    replacement_payload: bytes,
) -> dict[str, tuple[str, str]]:
    if not replacements:
        raise RealisticSourceFetchError("source replacement blobs must not be empty")
    if not replacement_payload:
        raise RealisticSourceFetchError("source replacement payload must not be empty")
    expected_replacement = _blob_sha(replacement_payload)
    validated: dict[str, tuple[str, str]] = {}
    seen_casefold: set[str] = set()
    for path, values in replacements.items():
        if not isinstance(values, tuple) or len(values) != 2:
            raise RealisticSourceFetchError(
                "source replacement blob identities must be upstream/replacement SHA pairs"
            )
        upstream, replacement = values
        normalized = _validated_relative_path(path, "source replacement path")
        folded = normalized.casefold()
        if folded in seen_casefold:
            raise RealisticSourceFetchError(
                "source replacement paths must not collide case-insensitively"
            )
        seen_casefold.add(folded)
        upstream = _validated_sha(upstream, "source upstream blob SHA")
        replacement = _validated_sha(replacement, "source replacement blob SHA")
        if replacement != expected_replacement:
            raise RealisticSourceFetchError(
                f"source replacement payload disagrees with the manifest: {normalized}"
            )
        validated[normalized] = (upstream, replacement)
    return validated


def _validated_text_replacements(
    replacements: dict[str, tuple[str, str, str]],
) -> dict[str, tuple[str, str, str]]:
    validated: dict[str, tuple[str, str, str]] = {}
    seen_casefold: set[str] = set()
    for path, values in replacements.items():
        if not isinstance(values, tuple) or len(values) != 3:
            raise RealisticSourceFetchError(
                "source text replacement must be an upstream SHA/before/after triple"
            )
        upstream, before, after = values
        normalized = _validated_relative_path(path, "source text replacement path")
        folded = normalized.casefold()
        if folded in seen_casefold:
            raise RealisticSourceFetchError(
                "source text replacement paths must not collide case-insensitively"
            )
        seen_casefold.add(folded)
        upstream = _validated_sha(upstream, "source text upstream blob SHA")
        if not before or not after or before == after:
            raise RealisticSourceFetchError(
                f"source text replacement must change a non-empty seed: {normalized}"
            )
        before.encode("utf-8")
        after.encode("utf-8")
        validated[normalized] = (upstream, before, after)
    return validated


def _validate_disjoint_paths(
    binary_replacements: dict[str, tuple[str, str]],
    text_replacements: dict[str, tuple[str, str, str]],
) -> None:
    binary = {path.casefold() for path in binary_replacements}
    text = {path.casefold() for path in text_replacements}
    if binary & text:
        raise RealisticSourceFetchError(
            "binary and text source sanitization paths must not overlap"
        )


def _blob_sha(data: bytes) -> str:
    header = b"blob " + str(len(data)).encode("ascii") + b"\x00"
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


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
        raise RealisticSourceFetchError("source revision must be a full lowercase Git commit SHA")
    return revision


__all__ = [
    "RealisticSourceFetchError",
    "extract_sanitized_source_archive",
    "extract_source_archive",
    "fetch_pinned_source",
    "source_archive_url",
]
