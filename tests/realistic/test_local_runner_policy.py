from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
ONEC_SMOKE = ROOT / ".github" / "workflows" / "onec-smoke.yml"
LOCAL_RUNNER = "runs-on: [self-hosted, Windows, X64, onec, integration]"


def test_realistic_workflow_keeps_every_job_on_the_local_runner() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    realistic = text[text.index("  realistic:") : text.index("  follow-up-issues:")]
    follow_up = text[text.index("  follow-up-issues:") :]

    assert LOCAL_RUNNER in realistic
    assert LOCAL_RUNNER in follow_up
    assert text.count(LOCAL_RUNNER) == 2
    assert "runs-on: ubuntu-latest" not in text


def test_follow_up_write_permission_remains_isolated_from_paid_job() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    realistic = text[text.index("  realistic:") : text.index("  follow-up-issues:")]
    follow_up = text[text.index("  follow-up-issues:") :]

    assert "issues: write" not in realistic
    assert follow_up.count("issues: write") == 1
    assert "needs: realistic" in follow_up


def test_realistic_workflow_changes_require_the_local_onec_gate() -> None:
    text = ONEC_SMOKE.read_text(encoding="utf-8")

    assert text.count('- ".github/workflows/realistic-benchmark.yml"') == 2
