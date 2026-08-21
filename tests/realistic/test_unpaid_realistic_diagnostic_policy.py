from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-unpaid-diagnose.yml"
SCRIPT = ROOT / "scripts" / "ci" / "diagnose-private-cf-check.ps1"


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_diagnostic_comment_is_owner_pr_exact_head_only() -> None:
    text = _workflow_text()
    assert "issue_comment:" in text
    assert "/realistic-diagnose " in text
    assert r"^\/realistic-diagnose ([0-9a-f]{40})$" in text
    assert "actor !== owner || association !== 'OWNER'" in text
    assert "context.payload.issue.pull_request" in text
    assert "pull.state !== 'open'" in text
    assert "pull.head.repo?.full_name" in text
    assert "pull.head.sha !== candidate" in text
    assert "Revalidate exact PR head before private source access" in text


def test_diagnostic_publishes_run_link_before_private_runner() -> None:
    text = _workflow_text()
    start = text.index("Unpaid realistic CheckConfig diagnostic started.")
    self_hosted = text.index(
        "runs-on: [self-hosted, Windows, X64, onec, integration]"
    )
    assert start < self_hosted
    assert "actions/runs/${context.runId}" in text
    assert "<!-- REALISTIC_UNPAID_DIAGNOSTIC_START -->" in text


def test_diagnostic_has_no_provider_or_artifact_surface() -> None:
    text = _workflow_text()
    assert "environment: live-benchmark" not in text
    assert "${{ secrets." not in text
    assert "run-private-realistic-paid.ps1" not in text
    assert "paid_model_budget_proxy.py" not in text
    assert "actions/upload-artifact" not in text
    for name in (
        "OPENAI_API_KEY: ''",
        "DEEPSEEK_API_KEY: ''",
        "PAID_PROXY_OPENAI_API_KEY: ''",
        "PAID_PROXY_DEEPSEEK_API_KEY: ''",
        "OPENAI_PROXY_URL: ''",
    ):
        assert name in text


def test_diagnostic_script_runs_bounded_check_matrix_after_fresh_test() -> None:
    text = _script_text()
    create = text.index('"CREATEINFOBASE"')
    load = text.index('Require-DesignerPhase "10-load-cf"')
    update = text.index('Require-DesignerPhase "20-update-database"')
    matrix = text.index("$matrix = @(")
    assert create < load < update < matrix

    assert 'key = "plain"' in text
    assert 'arguments = [string[]]@("/CheckConfig")' in text
    assert 'key = "config_log_integrity"' in text
    assert 'arguments = [string[]]@("/CheckConfig", "-ConfigLogIntegrity")' in text
    assert 'key = "server"' in text
    assert 'arguments = [string[]]@("/CheckConfig", "-Server")' in text
    assert 'key = "combined"' in text
    assert '"/CheckConfig", "-ConfigLogIntegrity", "-Server"' in text
    assert "$key = [string]$entry.key" in text
    assert "passed = [bool]$result.passed" in text
    assert "exit_code = [int]$result.exit_code" in text
    assert "dump_result = [string]$result.dump_result" in text


def test_diagnostic_process_caches_handle_before_wait_and_exit_code() -> None:
    text = _script_text()
    helper = text[
        text.index("function Invoke-OwnedProcess") : text.index(
            "function Invoke-DesignerProbe"
        )
    ]
    handle = helper.index("$processHandle = $process.Handle")
    timed_wait = helper.index("$process.WaitForExit($PhaseTimeoutMilliseconds)")
    final_wait = helper.index("$process.WaitForExit()")
    refresh = helper.index("$process.Refresh()")
    exit_code = helper.index("$process.ExitCode")
    assert handle < timed_wait < final_wait < refresh < exit_code


def test_diagnostic_is_run_owned_and_publishes_no_private_log_content() -> None:
    script = _script_text()
    workflow = _workflow_text()

    assert '$ExpectedProfile = "owner-real-cf"' in script
    assert "C:\\1c-ai-sources\\1Cv8.cf" in script
    assert "evidence must stay under RUNNER_TEMP" in script
    assert '".onec-ai-private-cf-diagnostic-run"' in script
    assert '"onec-ai-private-cf-diagnostic-run-v1"' in script
    assert "Assert-OwnedTreeHasNoReparsePoints" in script
    assert "Remove-Item -LiteralPath $RunRoot -Recurse -Force" in script

    summary = script[script.index("schema_version = 1") :]
    assert "probes = $probes" in summary
    assert "cleanup = $cleanup" in summary
    assert "log_tail" not in summary
    assert "source_root" not in summary
    assert "infobase_path" not in summary

    assert "$mapping = [ordered]@{" in workflow
    feedback = workflow[workflow.index("feedback:") :]
    assert "source_root" not in feedback
    assert "infobase_path" not in feedback
    assert "PRIVATE_CF_PATH" not in feedback
    assert "No private path, object name, source content" in feedback
