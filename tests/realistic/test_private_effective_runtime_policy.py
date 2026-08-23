from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from integrations.effective_configuration import source_tree_fingerprint

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_POLICY = ROOT / "scripts" / "ci" / "private_effective_runtime.py"
PREPARER = ROOT / "scripts" / "ci" / "prepare-private-effective-extensions.ps1"


def _base_config(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "workspace_root": str(path.parent / "workspace"),
                "task_root": str(path.parent / "tasks"),
                "mcp_root": str(path.parent / "mcp"),
                "skills_root": str(path.parent / "skills"),
                "provider": "openai",
                "model": "gpt-5.6-terra",
                "api_key_env": "OPENAI_API_KEY",
                "reasoning_effort": "high",
                "source_origin": "owner-real-cf",
                "source_revision": "trusted-private-source",
                "change_mode": "direct",
                "allow_direct_fallback": False,
            }
        ),
        encoding="utf-8",
    )
    return path


def _base_manifest(path: Path, run_root: Path) -> Path:
    run_root.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "owner-real-cf",
                "run_root": str(run_root),
                "source_root": str(run_root / "source"),
                "infobase_path": str(run_root / "infobase"),
            }
        ),
        encoding="utf-8",
    )
    return path


def _extension_source(root: Path, value: str = "fixture") -> Path:
    module = root / "CommonModules" / "Shared" / "Ext"
    module.mkdir(parents=True)
    (root / "Configuration.xml").write_text("<MetaDataObject/>", encoding="utf-8")
    (module / "Module.bsl").write_text(value, encoding="utf-8")
    return root


def _extension_payload(root: Path, name: str) -> dict[str, object]:
    return {
        "name": name,
        "source_root": str(root),
        "source_origin": f"owner-real-extension:{name}",
        "source_revision": f"trusted-{name.casefold()}-v1",
        "source_fingerprint": source_tree_fingerprint(root),
        "active": True,
        "safe_mode": True,
    }


def _effective_manifest(
    path: Path,
    run_root: Path,
    extensions: list[dict[str, object]],
) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile": "owner-real-effective-v1",
                "base_profile": "owner-real-cf",
                "run_root": str(run_root),
                "extensions": extensions,
            }
        ),
        encoding="utf-8",
    )
    return path


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RUNTIME_POLICY), *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_base_only_runtime_materialization_and_validation_remain_schema_v3(
    tmp_path: Path,
) -> None:
    base = _base_config(tmp_path / "base.json")
    manifest = _base_manifest(tmp_path / "prepared.json", tmp_path / "prepared-run")
    output = tmp_path / "effective.json"

    materialized = _run(
        "materialize",
        "--base-config",
        str(base),
        "--prepared-manifest",
        str(manifest),
        "--output-config",
        str(output),
    )
    validated = _run(
        "validate",
        "--runtime-config",
        str(output),
        "--prepared-manifest",
        str(manifest),
    )

    assert materialized.returncode == 0, materialized.stderr
    assert validated.returncode == 0, validated.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 3
    assert "preexisting_extensions" not in payload


def test_effective_runtime_binds_sorted_run_owned_extensions_and_validates_exactly(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "prepared-run"
    base = _base_config(tmp_path / "base.json")
    manifest = _base_manifest(tmp_path / "prepared.json", run_root)
    alpha = _extension_source(run_root / "extensions" / "Alpha", "alpha")
    beta = _extension_source(run_root / "extensions" / "Beta", "beta")
    effective = _effective_manifest(
        tmp_path / "effective-prepared.json",
        run_root,
        [_extension_payload(beta, "Beta"), _extension_payload(alpha, "Alpha")],
    )
    output = tmp_path / "runtime.effective.json"

    materialized = _run(
        "materialize",
        "--base-config",
        str(base),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(effective),
        "--output-config",
        str(output),
    )
    validated = _run(
        "validate",
        "--runtime-config",
        str(output),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(effective),
    )

    assert materialized.returncode == 0, materialized.stderr
    assert validated.returncode == 0, validated.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 4
    extensions = payload["preexisting_extensions"]
    assert [item["name"] for item in extensions] == ["Alpha", "Beta"]
    assert all(Path(item["source_root"]).is_relative_to(run_root) for item in extensions)
    assert all(item["active"] is True and item["safe_mode"] is True for item in extensions)


def test_effective_runtime_validation_rejects_extension_drift_after_materialization(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "prepared-run"
    base = _base_config(tmp_path / "base.json")
    manifest = _base_manifest(tmp_path / "prepared.json", run_root)
    source = _extension_source(run_root / "extensions" / "Existing")
    effective = _effective_manifest(
        tmp_path / "effective-prepared.json",
        run_root,
        [_extension_payload(source, "Existing")],
    )
    output = tmp_path / "runtime.effective.json"
    materialized = _run(
        "materialize",
        "--base-config",
        str(base),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(effective),
        "--output-config",
        str(output),
    )
    assert materialized.returncode == 0, materialized.stderr
    (source / "CommonModules" / "Shared" / "Ext" / "Module.bsl").write_text(
        "changed after binding",
        encoding="utf-8",
    )

    validated = _run(
        "validate",
        "--runtime-config",
        str(output),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(effective),
    )

    assert validated.returncode == 2
    assert "source failed trusted validation" in validated.stderr


def test_effective_runtime_rejects_outside_source_and_unsanitized_provenance(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "prepared-run"
    base = _base_config(tmp_path / "base.json")
    manifest = _base_manifest(tmp_path / "prepared.json", run_root)
    outside = _extension_source(tmp_path / "private-customer-source")
    outside_payload = _extension_payload(outside, "Outside")
    effective = _effective_manifest(
        tmp_path / "outside.json",
        run_root,
        [outside_payload],
    )

    outside_result = _run(
        "materialize",
        "--base-config",
        str(base),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(effective),
        "--output-config",
        str(tmp_path / "outside-runtime.json"),
    )
    assert outside_result.returncode == 2
    assert "outside the prepared run root" in outside_result.stderr

    inside = _extension_source(run_root / "extensions" / "Inside")
    unsafe_payload = _extension_payload(inside, "Inside")
    unsafe_payload["source_origin"] = r"C:\private\customer"
    unsafe = _effective_manifest(tmp_path / "unsafe.json", run_root, [unsafe_payload])
    unsafe_result = _run(
        "materialize",
        "--base-config",
        str(base),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(unsafe),
        "--output-config",
        str(tmp_path / "unsafe-runtime.json"),
    )
    assert unsafe_result.returncode == 2
    assert "sanitized identity" in unsafe_result.stderr

    credential_payload = _extension_payload(inside, "Inside")
    credential_payload["source_revision"] = "user:token@example.invalid"
    credential = _effective_manifest(
        tmp_path / "credential.json",
        run_root,
        [credential_payload],
    )
    credential_result = _run(
        "materialize",
        "--base-config",
        str(base),
        "--prepared-manifest",
        str(manifest),
        "--effective-manifest",
        str(credential),
        "--output-config",
        str(tmp_path / "credential-runtime.json"),
    )
    assert credential_result.returncode == 2
    assert "sanitized identity" in credential_result.stderr


def test_trusted_effective_preparer_uses_fixed_owner_paths_and_authoritative_restore() -> None:
    text = PREPARER.read_text(encoding="utf-8")
    assert r"C:\1c-ai-sources\effective-extensions.json" in text
    assert r"C:\1c-ai-sources\extensions" in text
    assert '$ExpectedEffectiveProfile = "owner-real-effective-v1"' in text
    assert "Effective extension manifest does not match the trusted fixed path." in text
    assert "Prepared effective manifest must use its trusted local diagnostics path." in text
    assert "Assert-ContainedPath ([string]$entry.source_root) $trustedExtensionRoot" in text
    assert "Trusted extension source must be a direct child of the fixed extension root." in text
    assert "[Array]::Sort($orderedRecords, [StringComparer]::Ordinal)" in text
    load = text.index('Invoke-ExtensionDesignerPhase "load"')
    check = text.index('Invoke-ExtensionDesignerPhase "check"')
    update = text.index('Invoke-ExtensionDesignerPhase "update"')
    verify = text.index('Invoke-ExtensionDesignerPhase "verify"')
    sidecar = text.index("$sidecar = [ordered]@{")
    assert load < check < update < verify < sidecar
    assert '"/LoadConfigFromFiles"' in text
    assert '"-Extension", $name' in text
    assert '"/CheckConfig"' in text
    assert '"/UpdateDBCfg"' in text
    assert "source_root = [IO.Path]::GetFullPath($destination)" in text
    assert "source_root = $privateSource" not in text[sidecar:]
    assert "Set-Content -LiteralPath $privateSource" not in text
    assert "Remove-Item -LiteralPath $privateSource" not in text
    assert "function Assert-StrictBoolean" in text
    assert "$Value -isnot [bool]" in text
    assert "Assert-StrictBoolean $entry.active" in text
    assert "Assert-StrictBoolean $entry.safe_mode" in text
    assert "[bool]$entry.active" not in text
    assert "[bool]$entry.safe_mode" not in text
    assert "[A-Za-zА-Яа-яЁё0-9._:+-]{0,255}" in text
    assert r"\\p{L}" not in text
