from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "realistic-benchmark.yml"
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"
PUBLIC_SOURCE_FILES = (
    ROOT / "scripts" / "ci" / "attest-realistic-source.py",
    ROOT / "scripts" / "ci" / "fetch-realistic-source.py",
    ROOT / "tests" / "realistic" / "data" / "manifest.json",
    ROOT / "tests" / "realistic" / "data" / "tasks.json",
    ROOT / "tests" / "realistic" / "pack.py",
    ROOT / "tests" / "realistic" / "provenance.py",
    ROOT / "tests" / "realistic" / "source_fetch.py",
    ROOT / "tests" / "realistic" / "test_pack.py",
    ROOT / "tests" / "realistic" / "test_provenance.py",
    ROOT / "tests" / "realistic" / "test_source_fetch.py",
    ROOT / "tests" / "realistic" / "test_workflow_policy.py",
)


def test_public_realistic_source_stack_is_removed() -> None:
    for path in PUBLIC_SOURCE_FILES:
        assert not path.exists(), path


def test_paid_workflow_uses_only_trusted_owner_cf_source() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "Stepa86" not in text
    assert "1C-Gitter" not in text
    assert "fetch-realistic-source.py" not in text
    assert "attest-realistic-source.py" not in text
    assert "SOURCE_REPOSITORY" not in text
    assert "SOURCE_REVISION" not in text
    assert "SOURCE_TREE" not in text
    assert "pull_request:" not in text
    assert "PRIVATE_CF_PATH: 'C:\\1c-ai-sources\\1Cv8.cf'" in text
    assert "PRIVATE_CF_PROFILE: owner-real-cf" in text
    assert "smoke-private-cf-source.ps1" in text
    assert "-PreservePreparedRun" in text
    trusted = text.index("- name: Checkout trusted workflow policy")
    prepare = text.index("- name: Prepare sole realistic source from owner CF")
    candidate = text.index("- name: Checkout exact candidate")
    install = text.index("- name: Install candidate dependencies without paid credentials")
    run = text.index("- name: Run candidate through trusted private-source broker")
    assert trusted < prepare < candidate < install < run
    assert text.count("${{ secrets.OPENAI_API_KEY }}") == 1
    assert text.count("${{ secrets.DEEPSEEK_API_KEY }}") == 1
    assert text.index("${{ secrets.OPENAI_API_KEY }}") > install


def test_paid_workflow_uploads_only_sanitized_summary() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "trusted-realistic-summary.json" in text
    assert "path: ${{ env.PRIVATE_REALISTIC_EVIDENCE }}/trusted-realistic-summary.json" in text
    assert "realistic-benchmark.json" not in text
    assert "private-cf-prepared-local.json" in text
    upload = text.index("- name: Upload sanitized benchmark evidence only")
    assert "PRIVATE_CF_PREP_ROOT" not in text[upload:]
    assert text.count("issues: write") == 1


def test_trusted_runner_keeps_real_keys_and_private_source_out_of_candidate_contract() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    assert "$ExpectedProfile = \"owner-real-cf\"" in text
    assert "C:\\1c-ai-sources\\1Cv8.cf" in text
    broker = text.index("Start-Process -FilePath \"python\"")
    clear_openai = text.index("$env:PAID_PROXY_OPENAI_API_KEY = $null")
    candidate = text.index("run-realistic-benchmark.py")
    assert broker < clear_openai < candidate
    assert "$sourceBefore = Get-TreeFingerprint $sourceRoot" in text
    assert "$sourceAfter = Get-TreeFingerprint $sourceRoot" in text
    assert "Owner CF changed during candidate execution." in text
    assert "Candidate changed the trusted prepared source." in text
    assert "trusted-realistic-summary.json" in text
    assert "Remove-OwnedPreparedRun" in text
    assert "follow_up_candidates = $safeCandidates" in text
