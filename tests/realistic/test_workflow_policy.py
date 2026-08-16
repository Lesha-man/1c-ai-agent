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
    candidate = text.index("- name: Checkout exact candidate")
    install = text.index("- name: Install benchmark dependencies")
    run = text.index("- name: Run realistic paid benchmark")
    assert trusted < broker < candidate < install < run
    assert "ref: ${{ github.sha }}" in text
    assert ".trusted-policy\\scripts\\ci\\paid_model_budget_proxy.py" in text
    assert "PAID_PROXY_MAX_LIFETIME_SECONDS: '7200'" in text


def test_realistic_workflow_pins_external_source_commit_and_subtree() -> None:
    text = _workflow_text()
    assert text.count("repository: Stepa86/1C-Gitter") == 1
    assert "SOURCE_REVISION: ed18d14397db05526453acdbfcdc661359c4eb97" in text
    assert "SOURCE_TREE: d779930a7f302ca7e70580e0b35228c1b8125647" in text
    assert "ref: ed18d14397db05526453acdbfcdc661359c4eb97" in text
    assert "git -C $sourceRoot rev-parse HEAD:src" in text
    assert "git -C $sourceRoot status --porcelain=v1 --untracked-files=all" in text


def test_realistic_workflow_never_exposes_real_provider_keys_to_candidate() -> None:
    text = _workflow_text()
    assert text.count("${{ secrets.OPENAI_API_KEY }}") == 1
    assert text.count("${{ secrets.DEEPSEEK_API_KEY }}") == 1
    assert "PAID_PROXY_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in text
    assert "PAID_PROXY_DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}" in text
    assert "$env:OPENAI_API_KEY = $env:PAID_BROKER_TOKEN" in text
    assert "$env:DEEPSEEK_API_KEY = $env:PAID_BROKER_TOKEN" in text
    assert "$env:ONEC_PAID_MODEL_BROKER_URL = $env:PAID_BROKER_URL" in text


def test_realistic_workflow_cross_checks_report_and_broker_accounting() -> None:
    text = _workflow_text()
    assert "trusted-paid-budget-proxy.json" in text
    assert 'Join-Path $output "realistic-benchmark.json"' in text
    assert "Realistic report product commit differs from the exact candidate SHA." in text
    assert "Realistic report source tree differs from the protected pin." in text
    assert "Candidate model dispatch count differs from trusted provider transport count." in text
    assert "Stop-Process -Id $process.Id -Force" in text
