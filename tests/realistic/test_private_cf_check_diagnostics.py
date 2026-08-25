from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "ci" / "diagnose-private-cf-check.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "private-cf-source-smoke.yml"
SMOKE = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def _helper_text() -> str:
    return HELPER.read_text(encoding="utf-8")


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_diagnostic_replay_is_fixed_to_owner_cf_and_fresh_owned_state() -> None:
    text = _helper_text()

    assert '$ExpectedProfile = "owner-real-cf"' in text
    assert r"$ExpectedCfPath = [System.IO.Path]::GetFullPath('C:\1c-ai-sources\1Cv8.cf')" in text
    assert r"$TrustedRoot = [System.IO.Path]::GetFullPath('C:\1c-ai-sources')" in text
    assert '"private-cf-diagnostic-" + [guid]::NewGuid().ToString("N")' in text
    assert "CREATEINFOBASE" in text
    assert 'Assert-DiagnosticSetupPhase "10-load-cf"' in text
    assert 'Assert-DiagnosticSetupPhase "20-update-database"' in text
    assert text.count("Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256") >= 2
    assert "Remove-OwnedRunRoot" in text
    assert "ReparsePoint" in text


def test_diagnostic_replay_classifies_combined_and_individual_checks() -> None:
    text = _helper_text()

    combined = text.index('$diagnosticPhase = "30-check-combined"')
    integrity = text.index('$diagnosticPhase = "31-check-log-integrity"')
    server = text.index('$diagnosticPhase = "32-check-server"')
    assert combined < integrity < server
    assert text.count('"/CheckConfig"') == 3
    assert text.count('"-ConfigLogIntegrity"') == 2
    assert text.count('"-Server"') == 2
    assert '"native-failure"' in text
    assert '"process-exit-failure"' in text
    assert '"process-and-native-failure"' in text
    assert '"timeout"' in text


def test_diagnostic_summary_cannot_publish_raw_designer_content_or_paths() -> None:
    text = _helper_text()
    summary = text[text.index("$summary = [ordered]@{") :]

    assert 'return "<non-numeric>"' in text
    assert 'return "<missing>"' in text
    assert 'return "<empty>"' in text
    assert '"/Out"' not in summary
    assert "$resolvedCf" not in summary
    assert "$RunRoot" not in summary
    assert "source_unchanged" in summary
    assert "combined = $combined" in summary
    assert "config_log_integrity = $integrity" in summary
    assert "server = $server" in summary
    assert "private-cf-check-diagnostic.json" in summary


def test_authoritative_smoke_uses_server_readiness_and_diagnostics_remain_failure_only() -> None:
    workflow = _workflow_text()
    smoke = SMOKE.read_text(encoding="utf-8")

    assert 'Invoke-DesignerPhase "30-check-configuration"' in smoke
    assert '"-ConfigLogIntegrity"' not in smoke
    assert '"-Server"' in smoke
    assert "Classify failed private CF CheckConfig safely" in workflow
    assert "if: always() && steps.smoke.outcome == 'failure'" in workflow
    assert '[string]$data.failed_phase -ne "30-check-configuration"' in workflow
    assert ".\\scripts\\ci\\diagnose-private-cf-check.ps1" in workflow
    assert "continue-on-error: true" in workflow


def test_workflow_publishes_only_whitelisted_check_classification() -> None:
    text = _workflow_text()
    publish = text[
        text.index("- name: Publish sanitized private CF summary") : text.index(
            "- name: Remove local sanitized evidence"
        )
    ]

    assert "actions/upload-artifact" not in text
    assert "Content-safe CheckConfig classification" in publish
    assert "Private CF diagnostic status is outside the publish whitelist." in publish
    assert "Private CF diagnostic DumpResult is outside the publish whitelist." in publish
    assert "Private CF diagnostic process exit is outside the publish whitelist." in publish
    assert "private-cf-check-diagnostic.json" in publish
    assert "Get-Content -LiteralPath $check" not in publish
    assert "Get-Content -LiteralPath $diagnosticPath -Raw | ConvertFrom-Json" in publish
    assert publish.count("[System.Net.WebUtility]::HtmlEncode") == 6
