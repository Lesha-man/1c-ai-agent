from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"
PRIVATE_CF_DOC = ROOT / "docs" / "PRIVATE_CF_SOURCE.md"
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


def test_candidate_install_happens_before_trusted_policy_and_private_source() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    stale_cleanup = text.index(
        "- name: Remove stale trusted-policy checkout from previous self-hosted run"
    )
    candidate = text.index("- name: Checkout exact candidate before private source access")
    install = text.index(
        "- name: Install candidate dependencies without private source or paid credentials"
    )
    clean = text.index("- name: Require clean trusted-policy destination")
    trusted = text.index("- name: Checkout trusted workflow policy after candidate install")
    runtime = text.index("- name: Prepare trusted run-owned Product Alpha runtime")
    prepare = text.index("- name: Prepare sole realistic source from owner CF")
    run = text.index("- name: Run candidate through trusted private-source broker")
    assert stale_cleanup < candidate < install < clean < trusted < runtime < prepare < run
    assert text.index("PRIVATE_CF_PREP_MANIFEST=") > install
    assert text.count("${{ secrets.OPENAI_API_KEY }}") == 1
    assert text.count("${{ secrets.DEEPSEEK_API_KEY }}") == 1
    assert text.count("${{ secrets.OPENAI_PROXY_URL }}") == 1
    assert text.index("${{ secrets.OPENAI_API_KEY }}") > prepare
    assert text.index("${{ secrets.OPENAI_PROXY_URL }}") > prepare
    assert "Candidate preparation created the trusted-policy destination." in text


def test_private_cf_documentation_matches_candidate_before_source_order() -> None:
    text = " ".join(PRIVATE_CF_DOC.read_text(encoding="utf-8").split())
    assert (
        "Candidate checkout and dependency installation happen before private-source access."
        in text
    )
    assert (
        "checks out the exact candidate and installs its dependencies before private-source access"
        in text
    )
    assert "Candidate code is checked out only after trusted code has" not in text
    assert "prepares `owner-real-cf`, checks out the exact candidate" not in text


def test_stale_trusted_policy_cleanup_is_contained_and_fail_closed() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    cleanup_start = text.index(
        "- name: Remove stale trusted-policy checkout from previous self-hosted run"
    )
    candidate = text.index("- name: Checkout exact candidate before private source access")
    cleanup = text[cleanup_start:candidate]

    assert "$env:GITHUB_WORKSPACE" in cleanup
    assert '[IO.Path]::GetFullPath((Join-Path $workspace ".trusted-policy"))' in cleanup
    assert "$expected = $workspace + '\\.trusted-policy'" in cleanup
    assert "Refusing to clean trusted-policy state outside GITHUB_WORKSPACE." in cleanup
    assert "[IO.FileAttributes]::ReparsePoint" in cleanup
    assert "Get-ChildItem -LiteralPath $directory -Force" in cleanup
    assert "containing a reparse point" in cleanup
    assert "Remove-Item -LiteralPath $root -Recurse -Force" in cleanup

    guard_start = text.index("- name: Require clean trusted-policy destination")
    trusted_start = text.index("- name: Checkout trusted workflow policy after candidate install")
    guard = text[guard_start:trusted_start]
    assert "Candidate preparation created the trusted-policy destination." in guard


def test_workflow_builds_bomless_run_owned_runtime_with_one_trusted_model_policy() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    runtime = text[
        text.index("- name: Prepare trusted run-owned Product Alpha runtime") : text.index(
            "- name: Prepare sole realistic source from owner CF"
        )
    ]
    run = text[text.index("- name: Run candidate through trusted private-source broker") :]

    assert "config_path:" not in text
    assert "private-realistic-runtime-" in runtime
    assert "from integrations.onec_mcp import bootstrap as mcp_bootstrap" in runtime
    assert "from integrations.cc_1c_skills import bootstrap as skills_bootstrap" in runtime
    assert 'model = "gpt-5.6-terra"' in runtime
    assert 'provider = "openai"' in runtime
    assert 'reasoning_effort = "high"' in runtime
    assert "model_profiles" not in runtime
    assert 'change_mode = "direct"' in runtime
    assert "PRIVATE_REALISTIC_CONFIG=$configPath" in runtime
    assert "System.Text.UTF8Encoding($false)" in runtime
    assert "[IO.File]::WriteAllText($configPath, $json, $utf8NoBom)" in runtime
    assert "Set-Content -LiteralPath $configPath -Encoding utf8" not in runtime
    assert runtime.index("PRIVATE_REALISTIC_RUNTIME_ROOT=$runtimeRoot") < runtime.index(
        "mcp_bootstrap.materialize"
    )
    assert "-ConfigPath $configPath" in run
    assert "-EffectiveProfile $effectiveProfile" in run
    assert "-ExtensionCount $extensionCount" in run
    assert "${{ inputs.config_path }}" not in text


def test_paid_workflow_uploads_only_sanitized_summary_and_cleans_local_state() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "trusted-realistic-summary.json" in text
    assert "path: ${{ env.PRIVATE_REALISTIC_EVIDENCE }}/trusted-realistic-summary.json" in text
    assert "realistic-benchmark.json" not in text
    assert "private-cf-prepared-local.json" in text
    runtime_cleanup = text.index("- name: Remove run-owned Product Alpha runtime")
    upload = text.index("- name: Upload sanitized benchmark evidence only")
    cleanup = text.index("- name: Remove local sanitized evidence")
    assert runtime_cleanup < upload < cleanup
    assert "Remove-Item -LiteralPath $root -Recurse -Force" in text[runtime_cleanup:]
    assert "PRIVATE_REALISTIC_RUNTIME_ROOT" in text
    assert text.count("issues: write") == 1
    assert r"replace(/^\uFEFF/, '')" in text


def test_workflow_passes_proxy_and_model_policy_only_to_trusted_broker_boundary() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    run = text[
        text.index("- name: Run candidate through trusted private-source broker") : text.index(
            "- name: Remove run-owned Product Alpha runtime"
        )
    ]
    assert "OPENAI_PROXY_URL: ${{ secrets.OPENAI_PROXY_URL }}" in run
    assert "PAID_PROXY_OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in run
    assert "PAID_PROXY_OPENAI_MODEL: gpt-5.6-terra" in run
    assert "PAID_PROXY_OPENAI_REASONING_EFFORT: high" in run
    assert "NO_PROXY: ''" in run
    assert "no_proxy: ''" not in run
    assert "-ConfigPath $configPath" in run
    env_block = run[run.index("        env:\n") : run.index("        run: |\n")]
    env_keys = [
        line.strip().split(":", 1)[0].casefold()
        for line in env_block.splitlines()[1:]
        if line.strip()
    ]
    assert len(env_keys) == len(set(env_keys))
    before_run = WORKFLOW.read_text(encoding="utf-8")[
        : text.index("- name: Run candidate through trusted private-source broker")
    ]
    assert "OPENAI_PROXY_URL" not in before_run
    assert "PAID_PROXY_OPENAI_MODEL" not in before_run


def test_trusted_runner_keeps_real_keys_proxy_and_private_source_out_of_candidate_contract() -> (
    None
):
    text = RUNNER.read_text(encoding="utf-8")
    assert '$ExpectedProfile = "owner-real-cf"' in text
    assert "C:\\1c-ai-sources\\1Cv8.cf" in text
    broker = text.index('Start-Process -FilePath "python"')
    clear_openai = text.index("$env:PAID_PROXY_OPENAI_API_KEY = $null")
    clear_proxy = text.index("$env:OPENAI_PROXY_URL = $null")
    candidate = text.index("run-realistic-benchmark.py")
    assert broker < clear_openai < clear_proxy < candidate
    assert "$sourceBefore = Get-TreeFingerprint $sourceRoot" in text
    assert "$sourceAfter = Get-TreeFingerprint `" in text
    assert "Owner CF changed during candidate execution." in text
    assert "Candidate changed the trusted prepared source." in text
    assert "trusted-realistic-summary.json" in text
    assert "Remove-OwnedPreparedRun" in text
    assert "follow_up_candidates = $safeCandidates" in text
    assert '[ValidateSet("base-only", "owner-real-effective-v1")]' in text
    assert "[ValidateRange(0, 16)]" in text
    assert "effective_profile = $EffectiveProfile" in text
    assert "extension_count = $ExtensionCount" in text
    summary = text.index("$summary = [ordered]@{")
    cleanup = text.index("Remove-OwnedPreparedRun -RunRoot $runRoot")
    assert summary < cleanup
