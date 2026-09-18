from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_EFFECTIVE_MANIFEST_SCHEMA_VERSION = 1
_OWNERSHIP_MARKER = ".onec-ai-effective-extensions"
_OWNERSHIP_VALUE = "onec-ai-effective-extensions-v1\n"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_FINGERPRINT_ENTRIES = 100_000
_MAX_FINGERPRINT_BYTES = 4 * 1024 * 1024 * 1024
_HASH_CHUNK_BYTES = 1024 * 1024
_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PROVENANCE_IDENTITY = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9._:+-]{0,255}")
_EXTENSION_KEYS = frozenset(
    {
        "name",
        "source_root",
        "source_origin",
        "source_revision",
        "source_fingerprint",
        "active",
        "safe_mode",
    }
)
_EXISTING_EXTENSION_TARGET_KEYS = frozenset(
    {"extension_name", "expected_source_fingerprint"}
)


class EffectiveConfigurationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ExistingExtensionInput:
    """Immutable local input for one pre-existing 1C configuration extension."""

    name: str
    source_root: Path
    source_origin: str
    source_revision: str
    active: bool = True
    safe_mode: bool = True
    source_fingerprint: str | None = None

    def __post_init__(self) -> None:
        name = self.name.strip()
        if _IDENTIFIER.fullmatch(name) is None:
            raise EffectiveConfigurationError("extension name must be one safe 1C identifier")
        origin = _provenance_identity(self.source_origin, "extension source origin")
        revision = _provenance_identity(self.source_revision, "extension source revision")
        if not isinstance(self.active, bool) or not isinstance(self.safe_mode, bool):
            raise EffectiveConfigurationError(
                "extension active and safe_mode facts must be booleans"
            )
        if not self.active:
            raise EffectiveConfigurationError(
                "inactive pre-existing extensions are not yet authoritatively restorable"
            )
        if not self.safe_mode:
            raise EffectiveConfigurationError(
                "pre-existing extension safe mode cannot be disabled by this runtime"
            )
        root = Path(os.path.realpath(os.path.abspath(self.source_root)))
        actual = source_tree_fingerprint(root)
        expected = actual if self.source_fingerprint is None else _digest(self.source_fingerprint)
        if actual != expected:
            raise EffectiveConfigurationError(f"extension source fingerprint mismatch for {name}")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "source_root", root)
        object.__setattr__(self, "source_origin", origin)
        object.__setattr__(self, "source_revision", revision)
        object.__setattr__(self, "source_fingerprint", actual)

    def manifest_payload(self) -> dict[str, object]:
        fingerprint = self.source_fingerprint
        if fingerprint is None:
            raise EffectiveConfigurationError("extension source fingerprint is unavailable")
        return {
            "name": self.name,
            "source_origin": self.source_origin,
            "source_revision": self.source_revision,
            "source_fingerprint": fingerprint,
            "active": self.active,
            "safe_mode": self.safe_mode,
        }


@dataclass(frozen=True, slots=True)
class ExistingExtensionMutationTarget:
    """Trusted operator selection of one immutable effective extension as mutation target."""

    extension_name: str
    expected_source_fingerprint: str

    def __post_init__(self) -> None:
        name = self.extension_name.strip()
        if _IDENTIFIER.fullmatch(name) is None:
            raise EffectiveConfigurationError(
                "existing extension mutation target name must be one safe 1C identifier"
            )
        object.__setattr__(self, "extension_name", name)
        object.__setattr__(
            self,
            "expected_source_fingerprint",
            _digest(self.expected_source_fingerprint),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "extension_name": self.extension_name,
            "expected_source_fingerprint": self.expected_source_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class EffectiveConfigurationManifest:
    base_source_origin: str
    base_source_revision: str
    extensions: tuple[ExistingExtensionInput, ...] = ()
    schema_version: int = _EFFECTIVE_MANIFEST_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _EFFECTIVE_MANIFEST_SCHEMA_VERSION:
            raise EffectiveConfigurationError(
                "unsupported effective configuration manifest schema version"
            )
        origin = _provenance_identity(
            self.base_source_origin,
            "effective configuration base source origin",
        )
        revision = _provenance_identity(
            self.base_source_revision,
            "effective configuration base source revision",
        )
        normalized = normalize_existing_extensions(self.extensions)
        object.__setattr__(self, "base_source_origin", origin)
        object.__setattr__(self, "base_source_revision", revision)
        object.__setattr__(self, "extensions", normalized)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "base": {
                "source_origin": self.base_source_origin,
                "source_revision": self.base_source_revision,
            },
            "extensions": [item.manifest_payload() for item in self.extensions],
        }

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def normalize_existing_extensions(
    extensions: tuple[ExistingExtensionInput, ...],
) -> tuple[ExistingExtensionInput, ...]:
    if not isinstance(extensions, tuple):
        raise EffectiveConfigurationError("pre-existing extensions must be a tuple")
    by_name: dict[str, ExistingExtensionInput] = {}
    for item in extensions:
        if not isinstance(item, ExistingExtensionInput):
            raise EffectiveConfigurationError("pre-existing extensions contain an invalid value")
        key = item.name.casefold()
        if key in by_name:
            raise EffectiveConfigurationError(f"duplicate pre-existing extension name: {item.name}")
        by_name[key] = item
    ordered = tuple(sorted(by_name.values(), key=lambda item: (item.name.casefold(), item.name)))
    for index, left in enumerate(ordered):
        for right in ordered[index + 1 :]:
            if _paths_overlap(left.source_root, right.source_root):
                raise EffectiveConfigurationError(
                    "pre-existing extension source roots must not overlap"
                )
    return ordered


def parse_existing_extensions(
    raw: object,
    *,
    base: Path,
) -> tuple[ExistingExtensionInput, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise EffectiveConfigurationError("preexisting_extensions must be an array")
    items: list[ExistingExtensionInput] = []
    for value in raw:
        if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
            raise EffectiveConfigurationError("preexisting_extensions entries must be objects")
        unknown = sorted(set(value) - _EXTENSION_KEYS)
        if unknown:
            raise EffectiveConfigurationError(f"unknown pre-existing extension fields: {unknown}")
        name = _required_string(value, "name")
        origin = _required_string(value, "source_origin")
        revision = _required_string(value, "source_revision")
        root = _path(value, "source_root", base=base)
        fingerprint = value.get("source_fingerprint")
        if fingerprint is not None and (
            not isinstance(fingerprint, str)
            or _SHA256.fullmatch(fingerprint.strip().casefold()) is None
        ):
            raise EffectiveConfigurationError(
                "source_fingerprint must be a lowercase SHA-256 or null"
            )
        active = value.get("active", True)
        safe_mode = value.get("safe_mode", True)
        if not isinstance(active, bool) or not isinstance(safe_mode, bool):
            raise EffectiveConfigurationError(
                "extension active and safe_mode facts must be booleans"
            )
        items.append(
            ExistingExtensionInput(
                name=name,
                source_root=root,
                source_origin=origin,
                source_revision=revision,
                active=active,
                safe_mode=safe_mode,
                source_fingerprint=None if fingerprint is None else fingerprint,
            )
        )
    return normalize_existing_extensions(tuple(items))


def parse_existing_extension_mutation_target(
    raw: object,
) -> ExistingExtensionMutationTarget | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise EffectiveConfigurationError(
            "existing_extension_mutation_target must be an object or null"
        )
    unknown = sorted(set(raw) - _EXISTING_EXTENSION_TARGET_KEYS)
    missing = sorted(_EXISTING_EXTENSION_TARGET_KEYS - set(raw))
    if unknown or missing:
        raise EffectiveConfigurationError(
            "existing_extension_mutation_target must contain exactly "
            "extension_name and expected_source_fingerprint"
        )
    name = raw["extension_name"]
    fingerprint = raw["expected_source_fingerprint"]
    if not isinstance(name, str) or not isinstance(fingerprint, str):
        raise EffectiveConfigurationError(
            "existing_extension_mutation_target fields must be strings"
        )
    return ExistingExtensionMutationTarget(name, fingerprint)


def resolve_existing_extension_mutation_target(
    target: ExistingExtensionMutationTarget,
    extensions: tuple[ExistingExtensionInput, ...],
) -> ExistingExtensionInput:
    if not isinstance(target, ExistingExtensionMutationTarget):
        raise TypeError("target must be an ExistingExtensionMutationTarget")
    normalized = normalize_existing_extensions(extensions)
    matches = tuple(
        item for item in normalized if item.name.casefold() == target.extension_name.casefold()
    )
    if len(matches) != 1:
        raise EffectiveConfigurationError(
            f"selected existing extension is not present in the effective manifest: "
            f"{target.extension_name}"
        )
    selected = matches[0]
    fingerprint = selected.source_fingerprint
    if fingerprint is None or fingerprint != target.expected_source_fingerprint:
        raise EffectiveConfigurationError(
            f"selected existing extension fingerprint mismatch: {selected.name}"
        )
    if not selected.active or not selected.safe_mode:
        raise EffectiveConfigurationError(
            f"selected existing extension has unsupported attachment state: {selected.name}"
        )
    return selected


def prepare_existing_extension_snapshot(
    extensions: tuple[ExistingExtensionInput, ...],
    destination: Path,
) -> tuple[ExistingExtensionInput, ...]:
    normalized = normalize_existing_extensions(extensions)
    if not normalized:
        return ()
    root = Path(os.path.abspath(destination))
    if root.exists() or root.is_symlink():
        raise EffectiveConfigurationError("effective extension snapshot destination already exists")
    if not _real_directory(root.parent):
        raise EffectiveConfigurationError("effective extension snapshot parent is unavailable")
    root.mkdir()
    try:
        (root / _OWNERSHIP_MARKER).write_text(_OWNERSHIP_VALUE, encoding="ascii")
        layer_root = root / "Extensions"
        layer_root.mkdir()
        prepared: list[ExistingExtensionInput] = []
        for item in normalized:
            target = layer_root / item.name
            _copy_tree(item.source_root, target)
            prepared.append(
                ExistingExtensionInput(
                    item.name,
                    target,
                    item.source_origin,
                    item.source_revision,
                    item.active,
                    item.safe_mode,
                    item.source_fingerprint,
                )
            )
        return tuple(prepared)
    except BaseException:
        if _owned_snapshot(root):
            shutil.rmtree(root)
        raise


def reopen_existing_extension_snapshot(
    extensions: tuple[ExistingExtensionInput, ...],
    destination: Path,
) -> tuple[ExistingExtensionInput, ...]:
    normalized = normalize_existing_extensions(extensions)
    if not normalized:
        if Path(destination).exists():
            raise EffectiveConfigurationError(
                "unexpected effective extension snapshot exists for an empty manifest"
            )
        return ()
    root = Path(os.path.abspath(destination))
    if not _owned_snapshot(root):
        raise EffectiveConfigurationError(
            "effective extension snapshot ownership marker is missing or invalid"
        )
    _validate_tree_without_links(root)
    layer_root = root / "Extensions"
    if not _real_directory(layer_root):
        raise EffectiveConfigurationError("effective extension layer root is unavailable")
    expected = {item.name for item in normalized}
    actual = {item.name for item in layer_root.iterdir()}
    if actual != expected:
        raise EffectiveConfigurationError(
            "effective extension snapshot set differs from configured manifest"
        )
    prepared: list[ExistingExtensionInput] = []
    for item in normalized:
        prepared.append(
            ExistingExtensionInput(
                item.name,
                layer_root / item.name,
                item.source_origin,
                item.source_revision,
                item.active,
                item.safe_mode,
                item.source_fingerprint,
            )
        )
    return tuple(prepared)


def cleanup_existing_extension_snapshot(destination: Path) -> None:
    root = Path(os.path.abspath(destination))
    if not root.exists():
        return
    if not _owned_snapshot(root):
        raise EffectiveConfigurationError(
            "refusing cleanup of an unowned effective extension snapshot"
        )
    _validate_tree_without_links(root)
    shutil.rmtree(root)


def source_tree_fingerprint(
    root: Path,
    *,
    cancelled: Callable[[], bool] | None = None,
    max_entries: int = _MAX_FINGERPRINT_ENTRIES,
    max_bytes: int = _MAX_FINGERPRINT_BYTES,
) -> str:
    if max_entries < 1 or max_bytes < 1:
        raise EffectiveConfigurationError("extension fingerprint bounds must be positive")
    source = Path(os.path.realpath(os.path.abspath(root)))
    if not _real_directory(source):
        raise EffectiveConfigurationError(
            f"extension source root must be an existing real directory: {source}"
        )
    records: list[str] = []
    entries_seen = 0
    bytes_seen = 0
    pending = [source]
    while pending:
        _raise_if_fingerprint_cancelled(cancelled)
        directory = pending.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
        except OSError as exc:
            raise EffectiveConfigurationError("extension source tree cannot be read") from exc
        for entry in entries:
            _raise_if_fingerprint_cancelled(cancelled)
            entries_seen += 1
            if entries_seen > max_entries:
                raise EffectiveConfigurationError(
                    "extension source tree exceeds fingerprint entry limit"
                )
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise EffectiveConfigurationError("extension source entry cannot be read") from exc
            path = Path(entry.path)
            relative = path.relative_to(source).as_posix()
            if _link_like(info):
                raise EffectiveConfigurationError(
                    "extension source tree contains a link/reparse point"
                )
            if stat.S_ISDIR(info.st_mode):
                records.append(f"D|{relative}")
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                length = 0
                try:
                    with path.open("rb") as stream:
                        while chunk := stream.read(_HASH_CHUNK_BYTES):
                            _raise_if_fingerprint_cancelled(cancelled)
                            length += len(chunk)
                            bytes_seen += len(chunk)
                            if bytes_seen > max_bytes:
                                raise EffectiveConfigurationError(
                                    "extension source tree exceeds fingerprint byte limit"
                                )
                            digest.update(chunk)
                except OSError as exc:
                    raise EffectiveConfigurationError(
                        "extension source file cannot be read"
                    ) from exc
                if length != info.st_size:
                    raise EffectiveConfigurationError(
                        "extension source file changed during fingerprinting"
                    )
                records.append(f"F|{relative}|{length}|{digest.hexdigest()}")
            else:
                raise EffectiveConfigurationError("extension source tree contains a non-file entry")
    _raise_if_fingerprint_cancelled(cancelled)
    payload = "\n".join(sorted(records)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _raise_if_fingerprint_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise EffectiveConfigurationError("extension source fingerprinting was cancelled")


def _copy_tree(source: Path, destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise EffectiveConfigurationError("extension snapshot layer already exists")
    destination.mkdir()
    try:
        for current, directories, filenames in os.walk(source, followlinks=False):
            current_path = Path(current)
            current_info = current_path.lstat()
            if _link_like(current_info):
                raise EffectiveConfigurationError(
                    "extension source tree contains a link/reparse point"
                )
            relative = current_path.relative_to(source)
            target_dir = destination / relative
            for name in list(directories):
                child = current_path / name
                info = child.lstat()
                if _link_like(info) or not stat.S_ISDIR(info.st_mode):
                    raise EffectiveConfigurationError(
                        "extension source tree contains an unsafe directory"
                    )
                (target_dir / name).mkdir()
            for name in filenames:
                child = current_path / name
                info = child.lstat()
                if _link_like(info) or not stat.S_ISREG(info.st_mode):
                    raise EffectiveConfigurationError(
                        "extension source tree contains an unsafe file"
                    )
                target = target_dir / name
                with child.open("rb") as source_stream, target.open("xb") as target_stream:
                    while chunk := source_stream.read(_HASH_CHUNK_BYTES):
                        target_stream.write(chunk)
                    target_stream.flush()
                    os.fsync(target_stream.fileno())
    except BaseException:
        if destination.exists():
            shutil.rmtree(destination)
        raise


def _validate_tree_without_links(root: Path) -> None:
    pending = [root]
    while pending:
        directory = pending.pop()
        if not _real_directory(directory):
            raise EffectiveConfigurationError(
                "effective extension snapshot contains an unsafe directory"
            )
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if _link_like(info):
                    raise EffectiveConfigurationError(
                        "effective extension snapshot contains a link/reparse point"
                    )
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif not stat.S_ISREG(info.st_mode):
                    raise EffectiveConfigurationError(
                        "effective extension snapshot contains a non-file entry"
                    )


def _owned_snapshot(root: Path) -> bool:
    if not _real_directory(root):
        return False
    marker = root / _OWNERSHIP_MARKER
    try:
        info = marker.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and not _link_like(info)
            and marker.read_text(encoding="ascii") == _OWNERSHIP_VALUE
        )
    except (OSError, UnicodeError):
        return False


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _paths_overlap(left: Path, right: Path) -> bool:
    left_real = Path(os.path.realpath(os.path.abspath(left)))
    right_real = Path(os.path.realpath(os.path.abspath(right)))
    return (
        left_real == right_real
        or left_real in right_real.parents
        or right_real in left_real.parents
    )


def _provenance_identity(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise EffectiveConfigurationError(f"{label} must be a string")
    normalized = value.strip()
    if _PROVENANCE_IDENTITY.fullmatch(normalized) is None:
        raise EffectiveConfigurationError(
            f"{label} must be a bounded opaque identity without paths or credentials"
        )
    return normalized


def _digest(value: str) -> str:
    normalized = value.strip().casefold()
    if _SHA256.fullmatch(normalized) is None:
        raise EffectiveConfigurationError("source fingerprint must be a lowercase SHA-256")
    return normalized


def _required_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise EffectiveConfigurationError(f"{key} must be a non-empty string")
    return value.strip()


def _path(payload: dict[str, Any], key: str, *, base: Path) -> Path:
    raw = payload.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise EffectiveConfigurationError(f"{key} must be a non-empty path string")
    path = Path(raw)
    if not path.is_absolute():
        path = base / path
    return Path(os.path.abspath(path))


__all__ = [
    "EffectiveConfigurationError",
    "EffectiveConfigurationManifest",
    "ExistingExtensionInput",
    "cleanup_existing_extension_snapshot",
    "normalize_existing_extensions",
    "parse_existing_extensions",
    "prepare_existing_extension_snapshot",
    "reopen_existing_extension_snapshot",
    "source_tree_fingerprint",
]
