from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"


def _runner_text() -> str:
    return RUNNER.read_text(encoding="utf-8")


def _section(text: str, start: str, end: str) -> str:
    start_index = text.index(start)
    return text[start_index : text.index(end, start_index)]


def _quoted_lines(block: str) -> list[str]:
    values: list[str] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if line.startswith('"'):
            line = line.removesuffix(",")
            assert line.endswith('"')
            values.append(line[1:-1])
    return values


def _quoted_mapping(block: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line.startswith('"'):
            continue
        message, separator, code = line.partition('" = "')
        assert separator and code.endswith('"')
        pairs[message[1:]] = code[:-1]
    return pairs


def _available_powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def test_paid_runner_parses_with_available_powershell() -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell parser is unavailable")
    environment = dict(os.environ)
    environment["ONEC_PAID_RUNNER_PARSE_PATH"] = str(RUNNER)
    command = r"""
$tokens = $null
$errors = $null
[System.Management.Automation.Language.Parser]::ParseFile(
    $env:ONEC_PAID_RUNNER_PARSE_PATH,
    [ref]$tokens,
    [ref]$errors
) | Out-Null
if ($errors.Count -ne 0) {
    foreach ($item in $errors) {
        Write-Error $item.Message
    }
    exit 1
}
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


def test_invalid_product_commit_persists_bounded_precondition_summary(tmp_path: Path) -> None:
    powershell = _available_powershell()
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    invalid_product_commit = "private-not-a-sha-" + ("x" * 512)
    environment = dict(os.environ)
    environment["ONEC_PAID_RUNNER_PATH"] = str(RUNNER)
    environment["ONEC_PAID_EVIDENCE_ROOT"] = str(evidence)
    environment["ONEC_INVALID_PRODUCT_COMMIT"] = invalid_product_commit
    command = r"""
& $env:ONEC_PAID_RUNNER_PATH `
    -CandidateRoot "unused-candidate" `
    -ConfigPath "unused-config" `
    -ProductCommit $env:ONEC_INVALID_PRODUCT_COMMIT `
    -PreparedManifest "unused-manifest" `
    -EvidenceRoot $env:ONEC_PAID_EVIDENCE_ROOT `
    -MaxModelTurns 1 `
    -MaxPaidInputTokens 1 `
    -MaxPaidOutputTokens 1 `
    -EffectiveProfile "base-only" `
    -ExtensionCount 0 `
    -InputTokenAllowancePerCall 1 `
    -OutputTokenAllowancePerCall 1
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

    assert result.returncode != 0
    summary_path = evidence / "trusted-realistic-summary.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8-sig"))
    assert summary["product_commit"] is None
    assert summary["source"]["cf_sha256"] is None
    assert summary["failure"]["code"] == "trusted-validation-failure"
    assert summary["failure"]["phase"] == "preconditions"
    assert summary["failure"]["candidate_started"] is False
    assert summary["failure"]["candidate_completed"] is False
    assert summary["failure"]["broker_ready"] is False
    assert summary["failure"]["cleanup_integrity_passed"] is False
    assert invalid_product_commit not in summary_path.read_text(encoding="utf-8-sig")


def test_trusted_failure_messages_map_only_to_allowlisted_codes() -> None:
    text = _runner_text()
    mapping = _section(
        text,
        "$FailureDiagnosticCodes = @{",
        "\n}\n\nfunction Get-FullPath",
    )
    pairs = _quoted_mapping(mapping)

    assert pairs == {
        "Trusted paid-budget broker exited during startup.": "broker-startup-exit",
        "Timed out starting trusted paid-budget broker.": "broker-startup-timeout",
        "Trusted broker returned an invalid loopback endpoint.": "broker-endpoint-invalid",
        "Candidate realistic benchmark did not produce its machine report.": (
            "candidate-report-missing"
        ),
        "Candidate report product commit differs from the trusted SHA.": (
            "candidate-product-sha-mismatch"
        ),
        "Candidate report source profile differs from trusted private source.": (
            "candidate-source-profile-mismatch"
        ),
        "Candidate report CF hash differs from trusted private source.": (
            "candidate-cf-hash-mismatch"
        ),
        "Private realistic benchmark must score 5..10 tasks.": "candidate-task-count-invalid",
        "Candidate realistic benchmark terminated unexpectedly.": "candidate-unexpected-exit",
        "Candidate realistic benchmark exceeded trusted wall-time limit.": (
            "candidate-wall-timeout"
        ),
        "Candidate realistic benchmark log exceeded trusted byte limit.": (
            "candidate-log-limit"
        ),
        "Candidate output capture failed.": "candidate-output-capture-failed",
        "Trusted candidate process-tree termination was not confirmed.": (
            "candidate-tree-termination-unconfirmed"
        ),
        "Trusted paid-budget broker budget read failed.": "broker-budget-read-failed",
        "Candidate benchmark exit code disagrees with harness_passed.": (
            "candidate-exit-report-mismatch"
        ),
        "Trusted paid-budget broker limits differ from requested limits.": (
            "broker-limit-mismatch"
        ),
        "Candidate paid-budget report differs from trusted limits.": (
            "candidate-budget-limit-mismatch"
        ),
        "Candidate model dispatch count differs from trusted transport count.": (
            "candidate-dispatch-count-mismatch"
        ),
        "Trusted paid-budget broker exceeded a hard limit.": "broker-hard-limit-exceeded",
        "Candidate follow-up task id is unsafe.": "candidate-follow-up-id-invalid",
        "Candidate follow-up category is unsupported.": "candidate-follow-up-category-invalid",
        "Candidate follow-up list exceeds the task bound.": "candidate-follow-up-count-invalid",
    }


def test_failure_phases_are_fixed_and_bounded() -> None:
    text = _runner_text()
    block = _section(
        text,
        "$AllowedFailurePhases = @(",
        "\n)\n$FailureDiagnosticCodes",
    )
    assert _quoted_lines(block) == [
        "preconditions",
        "broker-startup",
        "candidate-execution",
        "broker-budget-read",
        "candidate-report-validation",
        "trusted-summary-validation",
        "cleanup-integrity",
    ]


def test_unknown_failures_collapse_without_emitting_exception_text() -> None:
    text = _runner_text()
    mapper = _section(
        text,
        "function Get-SanitizedFailureCode",
        "\n}\n\nfunction Get-SanitizedBrokerUsage",
    )
    diagnostic = _section(
        text,
        "function Write-SanitizedFailureDiagnostic",
        "\n}\n\nfunction Write-SanitizedFailureSummary",
    )

    assert 'return "trusted-validation-failure"' in mapper
    assert "$FailureDiagnosticCodes.ContainsKey($message)" in mapper
    assert "return [string]$FailureDiagnosticCodes[$message]" in mapper
    assert 'Write-Host "Paid benchmark diagnostic: code=$Code phase=$Phase"' in diagnostic
    assert "$Phase -notin $AllowedFailurePhases" in diagnostic
    host_lines = [line for line in diagnostic.splitlines() if "Write-Host" in line]
    assert host_lines
    assert all("$message" not in line for line in host_lines)
    assert all("$Failure" not in line for line in host_lines)
    assert "Get-Content" not in diagnostic
    assert "Get-Item" not in diagnostic


def test_broker_stop_reason_and_usage_are_bounded_before_output() -> None:
    text = _runner_text()
    allowed = _section(
        text,
        "$AllowedBrokerStopReasons = @(",
        "\n)\n$AllowedFailurePhases",
    )
    assert _quoted_lines(allowed) == [
        "max-model-turns",
        "max-paid-input-tokens",
        "max-paid-output-tokens",
        "request-input-reservation-exceeds-budget",
        "provider-output-limit-exceeds-reservation",
    ]

    usage = _section(
        text,
        "function Get-SanitizedBrokerUsage",
        "\n}\n\nfunction Write-SanitizedFailureDiagnostic",
    )
    assert "$stopReason -notin $AllowedBrokerStopReasons" in usage
    assert (
        '$stopReason = if ([string]::IsNullOrWhiteSpace($stopReason)) { "none" } else { "other" }'
    ) in usage
    assert "[int64]$ProxyState.dispatched_calls" in usage
    assert "[int64]$ProxyState.prevented_calls" in usage
    assert "[int64]$ProxyState.charged.input_tokens" in usage
    assert "[int64]$ProxyState.charged.output_tokens" in usage
    assert "available = $false" in usage
    for secret_name in (
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENAI_PROXY_URL",
        "PAID_PROXY_TOKEN",
    ):
        assert secret_name not in usage


def test_failure_summary_is_bounded_and_contains_no_private_payload() -> None:
    text = _runner_text()
    summary = _section(
        text,
        "function Write-SanitizedFailureSummary",
        "\n}\n\n$evidence = Assert-RealDirectory",
    )

    for required in (
        '"trusted-realistic-summary.json"',
        "product_commit = $safeProductCommit",
        "effective_profile = $EffectiveProfile",
        "extension_count = $ExtensionCount",
        "cf_sha256 = $cfHash",
        "code = $Code",
        "phase = $Phase",
        "candidate_started = $CandidateStarted",
        "candidate_completed = $CandidateCompleted",
        "candidate_exit_code = $safeExitCode",
        "broker_ready = $BrokerReady",
        "broker_usage = $BrokerUsage",
        "cleanup_integrity_passed = $CleanupIntegrityPassed",
    ):
        assert required in summary

    assert "$Phase -notin $AllowedFailurePhases" in summary
    assert "if ($CandidateCompleted)" in summary
    assert "$paidCalls = $null" in summary
    assert "$paidInput = $null" in summary
    assert "$paidOutput = $null" in summary
    for forbidden in (
        "$ProductCommit",
        "$Failure",
        "$message",
        "$localLog",
        "$output",
        "$readyFile",
        "$brokerUrl",
        "$brokerToken",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENAI_PROXY_URL",
        "Get-Content",
    ):
        assert forbidden not in summary


def test_precondition_failures_persist_sanitized_evidence_before_broker_start() -> None:
    text = _runner_text()
    evidence = text.index('$evidence = Assert-RealDirectory $EvidenceRoot "trusted evidence root"')
    safe_product_default = text.index("$safeProductCommit = $null", evidence)
    safe_product_set = text.index("$safeProductCommit = $ProductCommit", safe_product_default)
    cf_hash_default = text.index("$cfHash = $null", safe_product_set)
    precondition_try = text.index("try {", cf_hash_default)
    product_check = text.index("if ($null -eq $safeProductCommit)", precondition_try)
    precondition_catch = text.index("$preconditionFailure = $_", product_check)
    failure_path = text.index("if ($null -ne $preconditionFailure) {", precondition_catch)
    broker_state = text.index("$broker = $null", failure_path)
    broker_phase = text.index('$phase = "broker-startup"', broker_state)

    assert evidence < safe_product_default < safe_product_set < cf_hash_default
    assert cf_hash_default < precondition_try < product_check
    assert product_check < precondition_catch < failure_path < broker_state < broker_phase

    block = text[failure_path:broker_state]
    assert "Get-SanitizedFailureCode $preconditionFailure" in block
    assert "Get-SanitizedBrokerUsage $null" in block
    assert 'Write-SanitizedFailureDiagnostic $code "preconditions" $brokerUsage' in block
    assert "Write-SanitizedFailureSummary" in block
    assert '-Phase "preconditions"' in block
    assert "-CandidateStarted $false" in block
    assert "-CandidateCompleted $false" in block
    assert "-CandidateExitCode -1" in block
    assert "-BrokerReady $false" in block
    assert "-CleanupIntegrityPassed $false" in block
    assert 'throw "Private realistic paid benchmark failed trusted validation."' in block


def test_precondition_hash_is_not_exposed_until_validated() -> None:
    text = _runner_text()
    block = _section(
        text,
        "$prepared = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json",
        "\n$runnerTemp = Assert-RealDirectory",
    )
    assert "$preparedCfHash = ([string]$prepared.cf_sha256).ToLowerInvariant()" in block
    assert "$preparedCfHash -notmatch '^[0-9a-f]{64}$'" in block
    assert "$cfHash = $preparedCfHash" in block
    assert "$cfHash = ([string]$prepared.cf_sha256).ToLowerInvariant()" not in block


def test_phase_transitions_precede_the_operations_they_classify() -> None:
    text = _runner_text()
    broker = text.index('$phase = "broker-startup"')
    candidate = text.index('$phase = "candidate-execution"')
    candidate_process = text.index("$candidateProcess = [Diagnostics.Process]::new()", candidate)
    candidate_command = text.index("$candidateProcess.Start()", candidate_process)
    candidate_started = text.index("$candidateStarted = $true", candidate_command)
    budget = text.index('$phase = "broker-budget-read"')
    budget_read = text.index("$proxyState = Invoke-RestMethod")
    report = text.index('$phase = "candidate-report-validation"')
    report_path = text.index('$reportPath = Join-Path $output "realistic-benchmark.json"')
    trusted_summary = text.index('$phase = "trusted-summary-validation"')
    success_summary = text.index("$summary = [ordered]@{", trusted_summary)

    assert broker < candidate < candidate_process < candidate_command < candidate_started
    assert candidate_started < budget < budget_read
    assert budget_read < report < report_path < trusted_summary < success_summary
    assert "$failurePhase = $phase" in text
    assert "$candidateCompleted = $true" in text
    assert "$brokerReady = $true" in text


def test_failure_and_cleanup_paths_persist_summary_before_public_throw() -> None:
    text = _runner_text()
    failure_path = text[text.index("if ($null -ne $failure) {") :]

    first_summary = failure_path.index("Write-SanitizedFailureSummary")
    first_throw = failure_path.index(
        'throw "Private realistic paid benchmark failed trusted validation."'
    )
    cleanup_phase = failure_path.index(
        'Write-SanitizedFailureDiagnostic "cleanup-integrity-failure" "cleanup-integrity"'
    )
    cleanup_summary = failure_path.index("Write-SanitizedFailureSummary", cleanup_phase)
    cleanup_throw = failure_path.index(
        'throw "Private realistic paid benchmark cleanup/integrity verification failed."'
    )

    assert first_summary < first_throw < cleanup_phase < cleanup_summary < cleanup_throw
    assert "-CleanupIntegrityPassed ($null -eq $cleanupFailure)" in failure_path
    assert "-CleanupIntegrityPassed $false" in failure_path


def test_existing_workflow_uploads_the_failure_shaped_sanitized_summary() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "if: always()" in workflow
    assert 'Join-Path $env:PRIVATE_REALISTIC_EVIDENCE "trusted-realistic-summary.json"' in workflow
    assert "path: ${{ env.PRIVATE_REALISTIC_EVIDENCE }}/trusted-realistic-summary.json" in workflow
    assert "if-no-files-found: warn" in workflow
    assert "needs.realistic.result == 'success'" in workflow
