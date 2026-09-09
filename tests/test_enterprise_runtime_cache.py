from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from scripts.ci.enterprise_runtime_cache import (
    RuntimeCacheError,
    publish_runtime_cache,
    restore_runtime_cache,
)

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "ci" / "prepare-enterprise-web-test.ps1"


def _write_fake_runtime(root: Path) -> None:
    (root / "cc-1c-skills" / ".claude" / "skills").mkdir(parents=True)
    (root / "cc-1c-skills" / ".claude" / "skills" / "marker.txt").write_text(
        "pinned\n",
        encoding="utf-8",
    )
    runtime = root / "enterprise-runtime"
    (runtime / "web-test" / "node_modules" / "playwright").mkdir(parents=True)
    (runtime / "web-test" / "run.mjs").write_text("run\n", encoding="utf-8")
    (runtime / "web-test" / "package-lock.json").write_text("{}\n", encoding="utf-8")
    (runtime / "web-test" / "node_modules" / "playwright" / "package.json").write_text(
        '{"version":"1.56.1"}\n',
        encoding="utf-8",
    )
    (runtime / "web-publish").mkdir(parents=True)
    (runtime / "web-publish" / "web-publish.ps1").write_text(
        "Write-Output pinned\n",
        encoding="utf-8",
    )
    (runtime / "node").mkdir()
    (runtime / "node" / "node.exe").write_bytes(b"node")
    (runtime / "playwright-browsers" / "chromium-1194").mkdir(parents=True)
    (runtime / "playwright-browsers" / "chromium-1194" / "chrome.exe").write_bytes(b"chromium")
    (runtime / "apache-seed" / "bin").mkdir(parents=True)
    (runtime / "apache-seed" / "bin" / "httpd.exe").write_bytes(b"apache")


def _key_sources(tmp_path: Path) -> tuple[Path, ...]:
    first = tmp_path / "prepare.ps1"
    second = tmp_path / "pin.py"
    first.write_text("prepare-v1\n", encoding="utf-8")
    second.write_text("pin-v1\n", encoding="utf-8")
    return first, second


def test_runtime_cache_publishes_and_restores_exact_components(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    cache_base = tmp_path / "cache"
    key_sources = _key_sources(tmp_path)

    cache = publish_runtime_cache(cache_base, source, key_sources)
    destination = tmp_path / "destination"
    destination.mkdir()

    assert restore_runtime_cache(cache_base, destination, key_sources)
    assert (destination / "enterprise-runtime" / "node" / "node.exe").read_bytes() == b"node"
    assert (destination / "cc-1c-skills" / ".claude" / "skills" / "marker.txt").read_text(
        encoding="utf-8"
    ) == "pinned\n"
    assert cache.is_dir()


def test_runtime_cache_reuses_matching_preexisting_pinned_skills(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    cache_base = tmp_path / "cache"
    key_sources = _key_sources(tmp_path)
    publish_runtime_cache(cache_base, source, key_sources)

    destination = tmp_path / "destination"
    destination.mkdir()
    shutil.copytree(source / "cc-1c-skills", destination / "cc-1c-skills")

    assert restore_runtime_cache(cache_base, destination, key_sources)
    assert (destination / "enterprise-runtime" / "node" / "node.exe").is_file()


def test_runtime_cache_rejects_mismatched_preexisting_pinned_skills(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    cache_base = tmp_path / "cache"
    key_sources = _key_sources(tmp_path)
    publish_runtime_cache(cache_base, source, key_sources)

    destination = tmp_path / "destination"
    destination.mkdir()
    shutil.copytree(source / "cc-1c-skills", destination / "cc-1c-skills")
    (destination / "cc-1c-skills" / ".claude" / "skills" / "marker.txt").write_text(
        "different\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeCacheError, match="pre-existing component mismatch"):
        restore_runtime_cache(cache_base, destination, key_sources)
    assert not (destination / "enterprise-runtime").exists()


def test_runtime_cache_miss_when_key_source_changes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    cache_base = tmp_path / "cache"
    key_sources = _key_sources(tmp_path)
    publish_runtime_cache(cache_base, source, key_sources)

    key_sources[0].write_text("prepare-v2\n", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()

    assert not restore_runtime_cache(cache_base, destination, key_sources)
    assert not (destination / "enterprise-runtime").exists()
    assert not (destination / "cc-1c-skills").exists()


def test_runtime_cache_detects_tampering_before_restore(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    cache_base = tmp_path / "cache"
    key_sources = _key_sources(tmp_path)
    cache = publish_runtime_cache(cache_base, source, key_sources)

    cached_node = cache / "enterprise-runtime" / "node" / "node.exe"
    cached_node.write_bytes(b"tampered")
    destination = tmp_path / "destination"
    destination.mkdir()

    with pytest.raises(RuntimeCacheError, match="tree digest mismatch"):
        restore_runtime_cache(cache_base, destination, key_sources)
    assert not (destination / "enterprise-runtime").exists()


def test_runtime_cache_rejects_linked_source_entry_when_supported(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    target = source / "cc-1c-skills" / ".claude" / "skills" / "marker.txt"
    linked = source / "cc-1c-skills" / ".claude" / "skills" / "linked.txt"
    try:
        linked.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")

    with pytest.raises(RuntimeCacheError, match="link or reparse"):
        publish_runtime_cache(tmp_path / "cache", source, _key_sources(tmp_path))


def test_runtime_cache_refuses_existing_runtime_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _write_fake_runtime(source)
    cache_base = tmp_path / "cache"
    key_sources = _key_sources(tmp_path)
    publish_runtime_cache(cache_base, source, key_sources)

    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "enterprise-runtime").mkdir()

    with pytest.raises(RuntimeCacheError, match="destination already exists"):
        restore_runtime_cache(cache_base, destination, key_sources)


def test_enterprise_bootstrap_wrapper_reuses_persistent_verified_cache() -> None:
    text = WRAPPER.read_text(encoding="utf-8")

    restore = text.index("$cacheHelper restore")
    uncached = text.index("& $uncachedBootstrap -RunRoot $RunRoot")
    publish = text.index("$cacheHelper publish")

    assert 'Join-Path $env:LOCALAPPDATA "onec-ai-agent\\enterprise-runtime-cache"' in text
    assert '"prepare-enterprise-web-test-uncached.ps1"' in text
    assert '"enterprise_runtime_cache.py"' in text
    assert restore < uncached < publish
    assert "restoreExit -ne 3" in text
