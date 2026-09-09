from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "tests" / "realistic" / "data" / "realistic-benchmark-enabled.yml"
RUNTIME_POLICY = ROOT / "scripts" / "ci" / "private_effective_runtime.py"
PREPARER = ROOT / "scripts" / "ci" / "prepare-private-effective-extensions.ps1"


def test_paid_realistic_effective_stack_uses_only_fixed_trusted_owner_manifest() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert r"$effectiveOwnerManifest = 'C:\1c-ai-sources\effective-extensions.json'" in text
    assert "${{ inputs.effective" not in text
    assert "prepare-private-effective-extensions.ps1" in text
    assert "private_effective_runtime.py materialize" in text
    assert "private_effective_runtime.py validate" in text
    assert "--effective-manifest $effectivePrepared" in text
    assert "Trusted effective extension manifest path is not a file." in text
    assert "PRIVATE_EFFECTIVE_PREP_MANIFEST" not in text

    prepare = text.index("- name: Prepare sole realistic source from owner CF")
    broker = text.index("- name: Run candidate through trusted private-source broker")
    section = text[prepare:broker]
    assert section.index("smoke-private-cf-source.ps1") < section.index(
        "prepare-private-effective-extensions.ps1"
    )
    assert section.index("prepare-private-effective-extensions.ps1") < section.index(
        "private_effective_runtime.py materialize"
    )
    assert section.index("private_effective_runtime.py materialize") < section.index(
        "private_effective_runtime.py validate"
    )


def test_paid_realistic_effective_sidecar_is_local_and_cleanup_remains_base_manifest_owned() -> (
    None
):
    text = WORKFLOW.read_text(encoding="utf-8")
    assert 'Join-Path $prep "private-effective-prepared-local.json"' in text
    assert "PRIVATE_CF_PREP_MANIFEST=$manifest" in text
    assert "-PreparedManifest $env:PRIVATE_CF_PREP_MANIFEST" in text
    assert "-CleanupOnly" in text
    assert (
        "private-effective-prepared-local.json"
        not in text[text.index("- name: Upload sanitized benchmark evidence only") :]
    )
    broker = text.index("- name: Run candidate through trusted private-source broker")
    prepared_cleanup = text.index("- name: Ensure prepared private CF run cleanup")
    runtime_cleanup = text.index("- name: Remove run-owned Product Alpha runtime")
    summary = text.index("- name: Publish sanitized realistic summary")
    prep_cleanup = text.index("- name: Remove local preparation manifest")
    upload = text.index("- name: Upload sanitized benchmark evidence only")
    assert broker < prepared_cleanup < runtime_cleanup < summary < prep_cleanup < upload
    prepare = text[text.index("- name: Prepare sole realistic source from owner CF") : broker]
    assert "PRIVATE_EFFECTIVE_PROFILE=$effectiveProfile" in prepare
    assert "PRIVATE_EFFECTIVE_EXTENSION_COUNT=$extensionCount" in prepare
    summary_section = text[summary:prep_cleanup]
    assert "$data.source.effective_profile" in summary_section
    assert "$data.source.extension_count" in summary_section
    assert "PRIVATE_EFFECTIVE_PROFILE" not in summary_section
    assert "PRIVATE_EFFECTIVE_EXTENSION_COUNT" not in summary_section
    assert "private-effective-prepared-local.json" not in summary_section
    assert "PRIVATE_CF_PREP_ROOT" not in summary_section


def test_sanitized_realistic_summary_attests_effective_profile_without_extension_names() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    summary = text[
        text.index("- name: Publish sanitized realistic summary") : text.index(
            "- name: Remove local preparation manifest"
        )
    ]
    assert "effective_profile -NotePropertyValue $effectiveProfile" in summary
    assert "extension_count -NotePropertyValue $extensionCount" in summary
    assert "$effectiveProfile = [string]$data.source.effective_profile" in summary
    assert "$extensionCount = [int]$data.source.extension_count" in summary
    assert '"owner-real-effective-v1"' in summary
    assert "effective.extensions.name" not in summary
    assert "source_root" not in summary
    assert "source_revision" not in summary
    assert "source_fingerprint" not in summary

    follow_up = text[text.index("  follow-up-issues:") :]
    assert "Sanitized effective profile is unsupported." in follow_up
    assert "Sanitized extension count is outside policy." in follow_up
    assert "Sanitized effective profile/count disagree." in follow_up


def test_trusted_effective_runtime_helper_and_preparer_share_profile_contract() -> None:
    runtime = RUNTIME_POLICY.read_text(encoding="utf-8")
    preparer = PREPARER.read_text(encoding="utf-8")
    assert 'EXPECTED_BASE_PROFILE = "owner-real-cf"' in runtime
    assert 'EXPECTED_EFFECTIVE_PROFILE = "owner-real-effective-v1"' in runtime
    assert '$ExpectedBaseProfile = "owner-real-cf"' in preparer
    assert '$ExpectedEffectiveProfile = "owner-real-effective-v1"' in preparer
    assert "effective runtime policy imported non-trusted" in runtime
    assert '"effective configuration module", effective_configuration_module' in runtime
    assert "$bootstrap | python -S -" in WORKFLOW.read_text(encoding="utf-8")
    assert (
        WORKFLOW.read_text(encoding="utf-8").count(
            r"& python -S .\.trusted-policy\scripts\ci\private_effective_runtime.py"
        )
        == 4
    )
    assert '"1C MCP bootstrap", mcp_bootstrap' in WORKFLOW.read_text(encoding="utf-8")
    assert '"cc-1c-skills bootstrap", skills_bootstrap' in WORKFLOW.read_text(encoding="utf-8")
    assert (
        "runtime pre-existing extension inputs differ from the trusted prepared manifest" in runtime
    )
    assert 'result["schema_version"] = 4' in runtime
    assert 'result["preexisting_extensions"] = list(extensions)' in runtime
