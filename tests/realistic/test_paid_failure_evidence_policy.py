from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
PRIVATE_CF_DOC = ROOT / "docs" / "PRIVATE_CF_SOURCE.md"


def test_trusted_paid_runner_preserves_only_bounded_failure_evidence() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    assert "schema_version = 1" in text
    assert (
        'stage = $(if ($null -eq $failure) { "complete" } else { $failureStage })'
        in text
    )
    assert (
        'code = $(if ($null -eq $failure) { "none" } else { $failureCode })'
        in text
    )
    for code in (
        "broker-startup",
        "candidate-execution",
        "unexpected-exit",
        "broker-state-unavailable",
        "missing-report",
        "invalid-report",
        "report-contract",
        "budget-contract",
        "follow-up-contract",
    ):
        assert f'$failureCode = "{code}"' in text

    assert "$failure.Exception" not in text
    assert "$failure.ToString" not in text
    assert "error_message" not in text
    summary = text[text.index("$summary = [ordered]@{") : text.index("$summaryPath =")]
    assert "localLog" not in summary
    assert "reportPath" not in summary


def test_failure_classification_prefers_candidate_result_before_broker_diagnostics() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    candidate = text.index("--confirm-paid-live-run *> $localLog")
    unexpected = text.index('$failureCode = "unexpected-exit"', candidate)
    missing = text.index('$failureCode = "missing-report"', unexpected)
    broker_state = text.index('$failureCode = "broker-state-unavailable"', missing)

    assert candidate < unexpected < missing < broker_state


def test_failure_summary_never_trusts_partial_candidate_report_metrics() -> None:
    text = RUNNER.read_text(encoding="utf-8")

    assert "$trustedReportValidated = $false" in text
    assert "$trustedReportValidated = $true" in text
    aggregate_start = text.index("aggregate = [ordered]@{")
    aggregate = text[
        aggregate_start : text.index("harness_passed =", aggregate_start)
    ]
    assert "trusted_report = [bool]$trustedReportValidated" in aggregate
    assert "if ($trustedReportValidated)" in aggregate
    assert "else { $null }" in aggregate
    assert "$sanitizedCandidates = @()" in text
    assert "$sanitizedCandidates = @($safeCandidates)" in text
    assert "follow_up_candidates = $sanitizedCandidates" in text
    assert "follow_up_candidates = $(if" not in text


def test_bounded_summary_survives_raw_local_cleanup_and_classifies_cleanup_failure() -> (
    None
):
    text = RUNNER.read_text(encoding="utf-8")

    summary = text.index("$summary = [ordered]@{")
    raw_cleanup = text.index(
        "foreach ($localPath in @($output, $localLog, $readyFile))"
    )
    persist = text.index(
        "[IO.File]::WriteAllText($summaryPath, $summaryJson, $utf8NoBom)"
    )
    assert summary < raw_cleanup < persist

    for stage in (
        "broker-stop",
        "source-integrity",
        "prepared-run-cleanup",
        "local-state-cleanup",
    ):
        assert f'$cleanupStage = "{stage}"' in text
        assert f'$cleanupCode = "{stage}"' in text
    assert "$summary.cleanup.status" in text
    assert "$summary.cleanup.stage" in text
    assert "$summary.cleanup.code" in text
    assert text.index("[IO.File]::WriteAllText($summaryPath") < text.index(
        'throw "Private realistic paid benchmark cleanup/'
        'integrity verification failed."'
    )


def test_workflow_fails_closed_when_expected_sanitized_evidence_is_missing() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    summary = text[
        text.index("- name: Publish sanitized realistic summary") : text.index(
            "- name: Remove local preparation manifest"
        )
    ]
    upload = text[
        text.index("- name: Upload sanitized benchmark evidence only") : text.index(
            "- name: Remove local sanitized evidence"
        )
    ]

    assert (
        "Trusted private realistic summary was not produced after evidence "
        "initialization."
        in summary
    )
    assert (
        'throw "Trusted private realistic summary was not produced '
        'after evidence initialization."'
        in summary
    )
    assert "trusted validation:" in summary
    assert "cleanup:" in summary
    assert "if-no-files-found: error" in upload
    assert "if-no-files-found: warn" not in upload
    assert "realistic-benchmark.json" not in upload


def test_private_cf_documentation_defines_bounded_failure_artifact_contract() -> None:
    text = PRIVATE_CF_DOC.read_text(encoding="utf-8")

    assert "bounded trusted-validation stage/code" in text
    assert "bounded cleanup/integrity stage/code" in text
    assert "Raw exception messages" in text
    assert "never uploaded" in text
