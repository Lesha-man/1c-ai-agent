from __future__ import annotations

import hashlib
import stat
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, cast

from .pack import RealisticPackError, load_manifest, safe_relative_path, validate_source_checkout


def git_blob_sha(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RealisticPackError(f"cannot hash realistic source file: {path}") from exc
    return _git_object_sha(b"blob", data)


def git_tree_sha(
    root: Path,
    *,
    virtual_entries: tuple[tuple[str, str, str], ...] = (),
) -> str:
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise RealisticPackError(f"cannot resolve realistic source tree: {root}") from exc
    if not root.is_dir() or root.is_symlink():
        raise RealisticPackError("realistic Git tree root must be a real directory")
    virtual_by_parent = _virtual_entries_by_parent(virtual_entries)
    return _git_tree_sha(root, (), virtual_by_parent)


def attest_source_checkout(checkout_root: Path) -> Path:
    manifest = load_manifest()
    source = _mapping(manifest.get("source"), "source")
    expected_tree = _sha(source.get("source_tree"), "source.source_tree")
    expected_license = _sha(source.get("license_blob"), "source.license_blob")
    source_root = validate_source_checkout(checkout_root)
    virtual_entries, omitted = _sanitization(source)

    actual_tree = git_tree_sha(source_root, virtual_entries=virtual_entries)
    if actual_tree != expected_tree:
        raise RealisticPackError("realistic source subtree disagrees with pinned Git tree")
    for relative in omitted:
        candidate = source_root / relative
        if candidate.exists() or candidate.is_symlink():
            raise RealisticPackError(
                f"realistic source sanitization path was materialized: {relative}"
            )
    license_path = Path(checkout_root).resolve() / safe_relative_path(
        source.get("license_path"), "source.license_path"
    )
    actual_license = git_blob_sha(license_path)
    if actual_license != expected_license:
        raise RealisticPackError("realistic source license disagrees with pinned Git blob")
    return source_root


def _git_tree_sha(
    root: Path,
    relative: tuple[str, ...],
    virtual_by_parent: dict[tuple[str, ...], tuple[tuple[str, str, bytes], ...]],
) -> str:
    entries: list[tuple[bytes, bytes]] = []
    actual_names: set[str] = set()
    try:
        children = tuple(root.iterdir())
    except OSError as exc:
        raise RealisticPackError(f"cannot enumerate realistic source tree: {root}") from exc
    for child in children:
        if child.name == ".git":
            continue
        actual_names.add(child.name)
        try:
            info = child.lstat()
        except OSError as exc:
            raise RealisticPackError(f"cannot inspect realistic source entry: {child}") from exc
        is_reparse = bool(getattr(info, "st_file_attributes", 0) & 0x400)
        if child.is_symlink() or is_reparse:
            raise RealisticPackError(f"realistic source tree must not contain links: {child}")
        try:
            name = child.name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise RealisticPackError(
                f"realistic source path is not UTF-8 encodable: {child}"
            ) from exc
        if b"/" in name or b"\x00" in name:
            raise RealisticPackError(f"realistic source path has an invalid Git name: {child}")
        if stat.S_ISDIR(info.st_mode):
            digest = bytes.fromhex(
                _git_tree_sha(child, (*relative, child.name), virtual_by_parent)
            )
            entries.append((name + b"/", b"40000 " + name + b"\x00" + digest))
        elif stat.S_ISREG(info.st_mode):
            digest = bytes.fromhex(git_blob_sha(child))
            entries.append((name, b"100644 " + name + b"\x00" + digest))
        else:
            raise RealisticPackError(f"unsupported realistic source filesystem entry: {child}")

    for name_text, mode, digest in virtual_by_parent.get(relative, ()):
        if name_text in actual_names:
            raise RealisticPackError(
                f"realistic source virtual Git entry collides with materialized path: {name_text}"
            )
        name = name_text.encode("utf-8")
        sort_name = name + b"/" if mode == "40000" else name
        entries.append((sort_name, mode.encode("ascii") + b" " + name + b"\x00" + digest))

    payload = b"".join(entry for _, entry in sorted(entries, key=lambda item: item[0]))
    return _git_object_sha(b"tree", payload)


def _sanitization(
    source: dict[str, Any],
) -> tuple[tuple[tuple[str, str, str], ...], tuple[str, ...]]:
    value = source.get("sanitization")
    if value is None:
        return (), ()
    sanitization = _mapping(value, "source.sanitization")
    omitted = _paths(
        sanitization.get("omitted_source_paths"),
        "source.sanitization.omitted_source_paths",
    )
    raw_entries = sanitization.get("virtual_git_entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise RealisticPackError(
            "source.sanitization.virtual_git_entries must be a non-empty array"
        )
    entries: list[tuple[str, str, str]] = []
    for index, raw in enumerate(raw_entries):
        entry = _mapping(raw, f"source.sanitization.virtual_git_entries[{index}]")
        path = safe_relative_path(
            entry.get("path"), f"source.sanitization.virtual_git_entries[{index}].path"
        )
        mode = _string(
            entry.get("mode"), f"source.sanitization.virtual_git_entries[{index}].mode"
        )
        if mode not in {"100644", "40000"}:
            raise RealisticPackError("realistic source virtual Git mode is unsupported")
        sha = _sha(
            entry.get("sha"), f"source.sanitization.virtual_git_entries[{index}].sha"
        )
        entries.append((path, mode, sha))
    paths = tuple(path for path, _, _ in entries)
    if len(set(paths)) != len(paths):
        raise RealisticPackError("realistic source virtual Git paths must be unique")
    return tuple(entries), omitted


def _virtual_entries_by_parent(
    entries: tuple[tuple[str, str, str], ...],
) -> dict[tuple[str, ...], tuple[tuple[str, str, bytes], ...]]:
    grouped: dict[tuple[str, ...], list[tuple[str, str, bytes]]] = defaultdict(list)
    for path, mode, sha in entries:
        parts = PurePosixPath(path).parts
        grouped[tuple(parts[:-1])].append((parts[-1], mode, bytes.fromhex(sha)))
    return {parent: tuple(values) for parent, values in grouped.items()}


def _git_object_sha(kind: bytes, payload: bytes) -> str:
    header = kind + b" " + str(len(payload)).encode("ascii") + b"\x00"
    return hashlib.sha1(header + payload, usedforsecurity=False).hexdigest()


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RealisticPackError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise RealisticPackError(f"{label} must be a non-empty string")
    return value


def _paths(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise RealisticPackError(f"{label} must be a non-empty array")
    paths = tuple(safe_relative_path(item, label) for item in value)
    if len(set(paths)) != len(paths):
        raise RealisticPackError(f"{label} must contain unique paths")
    return paths


def _sha(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    text = value.strip().casefold()
    if len(text) != 40 or any(char not in "0123456789abcdef" for char in text):
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    return text


__all__ = ["attest_source_checkout", "git_blob_sha", "git_tree_sha"]
