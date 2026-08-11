from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "test-onec-fixture.ps1"


def _run_harness(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT),
            *arguments,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )


def _require_windows() -> None:
    if os.name != "nt":
        pytest.skip("real 1C integration requires the configured Windows runner")


@pytest.mark.integration
@pytest.mark.onec
def test_onec_fixture_round_trip(tmp_path: Path) -> None:
    _require_windows()

    diagnostics = Path(
        os.environ.get("CI_RESULTS_DIR", str(tmp_path / "onec-fixture-results"))
    )
    diagnostics.mkdir(parents=True, exist_ok=True)

    completed = _run_harness("-DiagnosticsDir", str(diagnostics))

    if completed.returncode != 0:
        pytest.fail(
            "1C fixture round-trip failed. Inspect the onec-smoke-results artifact.\n"
            f"stdout:\n{completed.stdout[-8000:]}\n"
            f"stderr:\n{completed.stderr[-8000:]}"
        )

    summary = diagnostics / "fixture-summary.txt"
    cleanup = diagnostics / "fixture-cleanup.txt"
    assert summary.is_file(), "fixture harness did not persist success evidence"
    assert "status=success" in summary.read_text(encoding="utf-8-sig")
    assert cleanup.is_file(), "fixture harness did not persist cleanup evidence"
    assert "cleanup=success" in cleanup.read_text(encoding="utf-8-sig")


@pytest.mark.integration
@pytest.mark.onec
def test_onec_fixture_cleans_up_after_assertion_failure(tmp_path: Path) -> None:
    _require_windows()

    diagnostics_root = Path(
        os.environ.get("CI_RESULTS_DIR", str(tmp_path / "onec-fixture-results"))
    )
    diagnostics = diagnostics_root / "forced-failure"
    run_root = tmp_path / "forced-failure-run"
    diagnostics.mkdir(parents=True, exist_ok=True)

    completed = _run_harness(
        "-DiagnosticsDir",
        str(diagnostics),
        "-RunRoot",
        str(run_root),
        "-ExpectedBaselineValue",
        "missing-baseline-marker",
    )

    assert completed.returncode != 0, "controlled assertion failure unexpectedly succeeded"
    assert not run_root.exists(), "temporary 1C run directory survived a failed assertion"

    failure = diagnostics / "fixture-failure.txt"
    cleanup = diagnostics / "fixture-cleanup.txt"
    assert failure.is_file(), "failed fixture run did not preserve failure diagnostics"
    assert "expected baseline marker" in failure.read_text(encoding="utf-8-sig")
    assert cleanup.is_file(), "failed fixture run did not preserve cleanup evidence"
    assert "cleanup=success" in cleanup.read_text(encoding="utf-8-sig")
