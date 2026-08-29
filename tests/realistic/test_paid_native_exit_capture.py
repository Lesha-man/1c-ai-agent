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


def _write_bounded_capture_source(tmp_path: Path) -> Path:
    text = RUNNER.read_text(encoding="utf-8")
    marker = "Add-Type -TypeDefinition @'\n"
    start = text.index(marker) + len(marker)
    end = text.index("\n'@", start)
    source = tmp_path / "bounded_capture.cs"
    source.write_text(text[start:end], encoding="utf-8")
    return source


def test_paid_runner_uses_owned_process_streams_for_native_exit_capture() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index('$phase = "candidate-execution"')
    end = text.index('$phase = "broker-budget-read"', start)
    block = text[start:end]

    start_info = block.index("$candidateStartInfo = [Diagnostics.ProcessStartInfo]::new()")
    stdout = block.index("$candidateStartInfo.RedirectStandardOutput = $true")
    stderr = block.index("$candidateStartInfo.RedirectStandardError = $true")
    process = block.index("$candidateProcess = [Diagnostics.Process]::new()")
    invocation = block.index("$candidateProcess.Start()")
    handle = block.index("$candidateHandle = $candidateProcess.Handle")
    capture = block.index("[OnecAiBoundedStreamCapture]::Start(")
    waited = block.index("$candidateProcess.WaitForExit($CandidateLogPollMilliseconds)")
    captured = block.index("$benchmarkExit = $candidateProcess.ExitCode")
    completed = block.index("$candidateCompleted = $true")

    assert start_info < stdout < stderr < process < invocation < handle < capture
    assert capture < waited < captured < completed
    assert "$previousErrorActionPreference = $ErrorActionPreference" not in block
    assert '& python .\\scripts\\run-realistic-benchmark.py' not in block
    assert "-RedirectStandardOutput $localStdout" not in block
    assert "-RedirectStandardError $localStderr" not in block


def test_windows_powershell_bounded_stream_capture_keeps_exact_native_exit(
    tmp_path: Path,
) -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")

    capture_source = _write_bounded_capture_source(tmp_path)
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
    environment["ONEC_CAPTURE_SOURCE"] = str(capture_source)
    environment["ONEC_STDERR_CHILD"] = str(child)
    environment["ONEC_STDOUT_LOG"] = str(stdout_log)
    environment["ONEC_STDERR_LOG"] = str(stderr_log)

    command = r"""
$ErrorActionPreference = "Stop"
Add-Type -Path $env:ONEC_CAPTURE_SOURCE
$startInfo = [Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = "python"
$startInfo.Arguments = '"' + $env:ONEC_STDERR_CHILD + '"'
$startInfo.UseShellExecute = $false
$startInfo.RedirectStandardOutput = $true
$startInfo.RedirectStandardError = $true
$startInfo.CreateNoWindow = $true
$process = [Diagnostics.Process]::new()
$process.StartInfo = $startInfo
if (-not $process.Start()) {
    throw "native child failed to start"
}
$handle = $process.Handle
if ($handle -eq [IntPtr]::Zero) {
    throw "invalid native process handle"
}
$quota = [OnecAiBoundedOutputQuota]::new([int64](1024 * 1024))
$stdoutTask = [OnecAiBoundedStreamCapture]::Start(
    $process.StandardOutput.BaseStream,
    $env:ONEC_STDOUT_LOG,
    $quota
)
$stderrTask = [OnecAiBoundedStreamCapture]::Start(
    $process.StandardError.BaseStream,
    $env:ONEC_STDERR_LOG,
    $quota
)
$tasks = [Threading.Tasks.Task[]]@($stdoutTask, $stderrTask)
$completed = $process.WaitForExit(30000)
if (-not $completed) {
    $process.Kill()
    [void]$process.WaitForExit(5000)
    throw "native child timed out"
}
$process.WaitForExit()
if (-not [Threading.Tasks.Task]::WaitAll($tasks, 30000)) {
    throw "bounded stream capture timed out"
}
$process.Refresh()
[ordered]@{
    captured = $process.ExitCode
    completed = $completed
    has_exited = $process.HasExited
    exceeded = $quota.Exceeded
    captured_bytes = $quota.TotalBytes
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
    assert payload["captured"] == 7
    assert payload["completed"] is True
    assert payload["has_exited"] is True
    assert payload["exceeded"] is False
    assert payload["captured_bytes"] > 0
    assert "native stdout" in _decode_powershell_redirect(stdout_log)
    assert "native diagnostic" in _decode_powershell_redirect(stderr_log)


def test_windows_powershell_bounded_stream_capture_hard_caps_combined_bytes(
    tmp_path: Path,
) -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")

    capture_source = _write_bounded_capture_source(tmp_path)
    child = tmp_path / "noisy_child.py"
    child.write_text(
        "import sys\n"
        "chunk = b'x' * 65536\n"
        "while True:\n"
        "    sys.stdout.buffer.write(chunk)\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.stderr.buffer.write(chunk)\n"
        "    sys.stderr.buffer.flush()\n",
        encoding="utf-8",
    )
    stdout_log = tmp_path / "bounded-stdout.log"
    stderr_log = tmp_path / "bounded-stderr.log"
    environment = dict(os.environ)
    environment["ONEC_CAPTURE_SOURCE"] = str(capture_source)
    environment["ONEC_NOISY_CHILD"] = str(child)
    environment["ONEC_STDOUT_LOG"] = str(stdout_log)
    environment["ONEC_STDERR_LOG"] = str(stderr_log)

    command = r"""
$ErrorActionPreference = "Stop"
Add-Type -Path $env:ONEC_CAPTURE_SOURCE
$limit = [int64]65536
$startInfo = [Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = "python"
$startInfo.Arguments = '"' + $env:ONEC_NOISY_CHILD + '"'
$startInfo.UseShellExecute = $false
$startInfo.RedirectStandardOutput = $true
$startInfo.RedirectStandardError = $true
$startInfo.CreateNoWindow = $true
$process = [Diagnostics.Process]::new()
$process.StartInfo = $startInfo
if (-not $process.Start()) {
    throw "noisy child failed to start"
}
$quota = [OnecAiBoundedOutputQuota]::new($limit)
$stdoutTask = [OnecAiBoundedStreamCapture]::Start(
    $process.StandardOutput.BaseStream,
    $env:ONEC_STDOUT_LOG,
    $quota
)
$stderrTask = [OnecAiBoundedStreamCapture]::Start(
    $process.StandardError.BaseStream,
    $env:ONEC_STDERR_LOG,
    $quota
)
$tasks = [Threading.Tasks.Task[]]@($stdoutTask, $stderrTask)
$deadline = [DateTime]::UtcNow.AddSeconds(20)
while (-not $process.WaitForExit(10)) {
    if ($quota.Exceeded) {
        $process.Kill()
        break
    }
    if ([DateTime]::UtcNow -ge $deadline) {
        $process.Kill()
        throw "noisy child did not hit capture limit"
    }
}
if (-not $process.HasExited) {
    $process.Kill()
}
if (-not $process.WaitForExit(5000)) {
    throw "noisy child did not terminate"
}
if (-not [Threading.Tasks.Task]::WaitAll($tasks, 30000)) {
    throw "bounded stream capture did not finish"
}
[ordered]@{
    exceeded = $quota.Exceeded
    captured_bytes = $quota.TotalBytes
    stdout_bytes = [IO.FileInfo]::new($env:ONEC_STDOUT_LOG).Length
    stderr_bytes = [IO.FileInfo]::new($env:ONEC_STDERR_LOG).Length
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
    assert payload["exceeded"] is True
    assert payload["captured_bytes"] == 65536
    assert payload["stdout_bytes"] + payload["stderr_bytes"] == 65536
