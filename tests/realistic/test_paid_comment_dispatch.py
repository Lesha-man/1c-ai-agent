from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMMAND_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-paid-command.yml"
PAID_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
LOCAL_RUNNER = "runs-on: [self-hosted, Windows, X64, onec, integration]"


def test_paid_comment_command_is_owner_pr_and_exact_head_only() -> None:
    text = COMMAND_WORKFLOW.read_text(encoding="utf-8")

    assert "issue_comment:" in text
    assert "github.event.issue.pull_request" in text
    assert "github.actor == github.repository_owner" in text
    assert "github.event.comment.user.login == github.repository_owner" in text
    assert "body.match(/^\\/realistic-paid ([0-9a-f]{40})$/)" in text
    assert "pr.state !== 'open'" in text
    assert "pr.base?.ref !== 'main'" in text
    assert "pr.head?.repo?.full_name !== `${context.repo.owner}/${context.repo.repo}`" in text
    assert "pr.head?.sha !== candidateSha" in text
    assert "repository.default_branch !== 'main'" in text
    assert "context.ref !== 'refs/heads/main'" in text
    assert "trustedBranch.commit?.sha !== trustedSha" in text
    assert text.count("requireTrustedState(await getTrustedState(), trustedSha)") == 2


def test_paid_comment_command_dispatches_only_the_protected_workflow_with_fixed_budget() -> None:
    text = COMMAND_WORKFLOW.read_text(encoding="utf-8")

    assert "github.rest.actions.createWorkflowDispatch" in text
    assert "workflow_id: workflowId" in text
    assert "const workflowId = 'realistic-benchmark.yml';" in text
    assert "ref: 'main'" in text
    assert "product_ref: candidateSha" in text
    assert "max_model_turns: '30'" in text
    assert "max_paid_input_tokens: '1500000'" in text
    assert "max_paid_output_tokens: '300000'" in text
    assert "input_token_allowance_per_call: '75000'" in text
    assert "output_token_allowance_per_call: '16000'" in text
    assert "confirm_paid_live_run: 'true'" in text
    assert "secrets." not in text
    assert "OPENAI_API_KEY" not in text
    assert "DEEPSEEK_API_KEY" not in text


def test_paid_comment_command_pins_dispatch_api_and_uses_exact_response_link() -> None:
    text = COMMAND_WORKFLOW.read_text(encoding="utf-8")

    assert "const apiVersion = '2026-03-10';" in text
    assert "'X-GitHub-Api-Version': apiVersion" in text
    assert "const dispatchResponse = await github.rest.actions.createWorkflowDispatch" in text
    assert "dispatchResponse?.data?.workflow_run_id" in text
    assert "dispatchResponse?.data?.html_url" in text
    assert "runUrl !== `${actionRunPrefix}${paidRunId}`" in text
    assert "github.rest.issues.updateComment" in text
    assert "`Run: ${runUrl}`" in text
    assert "listWorkflowRuns" not in text
    assert "setTimeout" not in text


def test_paid_comment_command_is_idempotent_per_owner_comment() -> None:
    text = COMMAND_WORKFLOW.read_text(encoding="utf-8")

    assert "context.payload.comment?.id" in text
    assert "PAID_REALISTIC_REQUEST comment=${commandCommentId} candidate=${candidateSha}" in text
    assert "github.paginate(github.rest.issues.listComments" in text
    assert "priorClaims.length > 1" in text
    assert "Paid realistic run already dispatched" in text
    assert "already claimed without a trusted run link; refusing duplicate spend" in text
    assert "github.rest.issues.createComment" in text
    claim = text.index("github.rest.issues.createComment")
    dispatch = text.index("github.rest.actions.createWorkflowDispatch")
    publish = text.index("github.rest.issues.updateComment")
    assert claim < dispatch < publish


def test_paid_comment_command_uses_local_runner_and_manual_paid_dispatch_remains_available() -> (
    None
):
    command = COMMAND_WORKFLOW.read_text(encoding="utf-8")
    paid = PAID_WORKFLOW.read_text(encoding="utf-8")

    assert LOCAL_RUNNER in command
    assert "runs-on: ubuntu-latest" not in command
    assert "actions: write" in command
    assert "issues: write" in command
    assert "pull-requests: write" in command
    assert "pull-requests: read" not in command
    assert "workflow_dispatch:" in paid
    assert "environment: live-benchmark" in paid
    assert "PAID_PROXY_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in paid
