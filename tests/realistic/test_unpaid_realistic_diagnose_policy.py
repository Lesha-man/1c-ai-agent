from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-diagnose.yml"


def _text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_unpaid_diagnostic_is_owner_only_exact_head_and_trusted_main() -> None:
    text = _text()

    assert "github.actor == github.repository_owner" in text
    assert "github.event.comment.user.login == github.repository_owner" in text
    assert "^\\/realistic-diagnose ([0-9a-f]{40})$" in text
    assert "pr.head?.sha !== candidateSha" in text
    assert "pr.state !== 'open'" in text
    assert "pr.head?.repo?.full_name" in text
    assert "repository.default_branch !== 'main'" in text
    assert "context.ref !== 'refs/heads/main'" in text
    assert "trustedBranch.commit?.sha !== context.sha" in text
    assert "runs-on: [self-hosted, Windows, X64, onec, integration]" in text


def test_unpaid_diagnostic_uses_only_fixed_trusted_owner_cf() -> None:
    text = _text()

    assert "PRIVATE_CF_PROFILE: owner-real-cf" in text
    assert r"PRIVATE_CF_PATH: 'C:\1c-ai-sources\1Cv8.cf'" in text
    assert ".\\scripts\\ci\\diagnose-private-cf-check.ps1" in text
    assert "Checkout exact trusted main policy" in text
    assert "ref: ${{ steps.authorize.outputs.trusted_sha }}" in text
    assert "persist-credentials: false" in text
    assert "OPENAI_API_KEY" not in text
    assert "DEEPSEEK_API_KEY" not in text
    assert "ONEC_PAID_MODEL_BROKER_URL" not in text
    assert "PAID_PROXY" not in text
    assert "gpt-" not in text


def test_unpaid_diagnostic_publishes_only_whitelisted_classification() -> None:
    text = _text()
    publish = text[
        text.index("- name: Publish whitelisted CheckConfig classification") : text.index(
            "- name: Remove local diagnostic classification state"
        )
    ]

    assert "private-cf-check-diagnostic.json" in publish
    assert "Private CF diagnostic status is outside the publish whitelist." in publish
    assert "Private CF diagnostic DumpResult is outside the publish whitelist." in publish
    assert "Private CF diagnostic process exit is outside the publish whitelist." in publish
    assert '"combined"' in publish
    assert '"ConfigLogIntegrity"' in publish
    assert '"Server"' in publish
    assert '"/Out"' not in publish
    assert "actions/upload-artifact" not in text
    assert "realistic-preflight/local" not in text


def test_unpaid_diagnostic_cleanup_is_run_owned_and_enforced() -> None:
    text = _text()

    assert '"private-realistic-diagnose-{0}-{1}"' in text
    assert "PRIVATE_CF_DIAGNOSTICS_ROOT" in text
    assert "[IO.Path]::GetFullPath($env:RUNNER_TEMP).TrimEnd('\\')" in text
    assert "^private-realistic-diagnose-[0-9]+-[0-9]+$" in text
    assert "[IO.FileAttributes]::ReparsePoint" in text
    assert "Remove-Item -LiteralPath $root -Recurse -Force" in text
    assert "DIAGNOSTIC_OUTCOME" in text
    assert "PUBLISH_OUTCOME" in text
    assert "CLEANUP_OUTCOME" in text
    assert "continue-on-error: true" in text


def test_unpaid_diagnostic_status_is_discoverable_and_content_safe() -> None:
    text = _text()

    assert "statuses: write" in text
    assert text.count("github.rest.repos.createCommitStatus") == 2
    assert text.count("context: 'realistic-diagnose/local'") == 2
    assert "state: 'pending'" in text
    assert text.count("target_url: runUrl") == 2
    assert "success ? 'success' : 'failure'" in text
    assert "Owner-CF CheckConfig diagnostic is running." in text
    assert "Owner-CF CheckConfig classification completed." in text
    assert "Owner-CF CheckConfig diagnostic failed." in text
    assert "steps.authorize.outputs.candidate_sha != ''" in text
    assert "realistic-preflight/local" not in text
