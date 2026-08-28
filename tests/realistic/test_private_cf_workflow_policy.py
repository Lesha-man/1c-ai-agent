from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "private-cf-source-smoke.yml"
SCRIPT = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_private_cf_workflow_is_trusted_main_only_and_has_no_path_input() -> None:
    text = _workflow_text()
    assert "workflow_dispatch:" in text
    assert "push:" in text
    assert "branches: [main]" in text
    assert "pull_request:" not in text
    assert "if: github.ref == 'refs/heads/main'" in text
    assert "${{ inputs." not in text
    assert "PRIVATE_CF_PROFILE: owner-real-cf" in text
    assert r"PRIVATE_CF_PATH: 'C:\1c-ai-sources\1Cv8.cf'" in text


def test_private_cf_workflow_never_uploads_private_source_or_raw_diagnostics() -> None:
    text = _workflow_text()
    assert "actions/upload-artifact" not in text
    assert "actions/cache" not in text
    assert "DumpConfigToFiles" not in text
    assert "Publish sanitized private CF summary" in text
    assert "Remove local sanitized evidence" in text
    assert "persist-credentials: false" in text
    assert "-PreservePreparedRun" not in text
    assert "$LASTEXITCODE" not in text


def test_private_cf_workflow_publishes_bounded_sanitized_create_evidence() -> None:
    text = _workflow_text()
    publish = text[
        text.index("- name: Publish sanitized private CF summary") : text.index(
            "- name: Remove local sanitized evidence"
        )
    ]

    assert "create_infobase_exit_code" in publish
    assert "create_infobase_result" in publish
    assert "create_infobase_evidence" in publish
    assert "create_infobase_log_tail" in publish
    for field in (
        "profile",
        "status",
        "create_infobase_result",
        "create_infobase_evidence",
        "cleanup",
        "create_infobase_log_tail",
    ):
        assert f"[string]$data.{field}" in publish
    assert publish.count("[System.Net.WebUtility]::HtmlEncode") == 6
    assert "Sanitized CREATEINFOBASE log tail" in publish


def test_private_cf_script_is_fixed_profile_fail_closed_and_read_only() -> None:
    text = _script_text()
    assert '$ExpectedProfile = "owner-real-cf"' in text
    assert r"$ExpectedCfPath = [System.IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')" in text
    assert r"$TrustedRoot = [System.IO.Path]::GetFullPath('C:\1c-ai-sources')" in text
    assert "ReparsePoint" in text
    assert text.count("Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256") == 2
    assert "if ($afterHash -ne $beforeHash)" in text
    assert "Copy-Item -LiteralPath $resolvedCf" not in text
    assert "Set-Content -LiteralPath $resolvedCf" not in text
    assert "Remove-Item -LiteralPath $resolvedCf" not in text


def test_private_cf_script_uses_fresh_test_and_authoritative_designer_phases() -> None:
    text = _script_text()
    create = text.index('"CREATEINFOBASE"')
    load = text.index('"/LoadCfg"')
    update = text.index('"/UpdateDBCfg"')
    check = text.index('"/CheckConfig"')
    dump = text.index('"/DumpConfigToFiles"')
    assert create < load < update < check < dump
    assert '"-Format", "Hierarchical"' in text
    assert "1Cv8.1CD" in text
    assert "Configuration.xml" in text
    assert "Remove-OwnedRunRoot" in text
    assert "[switch]$PreservePreparedRun" in text
    assert "private-cf-prepared-local.json" in text


def test_private_cf_fast_copy_normalizes_accepted_robocopy_exit_codes() -> None:
    text = _script_text()
    fast_copy = text[
        text.index("function Copy-TreeFast") : text.index(
            "function Enable-BenchmarkDefenderExclusions"
        )
    ]

    capture = fast_copy.index("$code = $LASTEXITCODE")
    reject = fast_copy.index("if ($code -gt 7)", capture)
    reset = fast_copy.index("$global:LASTEXITCODE = 0", reject)
    assert capture < reject < reset
    assert "robocopy failed with exit code $code" in fast_copy


def test_private_cf_published_summary_excludes_source_path_and_object_names() -> None:
    text = _script_text()
    summary = text[text.rindex("[ordered]@{") :]
    assert "cf_path" not in summary
    assert "source_root" not in summary
    assert "object_names" not in summary
    assert "dumped_file_count" in summary
    assert "dumped_total_bytes" in summary
    assert "cf_sha256" in summary
