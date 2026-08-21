from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-unpaid-preflight.yml"
PRIVATE_CF_SCRIPT = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _private_cf_text() -> str:
    return PRIVATE_CF_SCRIPT.read_text(encoding="utf-8")


def test_unpaid_preflight_is_owner_pr_comment_exact_head_only() -> None:
    text = _workflow_text()
    assert "issue_comment:" in text
    assert "types: [created]" in text
    assert "/realistic-preflight " in text
    assert r"^\/realistic-preflight ([0-9a-f]{40})$" in text
    assert "actor !== owner || association !== 'OWNER'" in text
    assert "context.payload.issue.pull_request" in text
    assert "context.payload.comment.user?.login" in text
    assert "pull.state !== 'open'" in text
    assert "pull.head.repo?.full_name" in text
    assert "pull.head.sha !== candidate" in text
    assert "Revalidate exact PR head before private source access" in text
    assert "Pull request head changed before private source access." in text


def test_unpaid_preflight_publishes_run_link_before_private_runner() -> None:
    text = _workflow_text()
    start = text.index("Unpaid realistic preflight started.")
    self_hosted = text.index("runs-on: [self-hosted, Windows, X64, onec, integration]")
    assert start < self_hosted
    assert "actions/runs/${context.runId}" in text
    assert "<!-- REALISTIC_UNPAID_PREFLIGHT_START -->" in text


def test_unpaid_preflight_has_no_paid_provider_execution_surface() -> None:
    text = _workflow_text()
    assert "environment: live-benchmark" not in text
    assert "${{ secrets." not in text
    assert "run-private-realistic-paid.ps1" not in text
    assert "paid_model_budget_proxy.py" not in text
    assert "scripts\\run-realistic-benchmark.py" not in text
    assert "UNPAID_PREFLIGHT_NO_PROVIDER_KEY" in text
    for name in (
        "OPENAI_API_KEY: ''",
        "DEEPSEEK_API_KEY: ''",
        "PAID_PROXY_OPENAI_API_KEY: ''",
        "PAID_PROXY_DEEPSEEK_API_KEY: ''",
        "OPENAI_PROXY_URL: ''",
    ):
        assert name in text
    assert "Confirm unpaid provider boundary" in text
    assert "without starting a broker or model call" in text


def test_unpaid_preflight_reuses_trusted_private_cf_preparation_phases() -> None:
    workflow = _workflow_text()
    script = _private_cf_text()

    candidate = workflow.index("Checkout exact candidate before private source access")
    dependencies = workflow.index(
        "Install candidate dependencies without private source or paid credentials"
    )
    trusted = workflow.index("Checkout trusted workflow policy after candidate install")
    runtime = workflow.index("Prepare trusted run-owned Product Alpha runtime")
    private_cf = workflow.index("Prepare sole realistic source from owner CF")
    boundary = workflow.index("Confirm unpaid provider boundary")
    assert candidate < dependencies < trusted < runtime < private_cf < boundary

    assert r".\.trusted-policy\scripts\ci\smoke-private-cf-source.ps1" in workflow
    assert "-PreservePreparedRun" in workflow
    assert "PRIVATE_CF_PROFILE: owner-real-cf" in workflow
    assert r"PRIVATE_CF_PATH: 'C:\1c-ai-sources\1Cv8.cf'" in workflow

    create = script.index('"CREATEINFOBASE"')
    load = script.index('"/LoadCfg"')
    update = script.index('"/UpdateDBCfg"')
    check = script.index('"/CheckConfig"')
    dump = script.index('"/DumpConfigToFiles"')
    assert create < load < update < check < dump


def test_unpaid_preflight_cleanup_is_owned_contained_and_fail_closed() -> None:
    text = _workflow_text()
    assert "Remove preserved private CF run and local diagnostics" in text
    assert "Remove run-owned Product Alpha runtime" in text
    assert '".onec-ai-private-cf-run"' in text
    assert '"onec-ai-private-cf-run-v1"' in text
    assert "outside RUNNER_TEMP" in text
    assert "ReparsePoint" in text
    assert "Remove-Item -LiteralPath $runRoot -Recurse -Force -ErrorAction Stop" in text
    assert "Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction Stop" in text


def test_unpaid_preflight_feedback_is_sanitized_and_has_no_artifacts() -> None:
    text = _workflow_text()
    assert "Publish sanitized preflight result" in text
    assert "<!-- REALISTIC_UNPAID_PREFLIGHT_RESULT -->" in text
    assert "Safe phase:" in text
    assert "Category:" in text
    assert "Exact candidate:" in text
    assert "Collect bounded sanitized private CF evidence" in text
    assert "CREATEINFOBASE: exit=" in text
    assert "actions/upload-artifact" not in text
    assert "private-cf-prepared-local.json" in text
    feedback = text[text.index("feedback:") :]
    assert "source_root" not in feedback
    assert "infobase_path" not in feedback
    assert "PRIVATE_CF_PATH" not in feedback
