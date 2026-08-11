from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "test-onec-fixture.ps1"


@pytest.mark.integration
@pytest.mark.onec
def test_onec_fixture_round_trip(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("real 1C integration requires the configured Windows runner")

    diagnostics = Path(os.environ.get("CI_RESULTS_DIR", tmp_path / "onec-fixture-results"))
    diagnostics.mkdir(parents=True, exist_ok=True)

    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT),
            "-DiagnosticsDir",
            str(diagnostics),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )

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
