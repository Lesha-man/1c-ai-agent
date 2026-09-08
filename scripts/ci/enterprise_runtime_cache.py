from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Protocol

_SCHEMA = 1
_MARKER = ".onec-ai-enterprise-runtime-cache.json"
_COMPONENTS = ("cc-1c-skills", "enterprise-runtime")
_ALLOWED_PREEXISTING_COMPONENTS = frozenset({"cc-1c-skills"})
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_CHUNK_BYTES = 1024 * 1024
_CACHE_MISS = 3


class RuntimeCacheError(RuntimeError):
    pass


class _Hash(Protocol):
    def update(self, data: bytes, /) -> None: ...


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _info(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeCacheError(f"cache path is unavailable: {path}") from exc
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        raise RuntimeCacheError(f"cache path must not be a link or reparse point: {path}")
    return info


def _require_real_directory(path: Path) -> None:
    if not stat.S_ISDIR(_info(path).st_mode):
        raise RuntimeCacheError(f"cache path must be a real directory: {path}")


def _require_real_file(path: Path) -> None:
    if not stat.S_ISREG(_info(path).st_mode):
        raise RuntimeCacheError(f"cache path must be a regular file: {path}")


def _required_runtime_paths(root: Path) -> tuple[tuple[Path, bool], ...]:
    runtime = root / "enterprise-runtime"
    return (
        (root / "cc-1c-skills", True),
        (runtime, True),
        (runtime / "web-test", True),
        (runtime / "web-test" / "run.mjs", False),
        (runtime / "web-test" / "package-lock.json", False),
        (runtime / "web-test" / "node_modules" / "playwright" / "package.json", False),
        (runtime / "web-publish" / "web-publish.ps1", False),
        (runtime / "node" / "node.exe", False),
        (runtime / "playwright-browsers", True),
        (runtime / "apache-seed" / "bin" / "httpd.exe", False),
    )


def _validate_runtime_shape(root: Path) -> None:
    _require_real_directory(root)
    for path, directory in _required_runtime_paths(root):
        if directory:
            _require_real_directory(path)
        else:
            _require_real_file(path)


def _digest_entry(digest: _Hash, path: Path, relative: PurePosixPath) -> None:
    info = _info(path)
    encoded = relative.as_posix().encode("utf-8")
    if stat.S_ISDIR(info.st_mode):
        digest.update(b"D\0")
        digest.update(encoded)
        digest.update(b"\0")
        children = sorted(path.iterdir(), key=lambda item: item.name.casefold())
        for child in children:
            _digest_entry(digest, child, relative / child.name)
        return
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeCacheError(f"cache tree contains an unsupported entry: {path}")
    digest.update(b"F\0")
    digest.update(encoded)
    digest.update(b"\0")
    digest.update(str(info.st_size).encode("ascii"))
    digest.update(b"\0")
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)


def _component_digest(root: Path, name: str) -> str:
    digest = hashlib.sha256()
    _digest_entry(digest, root / name, PurePosixPath(name))
    return digest.hexdigest()


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for name in _COMPONENTS:
        _digest_entry(digest, root / name, PurePosixPath(name))
    return digest.hexdigest()


def _source_key(paths: Sequence[Path]) -> str:
    if not paths:
        raise RuntimeCacheError("at least one cache key source is required")
    digest = hashlib.sha256()
    for index, raw in enumerate(paths):
        path = _absolute(raw)
        _require_real_file(path)
        digest.update(str(index).encode("ascii"))
        digest.update(b"\0")
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def _cache_path(cache_base: Path, key: str) -> Path:
    base = _absolute(cache_base)
    base.mkdir(parents=True, exist_ok=True)
    _require_real_directory(base)
    return base / key


def _read_marker(cache: Path, key: str) -> str:
    marker = cache / _MARKER
    _require_real_file(marker)
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeCacheError("Enterprise runtime cache marker is unreadable") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != _SCHEMA
        or payload.get("key") != key
    ):
        raise RuntimeCacheError("Enterprise runtime cache marker does not match the requested key")
    tree_digest = payload.get("tree_sha256")
    if (
        not isinstance(tree_digest, str)
        or len(tree_digest) != 64
        or any(char not in "0123456789abcdef" for char in tree_digest)
    ):
        raise RuntimeCacheError("Enterprise runtime cache marker has an invalid tree digest")
    return tree_digest


def _validate_cache(cache: Path, key: str) -> str:
    _require_real_directory(cache)
    _validate_runtime_shape(cache)
    expected = _read_marker(cache, key)
    actual = _tree_digest(cache)
    if actual != expected:
        raise RuntimeCacheError("Enterprise runtime cache tree digest mismatch")
    return expected


def _validate_preexisting_component(run: Path, cache: Path, name: str) -> None:
    destination = run / name
    if name not in _ALLOWED_PREEXISTING_COMPONENTS:
        raise RuntimeCacheError(
            f"Enterprise runtime cache destination already exists: {destination}"
        )
    _require_real_directory(destination)
    if _component_digest(run, name) != _component_digest(cache, name):
        raise RuntimeCacheError(
            f"Enterprise runtime cache pre-existing component mismatch: {destination}"
        )


def restore_runtime_cache(
    cache_base: Path,
    run_root: Path,
    key_sources: Sequence[Path],
) -> bool:
    run = _absolute(run_root)
    _require_real_directory(run)
    key = _source_key(key_sources)
    cache = _cache_path(cache_base, key)
    if not cache.exists() and not cache.is_symlink():
        return False
    expected = _validate_cache(cache, key)
    copied: list[Path] = []
    try:
        for name in _COMPONENTS:
            destination = run / name
            if destination.exists() or destination.is_symlink():
                _validate_preexisting_component(run, cache, name)
                continue
            shutil.copytree(cache / name, destination, symlinks=False)
            copied.append(destination)
        _validate_runtime_shape(run)
        if _tree_digest(run) != expected:
            raise RuntimeCacheError("Enterprise runtime cache copy digest mismatch")
    except Exception:
        for destination in reversed(copied):
            shutil.rmtree(destination, ignore_errors=True)
        raise
    print(f"Enterprise runtime cache: state=reused key={key}", flush=True)
    return True


def publish_runtime_cache(
    cache_base: Path,
    run_root: Path,
    key_sources: Sequence[Path],
) -> Path:
    run = _absolute(run_root)
    _validate_runtime_shape(run)
    source_digest = _tree_digest(run)
    key = _source_key(key_sources)
    cache = _cache_path(cache_base, key)
    if cache.exists() or cache.is_symlink():
        _validate_cache(cache, key)
        print(f"Enterprise runtime cache: state=existing key={key}", flush=True)
        return cache

    staging = cache.parent / f".{key}.staging-{uuid.uuid4().hex}"
    if staging.exists() or staging.is_symlink():
        raise RuntimeCacheError("Enterprise runtime cache staging path unexpectedly exists")
    staging.mkdir()
    try:
        for name in _COMPONENTS:
            shutil.copytree(run / name, staging / name, symlinks=False)
        _validate_runtime_shape(staging)
        staging_digest = _tree_digest(staging)
        if staging_digest != source_digest:
            raise RuntimeCacheError("Enterprise runtime cache staging digest mismatch")
        marker = {
            "schema": _SCHEMA,
            "key": key,
            "tree_sha256": source_digest,
        }
        (staging / _MARKER).write_text(
            json.dumps(marker, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        try:
            os.replace(staging, cache)
        except OSError:
            if cache.exists() and not cache.is_symlink():
                _validate_cache(cache, key)
            else:
                raise
        _validate_cache(cache, key)
    finally:
        if staging.exists() and not staging.is_symlink():
            shutil.rmtree(staging, ignore_errors=True)
    print(f"Enterprise runtime cache: state=published key={key}", flush=True)
    return cache


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Reuse a repository-keyed Enterprise browser runtime cache."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("restore", "publish"):
        child = subparsers.add_parser(command)
        child.add_argument("--cache-base", type=Path, required=True)
        child.add_argument("--run-root", type=Path, required=True)
        child.add_argument("--key-source", type=Path, action="append", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    key_sources = tuple(args.key_source)
    if args.command == "restore":
        restored = restore_runtime_cache(args.cache_base, args.run_root, key_sources)
        return 0 if restored else _CACHE_MISS
    publish_runtime_cache(args.cache_base, args.run_root, key_sources)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
