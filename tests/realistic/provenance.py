from __future__ import annotations

import hashlib
import stat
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
    blob_overrides: tuple[tuple[str, str], ...] = (),
) -> str:
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise RealisticPackError(f"cannot resolve realistic source tree: {root}") from exc
    if not root.is_dir() or root.is_symlink():
        raise RealisticPackError("realistic Git tree root must be a real directory")
    overrides = _blob_overrides(blob_overrides)
    consumed: set[str] = set()
    digest = _git_tree_sha(root, (), overrides, consumed)
    missing = sorted(set(overrides) - consumed)
    if missing:
        raise RealisticPackError(
            "realistic Git blob override path is missing: " + ", ".join(missing)
        )
    return digest


def attest_source_checkout(checkout_root: Path) -> Path:
    manifest = load_manifest()
    source = _mapping(manifest.get("source"), "source")
    expected_tree = _sha(source.get("source_tree"), "source.source_tree")
    expected_license = _sha(source.get("license_blob"), "source.license_blob")
    source_root = validate_source_checkout(checkout_root)
    binary_replacements, text_replacements = _sanitization(source)

    overrides: list[tuple[str, str]] = []
    for path, upstream_sha, replacement_sha in binary_replacements:
        candidate = source_root / path
        if not candidate.is_file() or candidate.is_symlink():
            raise RealisticPackError(f"realistic source replacement is missing: {path}")
        if git_blob_sha(candidate) != replacement_sha:
            raise RealisticPackError(
                f"realistic source replacement disagrees with the manifest: {path}"
            )
        overrides.append((path, upstream_sha))

    for path, upstream_sha, before, after in text_replacements:
        candidate = source_root / path
        if not candidate.is_file() or candidate.is_symlink():
            raise RealisticPackError(f"realistic source text replacement is missing: {path}")
        try:
            sanitized = candidate.read_bytes()
        except OSError as exc:
            raise RealisticPackError(
                f"realistic source text replacement is unreadable: {path}"
            ) from exc
        before_bytes = before.encode("utf-8")
        after_bytes = after.encode("utf-8")
        if sanitized.count(after_bytes) != 1 or before_bytes in sanitized:
            raise RealisticPackError(
                f"realistic source text replacement disagrees with the manifest: {path}"
            )
        reconstructed = sanitized.replace(after_bytes, before_bytes, 1)
        if _git_object_sha(b"blob", reconstructed) != upstream_sha:
            raise RealisticPackError(
                f"realistic source text replacement contains unrelated drift: {path}"
            )
        overrides.append((path, upstream_sha))

    actual_tree = git_tree_sha(source_root, blob_overrides=tuple(overrides))
    if actual_tree != expected_tree:
        raise RealisticPackError("realistic source subtree disagrees with pinned Git tree")
    license_path = Path(checkout_root).resolve() / safe_relative_path(
        source.get("license_path"), "source.license_path"
    )
    actual_license = git_blob_sha(license_path)
    if actual_license != expected_license:
        raise RealisticPackError("realistic source license disagrees with pinned Git blob")
    return source_root


def validate_sanitization_manifest() -> None:
    manifest = load_manifest()
    source = _mapping(manifest.get("source"), "source")
    _sanitization(source)


def _git_tree_sha(
    root: Path,
    relative: tuple[str, ...],
    overrides: dict[str, bytes],
    consumed: set[str],
) -> str:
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
        child_relative = (*relative, child.name)
        if stat.S_ISDIR(info.st_mode):
            digest = bytes.fromhex(_git_tree_sha(child, child_relative, overrides, consumed))
            entries.append((name + b"/", b"40000 " + name + b"\x00" + digest))
        elif stat.S_ISREG(info.st_mode):
            path = PurePosixPath(*child_relative).as_posix()
            blob_digest = overrides.get(path)
            if blob_digest is None:
                blob_digest = bytes.fromhex(git_blob_sha(child))
            else:
                consumed.add(path)
            entries.append((name, b"100644 " + name + b"\x00" + blob_digest))
        else:
            raise RealisticPackError(f"unsupported realistic source filesystem entry: {child}")
    payload = b"".join(entry for _, entry in sorted(entries, key=lambda item: item[0]))
    return _git_object_sha(b"tree", payload)


def _sanitization(
    source: dict[str, Any],
) -> tuple[
    tuple[tuple[str, str, str], ...],
    tuple[tuple[str, str, str, str], ...],
]:
    value = source.get("sanitization")
    if value is None:
        return (), ()
    sanitization = _mapping(value, "source.sanitization")
    expected_keys = {
        "replacement_payload",
        "replaced_source_blobs",
        "text_replacements",
        "reason",
    }
    if set(sanitization) != expected_keys:
        raise RealisticPackError(
            "source.sanitization must contain only replacement_payload, replaced_source_blobs, "
            "text_replacements and reason"
        )
    _string(sanitization.get("reason"), "source.sanitization.reason")
    payload_text = _string(
        sanitization.get("replacement_payload"),
        "source.sanitization.replacement_payload",
    )
    payload_sha = _git_object_sha(b"blob", payload_text.encode("utf-8"))
    raw_binary = _mapping(
        sanitization.get("replaced_source_blobs"),
        "source.sanitization.replaced_source_blobs",
    )
    raw_text = _mapping(
        sanitization.get("text_replacements"),
        "source.sanitization.text_replacements",
    )
    if not raw_binary:
        raise RealisticPackError("source.sanitization.replaced_source_blobs must not be empty")

    binary: list[tuple[str, str, str]] = []
    text: list[tuple[str, str, str, str]] = []
    seen_casefold: set[str] = set()
    for raw_path, raw_spec in raw_binary.items():
        path = _unique_path(raw_path, seen_casefold, "source.sanitization replacement path")
        spec = _mapping(raw_spec, f"source.sanitization.replaced_source_blobs[{path}]")
        if set(spec) != {"upstream_blob", "replacement_blob"}:
            raise RealisticPackError(
                f"source.sanitization replacement spec has unexpected keys: {path}"
            )
        upstream = _sha(
            spec.get("upstream_blob"),
            f"source.sanitization.replaced_source_blobs[{path}].upstream_blob",
        )
        replacement = _sha(
            spec.get("replacement_blob"),
            f"source.sanitization.replaced_source_blobs[{path}].replacement_blob",
        )
        if replacement != payload_sha:
            raise RealisticPackError(
                f"source.sanitization replacement payload disagrees with blob SHA: {path}"
            )
        binary.append((path, upstream, replacement))

    for raw_path, raw_spec in raw_text.items():
        path = _unique_path(raw_path, seen_casefold, "source.sanitization text replacement path")
        spec = _mapping(raw_spec, f"source.sanitization.text_replacements[{path}]")
        if set(spec) != {"upstream_blob", "before", "after"}:
            raise RealisticPackError(
                f"source.sanitization text replacement spec has unexpected keys: {path}"
            )
        upstream = _sha(
            spec.get("upstream_blob"),
            f"source.sanitization.text_replacements[{path}].upstream_blob",
        )
        before = _string(
            spec.get("before"), f"source.sanitization.text_replacements[{path}].before"
        )
        after = _string(
            spec.get("after"), f"source.sanitization.text_replacements[{path}].after"
        )
        if before == after:
            raise RealisticPackError(
                f"source.sanitization text replacement must change content: {path}"
            )
        before.encode("utf-8")
        after.encode("utf-8")
        text.append((path, upstream, before, after))
    return tuple(binary), tuple(text)


def _unique_path(raw_path: str, seen_casefold: set[str], label: str) -> str:
    path = safe_relative_path(raw_path, label)
    folded = path.casefold()
    if folded in seen_casefold:
        raise RealisticPackError(
            "source.sanitization paths must not collide case-insensitively"
        )
    seen_casefold.add(folded)
    return path


def _blob_overrides(entries: tuple[tuple[str, str], ...]) -> dict[str, bytes]:
    overrides: dict[str, bytes] = {}
    for path, sha in entries:
        normalized = safe_relative_path(path, "realistic Git blob override path")
        if normalized in overrides:
            raise RealisticPackError("realistic Git blob override paths must be unique")
        overrides[normalized] = bytes.fromhex(_sha(sha, "realistic Git blob override SHA"))
    return overrides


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


def _sha(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    text = value.strip().casefold()
    if len(text) != 40 or any(char not in "0123456789abcdef" for char in text):
        raise RealisticPackError(f"{label} must be a full lowercase Git SHA")
    return text


__all__ = [
    "attest_source_checkout",
    "git_blob_sha",
    "git_tree_sha",
    "validate_sanitization_manifest",
]
