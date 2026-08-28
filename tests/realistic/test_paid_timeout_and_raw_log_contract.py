from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def test_paid_runtime_uses_measured_owner_cf_operation_timeout_only() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "model_timeout_seconds = 120" in workflow
    assert "operation_timeout_seconds = 900" in workflow
    assert "operation_timeout_seconds = 180" not in workflow


def test_candidate_raw_log_is_copied_before_runner_local_cleanup() -> None:
    runner = RUNNER.read_text(encoding="utf-8")

    copy = runner.index(
        "Copy-Item -LiteralPath $trustedLocalLog -Destination $retainedLog -ErrorAction Stop"
    )
    cleanup = runner.index("foreach ($localPath in @($output, $localLog, $readyFile))")

    assert copy < cleanup
    assert 'Join-Path $evidence "candidate-raw.log"' in runner
    assert 'Assert-ContainedPath $localLog $runnerTemp "private realistic candidate log"' in runner
    assert "$logItem.PSIsContainer -or ($logItem.Attributes -band $ReparsePoint)" in runner
    assert 'throw "Refusing to overwrite retained private candidate log."' in runner
    assert "Get-Content -LiteralPath $trustedLocalLog" not in runner
    assert "$localLog" in runner[cleanup:]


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
