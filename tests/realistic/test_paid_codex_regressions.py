from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def _available_powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def _write_embedded_csharp(tmp_path: Path) -> Path:
    text = RUNNER.read_text(encoding="utf-8")
    marker = "Add-Type -TypeDefinition @'\n"
    start = text.index(marker) + len(marker)
    end = text.index("\n'@", start)
    source = tmp_path / "paid_runner_helpers.cs"
    source.write_text(text[start:end], encoding="utf-8")
    return source


def _candidate_bootstrap(text: str) -> str:
    match = re.search(r'^\s*\$candidateBootstrap = "([^"]+)"\s*$', text, re.MULTILINE)
    assert match is not None
    return match.group(1)


def test_oversized_report_has_specific_sanitized_diagnostic() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    mapper_start = text.index("function Get-SanitizedFailureCode")
    mapper_end = text.index("function Get-SanitizedBrokerUsage", mapper_start)
    mapper = text[mapper_start:mapper_end]

    assert (
        'if ($message -eq "Candidate realistic benchmark report exceeded trusted byte limit.")'
        in mapper
    )
    assert 'return "candidate-report-limit"' in mapper


def test_candidate_code_is_gated_until_job_assignment() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index('$phase = "candidate-execution"')
    end = text.index('$phase = "broker-budget-read"', start)
    candidate = text[start:end]

    create_job = candidate.index("$candidateJob = [OnecAiProcessJob]::new()")
    bootstrap = candidate.index("$candidateBootstrap = ")
    start_process = candidate.index("$candidateProcess.Start()")
    mark_started = candidate.index("$candidateStarted = $true", start_process)
    assign_job = candidate.index("$candidateJob.Assign($candidateProcess)")
    mark_assigned = candidate.index("$candidateJobAssigned = $true", assign_job)
    release_gate = candidate.index("[IO.FileMode]::CreateNew", mark_assigned)
    capture = candidate.index("[OnecAiBoundedStreamCapture]::Start(", release_gate)
    root_exit = candidate.index("$benchmarkExit = $candidateProcess.ExitCode")
    terminate_job = candidate.index("$candidateJob.Terminate()", root_exit)
    complete_capture = candidate.index("Complete-CandidateCaptures $captureTasks", terminate_job)

    assert create_job < bootstrap < start_process < mark_started < assign_job
    assert assign_job < mark_assigned < release_gate < capture
    assert root_exit < terminate_job < complete_capture
    assert '"-S"' in candidate
    assert '"-c", (ConvertTo-NativeArgument $candidateBootstrap)' in candidate
    assert "$env:ONEC_CANDIDATE_JOB_GATE = $candidateGate" in candidate
    assert "$candidateJobAssigned = $false" in candidate
    assert "if ($candidateJobAssigned)" in candidate
    assert "Stop-OwnedProcessTree -Process $candidateProcess -Job $candidateJob" in candidate
    assert "Stop-OwnedProcessTree -Process $candidateProcess -Job $null" in candidate
    assert 'throw "Trusted candidate job ownership could not be established."' in text


def test_trusted_bootstrap_does_not_run_candidate_before_gate(tmp_path: Path) -> None:
    text = RUNNER.read_text(encoding="utf-8")
    bootstrap = _candidate_bootstrap(text)
    gate = tmp_path / "job-assigned.ready"
    marker = tmp_path / "candidate-ran.txt"
    child = tmp_path / "candidate.py"
    child.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "Path(sys.argv[1]).write_text('ran', encoding='ascii')\n",
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment["ONEC_CANDIDATE_JOB_GATE"] = str(gate)

    process = subprocess.Popen(
        [sys.executable, "-S", "-c", bootstrap, str(child), str(marker)],
        cwd=tmp_path,
        env=environment,
    )
    try:
        time.sleep(0.3)
        assert process.poll() is None
        assert not marker.exists()
        gate.write_text("assigned", encoding="ascii")
        assert process.wait(timeout=10) == 0
        assert marker.read_text(encoding="ascii") == "ran"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_windows_job_object_kills_descendant_after_launcher_exits(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows Job Objects require Windows")
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")

    helper_source = _write_embedded_csharp(tmp_path)
    launcher = tmp_path / "job_launcher.py"
    go_file = tmp_path / "go.txt"
    pid_file = tmp_path / "descendant.pid"
    launcher.write_text(
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        "go_file, pid_file = sys.argv[1:3]\n"
        "while not os.path.exists(go_file):\n"
        "    time.sleep(0.02)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "with open(pid_file, 'w', encoding='ascii') as stream:\n"
        "    stream.write(str(child.pid))\n"
        "    stream.flush()\n",
        encoding="utf-8",
    )

    environment = dict(os.environ)
    environment["ONEC_JOB_HELPERS"] = str(helper_source)
    environment["ONEC_JOB_LAUNCHER"] = str(launcher)
    environment["ONEC_JOB_GO"] = str(go_file)
    environment["ONEC_JOB_PID"] = str(pid_file)
    command = r"""
$ErrorActionPreference = "Stop"
Add-Type -Path $env:ONEC_JOB_HELPERS
$job = [OnecAiProcessJob]::new()
$launcher = $null
$descendantPid = 0
try {
    $startInfo = [Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = "python"
    $startInfo.Arguments = (
        '"' + $env:ONEC_JOB_LAUNCHER + '" "' +
        $env:ONEC_JOB_GO + '" "' + $env:ONEC_JOB_PID + '"'
    )
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $launcher = [Diagnostics.Process]::new()
    $launcher.StartInfo = $startInfo
    if (-not $launcher.Start()) {
        throw "launcher failed to start"
    }
    $handle = $launcher.Handle
    if ($handle -eq [IntPtr]::Zero) {
        throw "launcher returned invalid handle"
    }
    $job.Assign($launcher)
    [IO.File]::WriteAllText($env:ONEC_JOB_GO, "go")

    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    while (-not (Test-Path -LiteralPath $env:ONEC_JOB_PID -PathType Leaf)) {
        if ([DateTime]::UtcNow -ge $deadline) {
            throw "descendant pid was not published"
        }
        Start-Sleep -Milliseconds 20
    }
    if (-not $launcher.WaitForExit(5000)) {
        throw "launcher did not exit"
    }
    $descendantPid = [int][IO.File]::ReadAllText($env:ONEC_JOB_PID)
    if ($null -eq (Get-Process -Id $descendantPid -ErrorAction SilentlyContinue)) {
        throw "descendant exited before job termination"
    }

    $job.Terminate()
    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    while ($null -ne (Get-Process -Id $descendantPid -ErrorAction SilentlyContinue)) {
        if ([DateTime]::UtcNow -ge $deadline) {
            throw "job termination left descendant alive"
        }
        Start-Sleep -Milliseconds 20
    }
    [ordered]@{ launcher_exited = $true; descendant_terminated = $true } |
        ConvertTo-Json -Compress
}
finally {
    if ($descendantPid -gt 0) {
        Stop-Process -Id $descendantPid -Force -ErrorAction SilentlyContinue
    }
    if ($null -ne $launcher) {
        if (-not $launcher.HasExited) {
            $launcher.Kill()
            [void]$launcher.WaitForExit(5000)
        }
        $launcher.Dispose()
    }
    $job.Dispose()
}
"""
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=25,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload == {"launcher_exited": True, "descendant_terminated": True}


def test_post_candidate_integrity_has_own_deadline_and_cleanup_gets_fresh_budget() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    assert "$IntegrityTimeoutSeconds = 180" in text
    assert "$CleanupTimeoutSeconds = 300" in text

    outer_finally = text.index("finally {", text.index("$failurePhase = $phase"))
    final_block = text[outer_finally:]
    integrity_deadline = final_block.index(
        "$integrityDeadlineUtc = [DateTime]::UtcNow.AddSeconds($IntegrityTimeoutSeconds)"
    )
    fingerprint = final_block.index("$sourceAfter = Get-TreeFingerprint", integrity_deadline)
    bounded_hash = final_block.index("Get-DeadlineBoundedFileSha256", fingerprint)
    integrity_catch = final_block.index("catch {", bounded_hash)
    cleanup_deadline = final_block.index(
        "$cleanupDeadlineUtc = [DateTime]::UtcNow.AddSeconds($CleanupTimeoutSeconds)",
        integrity_catch,
    )
    owned_cleanup = final_block.index("Remove-OwnedPreparedRun -RunRoot", cleanup_deadline)

    assert integrity_deadline < fingerprint < bounded_hash < integrity_catch
    assert integrity_catch < cleanup_deadline < owned_cleanup
    integrity_block = final_block[integrity_deadline:cleanup_deadline]
    cleanup_block = final_block[cleanup_deadline:]
    assert "-DeadlineUtc $integrityDeadlineUtc" in integrity_block
    assert "-DeadlineUtc $cleanupDeadlineUtc" in cleanup_block


def test_post_candidate_cf_hash_streams_with_deadline_aware_reads() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index("function Get-DeadlineBoundedFileSha256")
    end = text.index("function ", start + len("function Get-DeadlineBoundedFileSha256"))
    block = text[start:end]

    assert "[IO.FileStream]::new(" in block
    assert "[IO.FileOptions]::Asynchronous" in block
    assert ".ReadAsync(" in block
    assert ".Wait(" in block
    assert "Assert-CleanupDeadline $DeadlineUtc" in block
    assert "TransformBlock" in block
    assert "TransformFinalBlock" in block
    assert "Get-FileHash" not in block

    final_cf = text.index("$finalCfItem = Get-Item -LiteralPath $ExpectedCfPath")
    final_block = text[final_cf:]
    assert "Get-DeadlineBoundedFileSha256" in final_block
    assert "-DeadlineUtc $integrityDeadlineUtc" in final_block
    assert "Get-FileHash -LiteralPath $ExpectedCfPath" not in final_block


def test_deadline_bounded_hash_matches_sha256_and_rejects_expired_deadline(
    tmp_path: Path,
) -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")

    payload = (b"deadline-bounded-hash\n" * 8192) + b"tail"
    target = tmp_path / "payload.bin"
    target.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    environment = dict(os.environ)
    environment["ONEC_PAID_RUNNER"] = str(RUNNER)
    environment["ONEC_HASH_TARGET"] = str(target)

    command = r"""
$ErrorActionPreference = "Stop"
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:ONEC_PAID_RUNNER,
    [ref]$tokens,
    [ref]$errors
)
if ($errors.Count -ne 0) {
    throw "runner parse failed"
}
$deadlineFunction = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq "Assert-CleanupDeadline"
}, $true)
$hashFunction = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq "Get-DeadlineBoundedFileSha256"
}, $true)
if ($null -eq $deadlineFunction -or $null -eq $hashFunction) {
    throw "required bounded hash functions are missing"
}
Invoke-Expression $deadlineFunction.Extent.Text
Invoke-Expression $hashFunction.Extent.Text
$digest = Get-DeadlineBoundedFileSha256 `
    -Path $env:ONEC_HASH_TARGET `
    -DeadlineUtc ([DateTime]::UtcNow.AddSeconds(10))
$expiredRejected = $false
try {
    [void](Get-DeadlineBoundedFileSha256 `
        -Path $env:ONEC_HASH_TARGET `
        -DeadlineUtc ([DateTime]::UtcNow.AddSeconds(-1)))
}
catch {
    $expiredRejected = $true
}
[ordered]@{ digest = $digest; expired_rejected = $expiredRejected } |
    ConvertTo-Json -Compress
"""
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=20,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    result_payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert result_payload["digest"] == expected
    assert result_payload["expired_rejected"] is True
