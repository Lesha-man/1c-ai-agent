from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"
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


def test_local_follow_up_validates_and_cleans_its_persistent_workspace() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    follow_up = text[text.index("  follow-up-issues:") :]

    prepare = follow_up.index("- name: Prepare clean trusted report destination")
    download = follow_up.index("- name: Download sanitized realistic summary")
    validate = follow_up.index("- name: Validate trusted report destination")
    publish = follow_up.index("- name: Create bounded deduplicated follow-up Issues")
    cleanup = follow_up.index("- name: Remove local trusted report")

    assert prepare < download < validate < publish < cleanup
    assert follow_up.count("Trusted report destination is outside GITHUB_WORKSPACE.") == 3
    assert follow_up.count("[IO.FileAttributes]::ReparsePoint") >= 4
    assert "Trusted report artifact must contain exactly one file." in follow_up
    assert "if: always()" in follow_up[cleanup:]
