from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_WORKFLOW = ROOT / ".github" / "workflows" / "realistic-source-smoke.yml"
RUNNER = ROOT / "scripts" / "run-realistic-benchmark.py"


def test_realistic_source_smoke_uses_exact_candidate_and_pinned_source() -> None:
    text = SOURCE_WORKFLOW.read_text(encoding="utf-8")
    assert "CANDIDATE_SHA: ${{ github.event.pull_request.head.sha || github.sha }}" in text
    assert "ref: ${{ env.CANDIDATE_SHA }}" in text
    assert "repository: Stepa86/1C-Gitter" in text
    assert "ref: ed18d14397db05526453acdbfcdc661359c4eb97" in text
    assert "SOURCE_TREE: d779930a7f302ca7e70580e0b35228c1b8125647" in text
    assert "git -C $sourceRoot rev-parse HEAD:src" in text
    assert "git -C $sourceRoot status --porcelain=v1 --untracked-files=all" in text


def test_realistic_source_smoke_is_unpaid_and_runs_fresh_test_verifier() -> None:
    text = SOURCE_WORKFLOW.read_text(encoding="utf-8")
    assert "smoke-realistic-source.py" in text
    assert "realistic-source-smoke-results" in text
    assert "OPENAI_API_KEY" not in text
    assert "DEEPSEEK_API_KEY" not in text
    assert "PAID_BROKER" not in text


def test_paid_entrypoint_overrides_operator_source_identity_with_pinned_source() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    assert "_bind_pinned_source_identity" in text
    assert 'source_origin=f"github:{repository}"' in text
    assert "source_revision=revision" in text
    assert "_bind_pinned_source_identity(load_local_runtime_config(args.config))" in text
