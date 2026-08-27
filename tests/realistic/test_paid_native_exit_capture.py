from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def _available_powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def _decode_powershell_redirect(path: Path) -> str:
    payload = path.read_bytes()
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        return payload.decode("utf-16")
    return payload.decode("utf-8", errors="replace")


def test_paid_runner_temporarily_relaxes_native_stderr_error_policy() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index('$phase = "candidate-execution"')
    end = text.index('$phase = "broker-budget-read"', start)
    block = text[start:end]

    saved = block.index("$previousErrorActionPreference = $ErrorActionPreference")
    relaxed = block.index('$ErrorActionPreference = "Continue"')
    invocation = block.index("& python .\\scripts\\run-realistic-benchmark.py")
    captured = block.index("$benchmarkExit = $LASTEXITCODE")
    completed = block.index("$candidateCompleted = $true")
    restored = block.index("$ErrorActionPreference = $previousErrorActionPreference")

    assert saved < relaxed < invocation < captured < completed < restored
    assert "*> $localLog" in block


def test_windows_powershell_native_stderr_keeps_exact_exit_capture(tmp_path: Path) -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")

    child = tmp_path / "stderr_exit.py"
    child.write_text(
        "import sys\n"
        "sys.stderr.write('native diagnostic\\n')\n"
        "sys.stderr.flush()\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    local_log = tmp_path / "candidate-local.log"
    environment = dict(os.environ)
    environment["ONEC_STDERR_CHILD"] = str(child)
    environment["ONEC_STDERR_LOCAL_LOG"] = str(local_log)

    command = r"""
$ErrorActionPreference = "Stop"
$captured = -1
$completed = $false
$previousErrorActionPreference = $ErrorActionPreference
try {
    $ErrorActionPreference = "Continue"
    & python $env:ONEC_STDERR_CHILD *> $env:ONEC_STDERR_LOCAL_LOG
    $captured = $LASTEXITCODE
    $completed = $true
}
finally {
    $ErrorActionPreference = $previousErrorActionPreference
}
[ordered]@{
    captured = $captured
    completed = $completed
    restored = [string]$ErrorActionPreference
} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload == {"captured": 7, "completed": True, "restored": "Stop"}
    assert local_log.is_file()
    assert "native diagnostic" in _decode_powershell_redirect(local_log)
