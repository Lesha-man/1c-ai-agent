from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_owner_cf_smoke_uses_server_compatibility_without_weakening_other_guards() -> None:
    text = (ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1").read_text(
        encoding="utf-8"
    )

    assert 'Invoke-DesignerPhase "10-load-cf"' in text
    assert 'Invoke-DesignerPhase "20-update-database"' in text
    assert 'Invoke-DesignerPhase "30-check-configuration"' in text
    assert '"/CheckConfig"' in text
    assert '"-Server"' in text
    assert "-ConfigLogIntegrity" not in text
    assert 'Invoke-DesignerPhase $phase @(' in text
    assert '"/DumpConfigToFiles"' in text
    assert "Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256" in text
    assert "Assert-TreeHasNoLinksAndMeasure" in text
    assert "Remove-OwnedRunRoot" in text


def test_local_runtime_binds_check_profile_from_source_provenance() -> None:
    text = (ROOT / "integrations" / "local_runtime_base.py").read_text(encoding="utf-8")

    assert "configuration_check_profile_for_source_origin" in text
    assert "configuration_check_profile=configuration_check_profile_for_source_origin(" in text
    assert "config.source_origin" in text
    assert "_recreate_test_environment" in text
    assert "_build_onec_bindings(" in text


def test_private_cf_docs_record_baseline_compatible_check_contract() -> None:
    text = (ROOT / "docs" / "PRIVATE_CF_SOURCE.md").read_text(encoding="utf-8")

    assert "`/CheckConfig -Server`" in text
    assert "`ConfigLogIntegrity`" in text
    assert "strict Product Alpha/Golden" in text
    assert "private-profile:owner-real-cf" in text
