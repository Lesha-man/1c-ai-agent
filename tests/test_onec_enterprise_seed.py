from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.integration.onec_enterprise_seed import _link_runtime_tree
from tests.integration.onec_seed_pool import RunOwnedSeedStore, SeedError


def _runtime_source(root: Path) -> Path:
    source = root / "runtime-source"
    (source / "web-publish").mkdir(parents=True)
    (source / "web-test" / "engine" / "core").mkdir(parents=True)
    (source / "playwright-browsers" / "chromium").mkdir(parents=True)
    (source / "web-publish" / "web-publish.ps1").write_text("publish", encoding="utf-8")
    (source / "web-test" / "engine" / "core" / "session.mjs").write_text(
        "session", encoding="utf-8"
    )
    (source / "playwright-browsers" / "chromium" / "chrome.exe").write_bytes(b"browser")
    return source


def test_enterprise_runtime_links_immutable_files_but_copies_mutable_scripts(
    tmp_path: Path,
) -> None:
    source = _runtime_source(tmp_path)
    destination = tmp_path / "runtime-destination"

    linked, file_count, total_bytes = _link_runtime_tree(source, destination)

    source_browser = source / "playwright-browsers" / "chromium" / "chrome.exe"
    target_browser = destination / "playwright-browsers" / "chromium" / "chrome.exe"
    source_publish = source / "web-publish" / "web-publish.ps1"
    target_publish = destination / "web-publish" / "web-publish.ps1"
    source_session = source / "web-test" / "engine" / "core" / "session.mjs"
    target_session = destination / "web-test" / "engine" / "core" / "session.mjs"

    assert linked == 1
    assert file_count == 3
    assert total_bytes == sum(path.stat().st_size for path in source.rglob("*") if path.is_file())
    assert os.path.samefile(source_browser, target_browser)
    assert not os.path.samefile(source_publish, target_publish)
    assert not os.path.samefile(source_session, target_session)

    target_publish.write_text("hardened publish", encoding="utf-8")
    target_session.write_text("hardened session", encoding="utf-8")
    assert source_publish.read_text(encoding="utf-8") == "publish"
    assert source_session.read_text(encoding="utf-8") == "session"


def test_unexpected_write_through_link_is_detected_before_seed_reuse(tmp_path: Path) -> None:
    allowed = tmp_path / "consumers"
    allowed.mkdir()
    store = RunOwnedSeedStore(
        tmp_path / "seed-store",
        tmp_path / "diagnostics",
        allowed_consumer_roots=(allowed,),
    )
    source = _runtime_source(tmp_path)
    store.capture("enterprise-runtime", source)
    run = allowed / "run"
    run.mkdir()
    store.register_consumer_root(run)
    seed = store.root / "seeds" / "enterprise-runtime"
    destination = run / "enterprise-runtime"
    _link_runtime_tree(seed, destination)

    linked_browser = destination / "playwright-browsers" / "chromium" / "chrome.exe"
    linked_browser.write_bytes(b"unexpected mutation")
    with pytest.raises(SeedError, match="missing or stale"):
        store.verify("enterprise-runtime")

    # Restore the linked inode so teardown can independently verify ownership and cleanup.
    linked_browser.write_bytes(b"browser")
    store.close()


def test_link_materialization_failure_removes_partial_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _runtime_source(tmp_path)
    destination = tmp_path / "runtime-destination"
    original_link = os.link
    calls = 0

    def fail_second_link(
        src: str | bytes | os.PathLike[str], dst: str | bytes | os.PathLike[str]
    ) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            original_link(src, dst)
            raise OSError("simulated unsupported hardlink materialization")
        original_link(src, dst)

    monkeypatch.setattr(os, "link", fail_second_link)
    with pytest.raises(OSError, match="simulated unsupported hardlink"):
        _link_runtime_tree(source, destination)
    assert not destination.exists()
