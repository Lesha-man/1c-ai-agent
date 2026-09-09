from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def test_paid_runtime_uses_measured_owner_cf_operation_timeout_only() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "model_timeout_seconds = 120" in workflow
    assert "operation_timeout_seconds = 900" in workflow
    assert "operation_timeout_seconds = 180" not in workflow


def test_candidate_process_has_trusted_watchdog_heartbeat_and_hard_live_log_cap() -> None:
    runner = RUNNER.read_text(encoding="utf-8")
    candidate_start = runner.index('$phase = "candidate-execution"')
    candidate_end = runner.index('$phase = "broker-budget-read"')
    candidate = runner[candidate_start:candidate_end]

    assert "$CandidateTimeoutSeconds = 6300" in runner
    assert "$CandidateHeartbeatSeconds = 60" in runner
    assert "$CandidateLogPollMilliseconds = 100" in runner
    assert "$MaxCandidateLiveLogBytes = 64 * 1024 * 1024" in runner
    assert "public sealed class OnecAiBoundedOutputQuota" in runner
    assert "Interlocked.CompareExchange(ref _totalBytes" in runner
    assert "int allowed = quota.Claim(read);" in runner
    assert "destination.Write(buffer, 0, allowed);" in runner
    assert "destination.Write(buffer, 0, read);" not in runner
    assert "public sealed class OnecAiProcessJob" in runner
    assert "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in runner
    assert '"-S"' in candidate
    assert '"-c", (ConvertTo-NativeArgument $candidateBootstrap)' in candidate
    assert "$env:ONEC_CANDIDATE_JOB_GATE = $candidateGate" in candidate
    assert "$candidateStartInfo.RedirectStandardOutput = $true" in candidate
    assert "$candidateStartInfo.RedirectStandardError = $true" in candidate
    assert "[OnecAiBoundedStreamCapture]::Start(" in candidate
    assert "function Test-CandidateCaptureFailure" in runner
    assert "$task.IsFaulted -or $task.IsCanceled" in runner
    capture_failure = candidate.index("Test-CandidateCaptureFailure $captureTasks")
    quota_failure = candidate.index("if ($captureQuota.Exceeded)")
    assert capture_failure < quota_failure
    assert 'throw "Candidate output capture failed."' in candidate
    assert "$captureQuota.Exceeded" in candidate
    assert "$candidateProcess.WaitForExit($CandidateLogPollMilliseconds)" in candidate
    assert "Complete-CandidateCaptures $captureTasks" in candidate
    assert "Stop-OwnedProcessTree -Process $candidateProcess -Job $candidateJob" in candidate
    assert "if ($candidateStarted -or $null -eq $candidateError)" in candidate
    assert '@("/PID", [string]$Process.Id, "/T", "/F")' in runner
    assert "$killer.ExitCode -ne 0" in runner
    assert 'throw "Trusted candidate process-tree termination was not confirmed."' in runner
    assert "Paid benchmark heartbeat: phase=candidate-execution" in candidate
    assert 'throw "Candidate realistic benchmark exceeded trusted wall-time limit."' in candidate
    assert 'throw "Candidate realistic benchmark log exceeded trusted byte limit."' in candidate
    assert "-RedirectStandardOutput $localStdout" not in candidate
    assert "-RedirectStandardError $localStderr" not in candidate
    assert "& python .\\scripts\\run-realistic-benchmark.py" not in candidate


def test_candidate_raw_log_is_bounded_and_copied_before_runner_local_cleanup() -> None:
    runner = RUNNER.read_text(encoding="utf-8")

    bounded = runner.index("Write-BoundedCandidateLog")
    copy = runner.index(
        "Copy-Item -LiteralPath $trustedLocalLog -Destination $retainedLog -ErrorAction Stop"
    )
    cleanup = runner.index(
        "foreach ($localPath in @($output, $localLog, $localStdout, $localStderr, $readyFile, $candidateGate))"
    )

    assert bounded < copy < cleanup
    assert "$MaxRetainedCandidateLogBytes = 4 * 1024 * 1024" in runner
    assert 'Join-Path $evidence "candidate-raw.log"' in runner
    assert "Assert-ContainedPath `" in runner
    assert '$localLog $runnerTemp "private realistic candidate log"' in runner
    assert "$logItem.PSIsContainer -or ($logItem.Attributes -band $ReparsePoint)" in runner
    assert 'throw "Refusing to overwrite retained private candidate log."' in runner
    assert "Get-Content -LiteralPath $trustedLocalLog" not in runner
    assert (
        "Remove-RunOwnedLocalState -Path $localPath -RunnerTemp $runnerTemp "
        "-DeadlineUtc $cleanupDeadlineUtc"
    ) in runner[cleanup:]


def test_broker_budget_read_has_explicit_request_timeout() -> None:
    runner = RUNNER.read_text(encoding="utf-8")

    start = runner.index('$phase = "broker-budget-read"')
    end = runner.index('$phase = "candidate-report-validation"')
    block = runner[start:end]

    assert "$BrokerRequestTimeoutSeconds = 10" in runner
    assert "-TimeoutSec $BrokerRequestTimeoutSeconds" in block
    assert 'throw "Trusted paid-budget broker budget read failed."' in block

    assert "$paidInput = [int64]$BrokerUsage.charged_input_tokens" in runner
    assert "$paidOutput = [int64]$BrokerUsage.charged_output_tokens" in runner
    assert "$BrokerUsage.charged.input_tokens" not in runner
    assert "$BrokerUsage.charged.output_tokens" not in runner


def test_candidate_machine_report_is_bounded_before_json_parse() -> None:
    runner = RUNNER.read_text(encoding="utf-8")
    start = runner.index('$phase = "candidate-report-validation"')
    end = runner.index('$phase = "trusted-summary-validation"')
    block = runner[start:end]

    assert "$MaxCandidateReportBytes = 4 * 1024 * 1024" in runner
    missing = block.index("Test-Path -LiteralPath $reportPath -PathType Leaf")
    root_check = block.index('Assert-RealDirectory $output "candidate realistic output"')
    length_check = block.index("Get-RunOwnedFileLength `", root_check)
    limit_check = block.index("$reportBytes -gt $MaxCandidateReportBytes", length_check)
    read = block.index("Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json", limit_check)
    assert missing < root_check < length_check < limit_check < read
    assert 'throw "Candidate realistic benchmark report exceeded trusted byte limit."' in block


def test_broker_shutdown_has_explicit_timeout_inside_integrity_deadline() -> None:
    runner = RUNNER.read_text(encoding="utf-8")
    start = runner.index(
        "finally {\n    $integrityDeadlineUtc = "
        "[DateTime]::UtcNow.AddSeconds($IntegrityTimeoutSeconds)"
    )
    end = runner.index("    try {\n        if (-not (Test-Path -LiteralPath $sourceRoot", start)
    block = runner[start:end]

    assert "$BrokerShutdownTimeoutMilliseconds = 5000" in runner
    assert "Assert-CleanupDeadline $integrityDeadlineUtc" in block
    assert "$process.WaitForExit($BrokerShutdownTimeoutMilliseconds)" in block
    assert 'throw "Trusted paid-budget broker did not terminate during cleanup."' in block
    assert "Wait-Process -Id $process.Id" not in block


def test_workflow_uploads_raw_failure_log_separately_before_evidence_cleanup() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    raw_upload = workflow.index("- name: Upload private candidate failure log")
    sanitized_upload = workflow.index("- name: Upload sanitized benchmark evidence only")
    cleanup = workflow.index("- name: Remove local sanitized evidence")

    assert raw_upload < sanitized_upload < cleanup
    raw_block = workflow[raw_upload:sanitized_upload]
    assert "if: failure() && env.PRIVATE_REALISTIC_EVIDENCE != ''" in raw_block
    assert (
        "private-realistic-candidate-log-${{ github.run_id }}-${{ github.run_attempt }}"
        in raw_block
    )
    assert "${{ env.PRIVATE_REALISTIC_EVIDENCE }}/candidate-raw.log" in raw_block
    assert "if-no-files-found: ignore" in raw_block
    assert "retention-days: 3" in raw_block

    sanitized_block = workflow[sanitized_upload:cleanup]
    assert "${{ env.PRIVATE_REALISTIC_EVIDENCE }}/trusted-realistic-summary.json" in sanitized_block
    assert "candidate-raw.log" not in sanitized_block
    assert "retention-days: 30" in sanitized_block
