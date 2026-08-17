from __future__ import annotations

import errno
import hashlib
import os
import stat
from pathlib import Path
from typing import Any, cast

from .pack import RealisticPackError, load_manifest, safe_relative_path, validate_source_checkout

_WINDOWS = os.name == "nt"


def git_blob_sha(path: Path) -> str:
    try:
        data = _read_file_bytes(path)
    except OSError as exc:
        raise RealisticPackError(
            f"cannot hash realistic source file: {os.fspath(path)!a}"
        ) from exc
    return _git_object_sha(b"blob", data)


def git_tree_sha(root: Path) -> str:
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise RealisticPackError(f"cannot resolve realistic source tree: {root}") from exc
    if not root.is_dir() or root.is_symlink():
        raise RealisticPackError("realistic Git tree root must be a real directory")

    entries: list[tuple[bytes, bytes]] = []
    try:
        children = tuple(root.iterdir())
    except OSError as exc:
        raise RealisticPackError(f"cannot enumerate realistic source tree: {root}") from exc
    for child in children:
        if child.name == ".git":
            continue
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
            digest = bytes.fromhex(git_tree_sha(child))
            entries.append((name + b"/", b"40000 " + name + b"\x00" + digest))
        elif stat.S_ISREG(info.st_mode):
            digest = bytes.fromhex(git_blob_sha(child))
            # The pinned Gitter source contains only ordinary 100644 files. Forcing the
            # Git mode makes REST-archive checkout verification stable on Windows, where
            # POSIX executable bits are not represented by the filesystem.
            entries.append((name, b"100644 " + name + b"\x00" + digest))
        else:
            raise RealisticPackError(f"unsupported realistic source filesystem entry: {child}")
    payload = b"".join(entry for _, entry in sorted(entries, key=lambda item: item[0]))
    return _git_object_sha(b"tree", payload)


def attest_source_checkout(checkout_root: Path) -> Path:
    manifest = load_manifest()
    source = _mapping(manifest.get("source"), "source")
    expected_tree = _sha(source.get("source_tree"), "source.source_tree")
    expected_license = _sha(source.get("license_blob"), "source.license_blob")
    source_root = validate_source_checkout(checkout_root)

    actual_tree = git_tree_sha(source_root)
    if actual_tree != expected_tree:
        raise RealisticPackError("realistic source subtree disagrees with pinned Git tree")
    license_path = Path(checkout_root).resolve() / safe_relative_path(
        source.get("license_path"), "source.license_path"
    )
    actual_license = git_blob_sha(license_path)
    if actual_license != expected_license:
        raise RealisticPackError("realistic source license disagrees with pinned Git blob")
    return source_root


def _read_file_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        if not _WINDOWS or exc.errno != errno.EINVAL:
            raise
        try:
            return _extended_windows_path(path).read_bytes()
        except OSError as extended_exc:
            extended_exc.add_note(
                "ordinary Win32 read returned EINVAL; "
                f"extended-path retry also failed for {os.fspath(path)!a}"
            )
            raise extended_exc from exc


def _extended_windows_path(path: Path) -> Path:
    absolute = str(path.absolute())
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _git_object_sha(kind: bytes, payload: bytes) -> str:
    header = kind + b" " + str(len(payload)).encode("ascii") + b"\x00"
    return hashlib.sha1(header + payload, usedforsecurity=False).hexdigest()


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RealisticPackError(f"{label} must be an object")
    return cast(dict[str, Any], value)


def _sha(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    text = value.strip().casefold()
    if len(text) != 40 or any(char not in "0123456789abcdef" for char in text):
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    return text


__all__ = ["attest_source_checkout", "git_blob_sha", "git_tree_sha"]
