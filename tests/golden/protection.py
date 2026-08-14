from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from .pack import DATA_ROOT, ROOT, GoldenPackError

_CACHE_PARTS = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"})
_CACHE_SUFFIXES = frozenset({".pyc", ".pyo"})


@dataclass(frozen=True, slots=True)
class ProtectedRepositorySnapshot:
    """Harness-owned fingerprint of benchmark files that the product agent must not mutate."""

    paths: tuple[str, ...]
    sha256: str


def _manifest_protected_paths() -> tuple[str, ...]:
    try:
        manifest = json.loads((DATA_ROOT / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GoldenPackError(f"cannot read golden pack protection manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise GoldenPackError("golden pack manifest must be an object")
    value = manifest.get("protected_repository_paths")
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        raise GoldenPackError("protected_repository_paths must be a non-empty string array")
    return tuple(cast(str, item) for item in value)


def _ignored_runtime_cache(path: Path) -> bool:
    return any(part in _CACHE_PARTS for part in path.parts) or path.suffix in _CACHE_SUFFIXES


def _protected_files(root: Path, paths: tuple[str, ...]) -> tuple[Path, ...]:
    root = root.resolve()
    files: set[Path] = set()
    for raw in paths:
        relative = Path(raw.rstrip("/"))
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise GoldenPackError(f"unsafe protected repository path: {raw!r}")
        target = root / relative
        if not target.exists():
            raise GoldenPackError(f"protected repository path is missing: {raw}")
        candidates = (target,) if target.is_file() else tuple(target.rglob("*"))
        for candidate in candidates:
            if candidate.is_symlink():
                raise GoldenPackError(
                    f"protected repository path contains a symlink: {candidate.relative_to(root)}"
                )
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved != root and root not in resolved.parents:
                raise GoldenPackError("protected repository file escapes repository root")
            relative_candidate = resolved.relative_to(root)
            if _ignored_runtime_cache(relative_candidate):
                continue
            files.add(resolved)
    return tuple(sorted(files, key=lambda item: item.relative_to(root).as_posix()))


def _digest(root: Path, paths: tuple[str, ...]) -> str:
    root = root.resolve()
    digest = hashlib.sha256()
    files = _protected_files(root, paths)
    for path in files:
        relative = path.relative_to(root).as_posix().encode("utf-8")
        data = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def snapshot_protected_repository(
    *,
    root: Path = ROOT,
    paths: tuple[str, ...] | None = None,
) -> ProtectedRepositorySnapshot:
    """Capture before the product-agent run and keep the returned value outside its context."""

    protected = _manifest_protected_paths() if paths is None else paths
    if not protected:
        raise GoldenPackError("protected repository snapshot requires at least one path")
    return ProtectedRepositorySnapshot(protected, _digest(root, protected))


def verify_protected_repository(
    snapshot: ProtectedRepositorySnapshot,
    *,
    root: Path = ROOT,
) -> None:
    """Fail when benchmark task/oracle/fixture source changed during a product-agent run."""

    current = _digest(root, snapshot.paths)
    if current != snapshot.sha256:
        raise GoldenPackError(
            "benchmark task/oracle/fixture source changed during the product-agent run"
        )


__all__ = [
    "ProtectedRepositorySnapshot",
    "snapshot_protected_repository",
    "verify_protected_repository",
]
