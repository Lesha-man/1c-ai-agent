from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_owner_cf_smoke_uses_server_compatibility_without_weakening_other_guards() -> None:
    text = (ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1").read_text(encoding="utf-8")

    assert 'Invoke-DesignerPhase "10-load-cf"' in text
    assert 'Invoke-DesignerPhase "20-update-database"' in text
    assert 'Invoke-DesignerPhase "30-check-configuration"' in text
    assert '"/CheckConfig"' in text
    assert '"-Server"' in text
    assert "-ConfigLogIntegrity" not in text
    assert "Invoke-DesignerPhase $phase @(" in text
    assert '"/DumpConfigToFiles"' in text
    assert "Get-FileHash -LiteralPath $resolvedCf -Algorithm SHA256" in text
    assert "Assert-TreeHasNoLinksAndMeasure" in text
    assert "Remove-OwnedRunRoot" in text


def test_local_runtime_binds_internal_check_profile_after_config_validation() -> None:
    runtime = (ROOT / "integrations" / "local_runtime_base.py").read_text(encoding="utf-8")
    config = (ROOT / "integrations" / "local_runtime_config.py").read_text(encoding="utf-8")

    assert "configuration_check_profile_for_source_origin" in runtime
    assert "configuration_check_profile=configuration_check_profile_for_source_origin(" in runtime
    assert "config.source_origin" in runtime
    assert "bind_configuration_check_profile_to_source_origin" in config
    assert "configuration_check_profile: ConfigurationCheckProfile" in config

    module = ast.parse(config)
    allowed: set[str] | None = None
    for node in module.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "_ALLOWED_KEYS" for target in node.targets
        ):
            continue
        assert isinstance(node.value, ast.Call)
        assert isinstance(node.value.func, ast.Name) and node.value.func.id == "frozenset"
        assert len(node.value.args) == 1 and isinstance(node.value.args[0], ast.Set)
        allowed = {
            element.value
            for element in node.value.args[0].elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        }
        break
    assert allowed is not None
    assert "configuration_check_profile" not in allowed


def test_private_cf_docs_record_baseline_compatible_check_contract() -> None:
    text = (ROOT / "docs" / "PRIVATE_CF_SOURCE.md").read_text(encoding="utf-8")

    assert "`/CheckConfig -Server`" in text
    assert "`ConfigLogIntegrity`" in text
    assert "strict Product Alpha/Golden" in text
    assert "plain `source_origin` string" in text
    assert "runtime JSON does not allow a `configuration_check_profile`" in text
