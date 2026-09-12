from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.integration.onec_baseline import OneCTestBaseline, OneCTestBaselineError


def _baseline(tmp_path: Path) -> Path:
    root = tmp_path / "baseline"
    root.mkdir()
    (root / "1Cv8.1CD").write_bytes(b"verified-database")
    nested = root / "nested"
    nested.mkdir()
    (nested / "evidence.bin").write_bytes(b"stable")
    return root


def test_shared_onec_baseline_clones_byte_identical_tree(tmp_path: Path) -> None:
    baseline = OneCTestBaseline.capture(Path(sys.executable), _baseline(tmp_path))

    clone = baseline.clone_to(tmp_path / "clone")

    assert (clone / "1Cv8.1CD").read_bytes() == b"verified-database"
    assert (clone / "nested" / "evidence.bin").read_bytes() == b"stable"
    baseline.assert_pristine()


def test_shared_onec_baseline_rejects_source_drift_before_clone(tmp_path: Path) -> None:
    root = _baseline(tmp_path)
    baseline = OneCTestBaseline.capture(Path(sys.executable), root)
    (root / "1Cv8.1CD").write_bytes(b"drifted")

    with pytest.raises(OneCTestBaselineError, match="changed after verification"):
        baseline.clone_to(tmp_path / "clone")

    assert not (tmp_path / "clone").exists()
