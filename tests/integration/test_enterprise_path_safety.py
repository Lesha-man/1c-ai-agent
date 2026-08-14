from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.enterprise._cc1c_paths import require_child


def test_run_owned_child_rejects_linked_ancestor(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    outside = tmp_path / "outside"
    run_root.mkdir()
    outside.mkdir()
    linked = run_root / "linked"
    try:
        linked.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink is unavailable on this runner: {exc}")

    with pytest.raises(ValueError, match="ancestor"):
        require_child(linked / "fixture", run_root, "infobase_path")


def test_run_owned_missing_child_under_real_parent_is_allowed(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    run_root.mkdir()

    require_child(run_root / "future-apache", run_root, "apache_root")


def test_run_owned_child_rejects_windows_reparse_ancestor(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows junction regression")
    run_root = tmp_path / "run"
    outside = tmp_path / "outside"
    run_root.mkdir()
    outside.mkdir()
    junction = run_root / "junction"
    result = os.system(f'mklink /J "{junction}" "{outside}" >NUL 2>NUL')
    if result != 0 or not junction.exists():
        pytest.skip("junction creation is unavailable on this runner")

    with pytest.raises(ValueError, match="ancestor"):
        require_child(junction / "runtime", run_root, "runtime_root")
