from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-source-smoke.yml"
RUNNER = ROOT / "scripts" / "run-realistic-benchmark.py"


def test_realistic_source_smoke_uses_exact_candidate_and_pinned_source() -> None:
    text = SOURCE_WORKFLOW.read_text(encoding="utf-8")
    assert "CANDIDATE_SHA: ${{ github.event.pull_request.head.sha || github.sha }}" in text
    assert "ref: ${{ env.CANDIDATE_SHA }}" in text
    assert "SOURCE_REPOSITORY: Stepa86/1C-Gitter" in text
    assert "SOURCE_REVISION: ed18d14397db05526453acdbfcdc661359c4eb97" in text
    assert "SOURCE_TREE: d779930a7f302ca7e70580e0b35228c1b8125647" in text
    assert "fetch-realistic-source.py" in text
    assert '--expected-repository "$env:SOURCE_REPOSITORY"' in text
    assert '--expected-revision "$env:SOURCE_REVISION"' in text
    assert text.index("Fetch pinned realistic source") < text.index(
        "Verify pinned realistic source content"
    )
    assert "attest-realistic-source.py" in text
    assert "git rev-parse" not in text


def test_realistic_source_smoke_uses_short_run_owned_source_path() -> None:
    text = SOURCE_WORKFLOW.read_text(encoding="utf-8")
    assert "Join-Path $env:RUNNER_TEMP (" in text
    assert '"rs-{0}-{1}" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT' in text
    assert '"REALISTIC_SOURCE_ROOT=$sourceRoot"' in text
    assert text.count("--source-checkout $env:REALISTIC_SOURCE_ROOT") == 2
    assert 'Join-Path $env:GITHUB_WORKSPACE "realistic-source"' not in text
    assert "Cleanup pinned realistic source" in text
    assert "$actualRoot.Equals($expectedRoot, [StringComparison]::OrdinalIgnoreCase)" in text
    assert "[IO.FileAttributes]::ReparsePoint" in text


def test_realistic_source_smoke_is_unpaid_and_runs_fresh_test_verifier() -> None:
    text = SOURCE_WORKFLOW.read_text(encoding="utf-8")
    assert "smoke-realistic-source.py" in text
    assert "realistic-source-smoke-results" in text
    assert "OPENAI_API_KEY" not in text
    assert "DEEPSEEK_API_KEY" not in text
    assert "PAID_BROKER" not in text


def test_paid_entrypoint_overrides_operator_source_identity_with_pinned_source() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    assert "_bind_pinned_source_identity" in text
    assert 'source_origin=f"github:{repository}"' in text
    assert "source_revision=revision" in text
    assert "_bind_pinned_source_identity(load_local_runtime_config(args.config))" in text
    assert "ONEC_REALISTIC_TRUSTED_PRODUCT_SHA" in text
