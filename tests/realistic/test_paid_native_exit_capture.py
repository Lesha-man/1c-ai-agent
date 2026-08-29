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


def test_paid_runner_uses_owned_process_redirects_for_native_exit_capture() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index('$phase = "candidate-execution"')
    end = text.index('$phase = "broker-budget-read"', start)
    block = text[start:end]

    invocation = block.index("$candidateProcess = Start-Process")
    stdout = block.index("-RedirectStandardOutput $localStdout")
    stderr = block.index("-RedirectStandardError $localStderr")
    handle = block.index("$candidateHandle = $candidateProcess.Handle")
    waited = block.index("$candidateProcess.WaitForExit($CandidateLogPollMilliseconds)")
    captured = block.index("$benchmarkExit = $candidateProcess.ExitCode")
    completed = block.index("$candidateCompleted = $true")

    assert invocation < stdout < stderr < handle < waited < captured < completed
    assert "$previousErrorActionPreference = $ErrorActionPreference" not in block
    assert '& python .\\scripts\\run-realistic-benchmark.py' not in block


def test_windows_powershell_owned_process_stderr_keeps_exact_exit_capture(tmp_path: Path) -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")

    child = tmp_path / "stderr_exit.py"
    child.write_text(
        "import sys\n"
        "sys.stdout.write('native stdout\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('native diagnostic\\n')\n"
        "sys.stderr.flush()\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    stdout_log = tmp_path / "candidate-stdout.log"
    stderr_log = tmp_path / "candidate-stderr.log"
    environment = dict(os.environ)
    environment["ONEC_STDERR_CHILD"] = str(child)
    environment["ONEC_STDOUT_LOG"] = str(stdout_log)
    environment["ONEC_STDERR_LOG"] = str(stderr_log)

    command = r"""
$ErrorActionPreference = "Stop"
$process = Start-Process `
    -FilePath "python" `
    -ArgumentList @($env:ONEC_STDERR_CHILD) `
    -RedirectStandardOutput $env:ONEC_STDOUT_LOG `
    -RedirectStandardError $env:ONEC_STDERR_LOG `
    -PassThru `
    -NoNewWindow
$handle = $process.Handle
if ($handle -eq [IntPtr]::Zero) {
    throw "invalid native process handle"
}
$completed = $process.WaitForExit(30000)
if (-not $completed) {
    Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    throw "native child timed out"
}
$process.WaitForExit()
$process.Refresh()
[ordered]@{
    captured = $process.ExitCode
    completed = $completed
    has_exited = $process.HasExited
} | ConvertTo-Json -Compress
$process.Dispose()
"""
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=35,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload == {"captured": 7, "completed": True, "has_exited": True}
    assert "native stdout" in _decode_powershell_redirect(stdout_log)
    assert "native diagnostic" in _decode_powershell_redirect(stderr_log)
