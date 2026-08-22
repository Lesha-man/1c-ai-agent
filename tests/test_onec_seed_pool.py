from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.integration import conftest as integration_conftest
from tests.integration.onec_seed_pool import (
    RunOwnedSeedStore,
    SeedError,
    _CiSeedSession,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"


def _store(tmp_path: Path) -> tuple[RunOwnedSeedStore, Path]:
    allowed = tmp_path / "consumers"
    allowed.mkdir()
    store = RunOwnedSeedStore(
        tmp_path / "seed-store",
        tmp_path / "diagnostics",
        allowed_consumer_roots=(allowed,),
    )
    return store, allowed


def _capture_fixture(store: RunOwnedSeedStore, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "state.txt").write_text("baseline", encoding="utf-8")
    store.capture("fixture", source)


def test_seed_clones_are_distinct_and_mutation_does_not_leak(tmp_path: Path) -> None:
    store, allowed = _store(tmp_path)
    _capture_fixture(store, tmp_path)
    run_a = allowed / "run-a"
    run_b = allowed / "run-b"
    run_a.mkdir()
    run_b.mkdir()
    store.register_consumer_root(run_a)
    store.register_consumer_root(run_b)

    first = run_a / "test"
    second = run_b / "test"
    store.clone("fixture", first)
    store.clone("fixture", second)
    (first / "state.txt").write_text("mutated", encoding="utf-8")

    assert (second / "state.txt").read_text(encoding="utf-8") == "baseline"
    store.verify("fixture")
    store.close()
    assert not store.root.exists()
    assert run_a.exists() and run_b.exists()


def test_seed_destination_requires_explicit_run_owned_root(tmp_path: Path) -> None:
    store, allowed = _store(tmp_path)
    _capture_fixture(store, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(SeedError, match="registered run-owned consumer"):
        store.clone("fixture", outside / "test")
    with pytest.raises(SeedError, match="outside the run-owned allowlist"):
        store.register_consumer_root(outside)

    allowed_run = allowed / "run"
    allowed_run.mkdir()
    store.register_consumer_root(allowed_run)
    store.clone("fixture", allowed_run / "test")
    store.close()


def test_seed_consumer_rejects_linked_allowlist_root(tmp_path: Path) -> None:
    actual = tmp_path / "actual-consumers"
    actual.mkdir()
    linked = tmp_path / "linked-consumers"
    try:
        linked.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlink creation is not permitted on this platform")

    store = RunOwnedSeedStore(
        tmp_path / "seed-store",
        tmp_path / "diagnostics",
        allowed_consumer_roots=(linked,),
    )
    run = linked / "run"
    run.mkdir()
    with pytest.raises(SeedError, match="allowlist root"):
        store.register_consumer_root(run)
    store.close()


@pytest.mark.parametrize("mode", ["missing", "stale"])
def test_missing_or_stale_seed_fails_closed(tmp_path: Path, mode: str) -> None:
    store, allowed = _store(tmp_path)
    _capture_fixture(store, tmp_path)
    seed_file = store.root / "seeds" / "fixture" / "state.txt"
    if mode == "missing":
        seed_file.unlink()
    else:
        seed_file.write_text("tampered", encoding="utf-8")
    run = allowed / "run"
    run.mkdir()
    store.register_consumer_root(run)

    with pytest.raises(SeedError, match="missing or stale"):
        store.clone("fixture", run / "test")

    # Restore only so the store can prove cleanup ownership independently.
    seed_file.parent.mkdir(parents=True, exist_ok=True)
    seed_file.write_text("baseline", encoding="utf-8")
    store.close()


def test_replace_matching_does_not_fallback_when_seed_is_stale(tmp_path: Path) -> None:
    store, allowed = _store(tmp_path)
    _capture_fixture(store, tmp_path)
    run = allowed / "run"
    run.mkdir()
    store.register_consumer_root(run)
    target = run / "test"
    store.clone("fixture", target)

    seed_file = store.root / "seeds" / "fixture" / "state.txt"
    seed_file.write_text("tampered", encoding="utf-8")
    with pytest.raises(SeedError, match="missing or stale"):
        store.replace_matching("fixture", "fixture", target)

    seed_file.write_text("baseline", encoding="utf-8")
    store.close()


def test_clone_copy_failure_is_not_reused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, allowed = _store(tmp_path)
    _capture_fixture(store, tmp_path)
    run = allowed / "run"
    run.mkdir()
    store.register_consumer_root(run)
    destination = run / "test"

    def fail_copy(source: str, target: str, *, follow_symlinks: bool = True) -> str:
        del source, target, follow_symlinks
        raise PermissionError("simulated locked seed")

    monkeypatch.setattr(shutil, "copyfile", fail_copy)
    with pytest.raises(SeedError, match="could not be cloned"):
        store.clone("fixture", destination)
    assert not destination.exists()
    monkeypatch.undo()
    store.close()


def test_seed_capture_rejects_symlink(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    target = source / "target.txt"
    target.write_text("baseline", encoding="utf-8")
    link = source / "link.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is not permitted on this platform")

    with pytest.raises(SeedError, match="link/reparse"):
        store.capture("fixture", source)
    store.close()


def test_seed_store_initialization_cleans_owned_root_if_summary_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = tmp_path / "consumers"
    allowed.mkdir()
    root = tmp_path / "seed-store"
    original_write_text = Path.write_text

    def fail_summary(path: Path, *args: Any, **kwargs: Any) -> int:
        if path.name == "seed-session-summary.json":
            raise OSError("simulated diagnostics failure")
        return original_write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_summary)
    with pytest.raises(OSError, match="simulated diagnostics failure"):
        RunOwnedSeedStore(
            root,
            tmp_path / "diagnostics",
            allowed_consumer_roots=(allowed,),
        )
    assert not root.exists()


def test_seed_close_cleanup_survives_summary_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _ = _store(tmp_path)
    _capture_fixture(store, tmp_path)

    def fail_summary() -> None:
        raise OSError("simulated final diagnostics failure")

    monkeypatch.setattr(store, "_write_summary", fail_summary)
    with pytest.raises(SeedError, match="seed verification/cleanup failed"):
        store.close()
    assert not store.root.exists()


def test_seed_session_rechecks_executable_after_seed_exists(tmp_path: Path) -> None:
    allowed = tmp_path / "consumers"
    allowed.mkdir()
    session = _CiSeedSession(
        tmp_path / "seed-store",
        tmp_path / "diagnostics",
        allowed_consumer_roots=(allowed,),
    )
    source = tmp_path / "empty-seed"
    source.mkdir()
    (source / "1Cv8.1CD").write_bytes(b"seed")
    session.store.capture("onec-empty", source)
    first = tmp_path / "onec-a.exe"
    second = tmp_path / "onec-b.exe"
    first.write_bytes(b"a")
    second.write_bytes(b"b")

    session.ensure_onec("onec-empty", first)
    with pytest.raises(SeedError, match="cannot mix platform executables"):
        session.ensure_onec("onec-empty", second)
    session.store.close()


def test_partial_collection_does_not_require_uncollected_real_onec_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(integration_conftest, "_loaded_module", lambda _name: None)

    assert integration_conftest._patch_helpers() == []


def test_loaded_module_accepts_pytest_bare_module_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qualified = "tests.integration.test_executor_onec_integration"
    stem = "test_executor_onec_integration"
    expected = ROOT / "tests" / "integration" / f"{stem}.py"
    module = ModuleType(stem)
    module.__file__ = str(expected)
    monkeypatch.delitem(sys.modules, qualified, raising=False)
    monkeypatch.setitem(sys.modules, stem, module)

    assert integration_conftest._loaded_module(qualified) is module


def test_loaded_module_uses_exact_file_for_synthetic_pytest_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qualified = "tests.integration.test_synthetic_seed_consumer"
    stem = "test_synthetic_seed_consumer"
    expected = ROOT / "tests" / "integration" / f"{stem}.py"
    synthetic = "pytest.synthetic.seed_consumer"
    module = ModuleType(synthetic)
    module.__file__ = str(expected)
    monkeypatch.delitem(sys.modules, qualified, raising=False)
    monkeypatch.delitem(sys.modules, stem, raising=False)
    monkeypatch.setitem(sys.modules, synthetic, module)

    assert integration_conftest._loaded_module(qualified) is module


def test_onec_workflow_retains_duration_and_seed_usage_evidence() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--durations=10" in text
    assert "integration_seconds=" in text
    assert "onec-slowest-tests.txt" in text
    assert "seed-session-summary.json" in text
    for required in (
        "onec-empty",
        "onec-loaded",
        "onec-ready",
        "enterprise-cc-skills",
        "enterprise-runtime",
    ):
        assert required in text
