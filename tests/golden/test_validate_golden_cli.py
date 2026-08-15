from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tests.golden import pack


def test_cli_rejects_report_inside_materialized_destination(tmp_path: Path) -> None:
    destination = tmp_path / "golden-run"
    report = destination / ".golden-run.json"
    script = pack.ROOT / "scripts" / "validate-golden-pack.py"

    completed = subprocess.run(
        (
            sys.executable,
            str(script),
            "--materialize",
            "code-business-rule",
            "--destination",
            str(destination),
            "--report",
            str(report),
        ),
        cwd=pack.ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 2
    assert "--report must be outside --destination" in completed.stderr
    assert not destination.exists()
