from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_realistic_workflow_separates_trusted_policy_candidate_and_paid_credentials() -> None:
    text = _workflow_text()
    trusted = text.index("- name: Checkout trusted workflow policy")
    candidate = text.index("- name: Checkout exact candidate")
    attest_candidate = text.index("- name: Attest exact candidate checkout")
    install = text.index("- name: Install benchmark dependencies without paid credentials")
    broker = text.index("- name: Start trusted paid-model budget broker")
    run = text.index("- name: Run realistic paid benchmark")
    assert trusted < candidate < attest_candidate < install < broker < run
    assert text.count("ref: ${{ github.sha }}") == 1
    assert text.count("ref: ${{ inputs.product_ref }}") == 1
    assert "product_ref:" in text
    assert "^[0-9a-f]{40}$" in text
    assert "git rev-parse HEAD" in text
    assert ".trusted-policy\\scripts\\ci\\paid_model_budget_proxy.py" in text
    assert "PAID_PROXY_MAX_LIFETIME_SECONDS: '7200'" in text


def test_realistic_workflow_pins_and_trusted_attests_external_source() -> None:
    text = _workflow_text()
    fetch = text.index("- name: Fetch pinned realistic source with trusted policy")
    attest = text.index("- name: Verify pinned source with trusted policy")
    candidate = text.index("- name: Checkout exact candidate")
    assert fetch < attest < candidate
    assert "SOURCE_REPOSITORY: Stepa86/1C-Gitter" in text
    assert "SOURCE_REVISION: ed18d14397db05526453acdbfcdc661359c4eb97" in text
    assert "SOURCE_TREE: d779930a7f302ca7e70580e0b35228c1b8125647" in text
    assert ".trusted-policy\\scripts\\ci\\fetch-realistic-source.py" in text
    assert '--expected-repository "$env:SOURCE_REPOSITORY"' in text
    assert '--expected-revision "$env:SOURCE_REVISION"' in text
    assert text.count(".trusted-policy\\scripts\\ci\\attest-realistic-source.py") == 2
    assert "git ls-remote" not in text


def test_realistic_workflow_uses_short_run_owned_source_path() -> None:
    text = _workflow_text()
    assert "Join-Path $env:RUNNER_TEMP (" in text
    assert '"rs-{0}-{1}" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT' in text
    assert '"REALISTIC_SOURCE_ROOT=$sourceRoot"' in text
    assert text.count("--source-checkout $env:REALISTIC_SOURCE_ROOT") == 3
    assert 'Join-Path $env:GITHUB_WORKSPACE "realistic-source"' not in text
    assert "Cleanup pinned realistic source" in text
    assert "$actualRoot.Equals($expectedRoot, [StringComparison]::OrdinalIgnoreCase)" in text
    assert "[IO.FileAttributes]::ReparsePoint" in text


def test_realistic_workflow_never_exposes_real_provider_keys_before_trusted_broker() -> None:
    text = _workflow_text()
    install = text.index("- name: Install benchmark dependencies without paid credentials")
    broker = text.index("- name: Start trusted paid-model budget broker")
    assert install < broker
    assert text.count("${{ secrets.OPENAI_API_KEY }}") == 1
    assert text.count("${{ secrets.DEEPSEEK_API_KEY }}") == 1
    assert "PAID_PROXY_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in text
    assert "PAID_PROXY_DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}" in text
    assert "$env:OPENAI_API_KEY = $env:PAID_BROKER_TOKEN" in text
    assert "$env:DEEPSEEK_API_KEY = $env:PAID_BROKER_TOKEN" in text
    assert "$env:ONEC_PAID_MODEL_BROKER_URL = $env:PAID_BROKER_URL" in text
    assert "ONEC_REALISTIC_TRUSTED_PRODUCT_SHA: ${{ inputs.product_ref }}" in text


def test_realistic_workflow_cross_checks_exact_candidate_report_and_broker_accounting() -> None:
    text = _workflow_text()
    assert "EXPECTED_CANDIDATE_SHA: ${{ inputs.product_ref }}" in text
    assert "trusted-paid-budget-proxy.json" in text
    assert 'Join-Path $output "realistic-benchmark.json"' in text
    assert "Realistic report product commit differs from the exact candidate SHA." in text
    assert "Realistic report source tree differs from the protected pin." in text
    assert "Candidate model dispatch count differs from trusted provider transport count." in text
    assert "[int]$report.aggregate.tasks_run -lt 5" in text
    assert "Stop-Process -Id $process.Id -Force" in text


def test_follow_up_issue_write_is_isolated_bounded_and_deduplicated() -> None:
    text = _workflow_text()
    follow_up = text.index("follow-up-issues:")
    assert text.count("issues: write") == 1
    assert text.index("issues: write") > follow_up
    assert "needs: realistic" in text[follow_up:]
    assert "actions/download-artifact@v4" in text[follow_up:]
    assert "actions/github-script@v7" in text[follow_up:]
    assert "candidates.length > 10" in text[follow_up:]
    assert "REALISTIC_FOLLOW_UP task=${taskId} category=${category}" in text[follow_up:]
    assert "github.paginate(github.rest.issues.listForRepo" in text[follow_up:]
    assert "github.rest.issues.create" in text[follow_up:]
    assert "report.product_commit !== expectedSha" in text[follow_up:]
    assert "report?.harness_passed !== true" in text[follow_up:]
