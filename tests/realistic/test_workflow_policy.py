from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_realistic_workflow_starts_trusted_broker_before_candidate_code() -> None:
    text = _workflow_text()
    trusted = text.index("- name: Checkout trusted workflow policy")
    broker = text.index("- name: Start trusted paid-model budget broker")
    candidate = text.index("- name: Checkout exact main candidate")
    install = text.index("- name: Install benchmark dependencies")
    run = text.index("- name: Run realistic paid benchmark")
    assert trusted < broker < candidate < install < run
    assert text.count("ref: ${{ github.sha }}") == 2
    assert ".trusted-policy\\scripts\\ci\\paid_model_budget_proxy.py" in text
    assert "PAID_PROXY_MAX_LIFETIME_SECONDS: '7200'" in text
    assert "product_ref" not in text


def test_realistic_workflow_pins_and_trusted_attests_external_source() -> None:
    text = _workflow_text()
    fetch = text.index("- name: Fetch pinned realistic source with trusted policy")
    attest = text.index("- name: Verify pinned source with trusted policy")
    broker = text.index("- name: Start trusted paid-model budget broker")
    assert fetch < attest < broker
    assert "SOURCE_REPOSITORY: Stepa86/1C-Gitter" in text
    assert "SOURCE_REVISION: ed18d14397db05526453acdbfcdc661359c4eb97" in text
    assert "SOURCE_TREE: d779930a7f302ca7e70580e0b35228c1b8125647" in text
    assert ".trusted-policy\\scripts\\ci\\fetch-realistic-source.py" in text
    assert '--expected-repository "$env:SOURCE_REPOSITORY"' in text
    assert '--expected-revision "$env:SOURCE_REVISION"' in text
    assert text.count(".trusted-policy\\scripts\\ci\\attest-realistic-source.py") == 2
    assert "repository: Stepa86/1C-Gitter" not in text
    assert "git rev-parse" not in text
    assert "git ls-remote" not in text


def test_realistic_workflow_uses_short_run_owned_source_path() -> None:
    text = _workflow_text()
    assert 'Join-Path $env:RUNNER_TEMP (' in text
    assert '"rs-{0}-{1}" -f $env:GITHUB_RUN_ID, $env:GITHUB_RUN_ATTEMPT' in text
    assert '"REALISTIC_SOURCE_ROOT=$sourceRoot"' in text
    assert text.count("--source-checkout $env:REALISTIC_SOURCE_ROOT") == 2
    assert "$source = $env:REALISTIC_SOURCE_ROOT" in text
    assert 'Join-Path $env:GITHUB_WORKSPACE "realistic-source"' not in text
    assert "Cleanup pinned realistic source" in text
    assert "$actualRoot.Equals($expectedRoot, [StringComparison]::OrdinalIgnoreCase)" in text
    assert "[IO.FileAttributes]::ReparsePoint" in text


def test_realistic_workflow_never_exposes_real_provider_keys_to_candidate() -> None:
    text = _workflow_text()
    assert text.count("${{ secrets.OPENAI_API_KEY }}") == 1
    assert text.count("${{ secrets.DEEPSEEK_API_KEY }}") == 1
    assert "PAID_PROXY_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in text
    assert "PAID_PROXY_DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}" in text
    assert "$env:OPENAI_API_KEY = $env:PAID_BROKER_TOKEN" in text
    assert "$env:DEEPSEEK_API_KEY = $env:PAID_BROKER_TOKEN" in text
    assert "$env:ONEC_PAID_MODEL_BROKER_URL = $env:PAID_BROKER_URL" in text
    assert "ONEC_REALISTIC_TRUSTED_PRODUCT_SHA: ${{ github.sha }}" in text


def test_realistic_workflow_cross_checks_report_and_broker_accounting() -> None:
    text = _workflow_text()
    assert "trusted-paid-budget-proxy.json" in text
    assert 'Join-Path $output "realistic-benchmark.json"' in text
    assert "Realistic report product commit differs from the exact candidate SHA." in text
    assert "Realistic report source tree differs from the protected pin." in text
    assert "Candidate model dispatch count differs from trusted provider transport count." in text
    assert "Stop-Process -Id $process.Id -Force" in text
