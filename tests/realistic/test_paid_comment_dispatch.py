from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMMAND_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-paid-command.yml"
PAID_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
SMOKE_WORKFLOW = ROOT / ".github" / "workflows" / "onec-smoke.yml"
DISABLED_MESSAGE = "Paid realistic model execution is disabled by repository-owner policy."


def test_paid_comment_command_is_fail_closed() -> None:
    text = COMMAND_WORKFLOW.read_text(encoding="utf-8")

    assert "issue_comment:" in text
    assert "github.event.issue.pull_request" in text
    assert "github.actor == github.repository_owner" in text
    assert "github.event.comment.user.login == github.repository_owner" in text
    assert "startsWith(github.event.comment.body, '/realistic-paid ')" in text
    assert DISABLED_MESSAGE in text
    assert "exit 1" in text
    assert "createWorkflowDispatch" not in text
    assert "actions: write" not in text
    assert "secrets." not in text


def test_direct_paid_benchmark_dispatch_is_fail_closed_without_credentials() -> None:
    text = PAID_WORKFLOW.read_text(encoding="utf-8")

    assert "workflow_dispatch:" in text
    assert DISABLED_MESSAGE in text
    assert "exit 1" in text
    assert "environment: live-benchmark" not in text
    assert "self-hosted" not in text
    assert "OPENAI_API_KEY" not in text
    assert "DEEPSEEK_API_KEY" not in text
    assert "secrets." not in text
    assert "run-private-realistic-paid" not in text


def test_onec_smoke_has_no_paid_realistic_model_path() -> None:
    text = SMOKE_WORKFLOW.read_text(encoding="utf-8")

    assert "run_realistic_luna_canary" not in text
    assert "realistic-paid-command.yml" not in text
    assert "uses: ./.github/workflows/realistic-benchmark.yml" not in text
