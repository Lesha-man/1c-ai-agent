from __future__ import annotations

import json
import sys
from pathlib import Path

from agent.change_policy import ChangeMode
from integrations.effective_configuration import ExistingExtensionInput, source_tree_fingerprint
from integrations.infobase_intake import InfobaseTransport, PreparedInfobaseCapture
from integrations.infobase_runtime import local_runtime_config_from_capture
from integrations.local_runtime_config import LocalRuntimeConfig, load_local_runtime_config


def _template(tmp_path: Path) -> LocalRuntimeConfig:
    workspace = tmp_path / "legacy-workspace"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    for path in (workspace, mcp, skills):
        path.mkdir()
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    config_file = tmp_path / "runtime.json"
    config_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "workspace_root": str(workspace),
                "task_root": str(tmp_path / "tasks"),
                "mcp_root": str(mcp),
                "skills_root": str(skills),
                "python_executable": sys.executable,
                "onec_executable": str(executable),
                "provider": "openai",
                "model": "gpt-test",
                "api_key_env": "OPENAI_API_KEY",
                "source_origin": "manual-workspace",
                "source_revision": "legacy-revision",
                "change_mode": "direct",
            }
        ),
        encoding="utf-8",
    )
    return load_local_runtime_config(config_file)


def _capture(tmp_path: Path, *, with_extension: bool = False) -> PreparedInfobaseCapture:
    root = tmp_path / "capture"
    base = root / "base"
    base.mkdir(parents=True)
    (base / "Configuration.xml").write_text("<MetaDataObject/>", encoding="utf-8")
    base_fingerprint = source_tree_fingerprint(base)
    extensions: tuple[ExistingExtensionInput, ...] = ()
    if with_extension:
        extension_root = root / "extensions" / "Existing"
        extension_root.mkdir(parents=True)
        (extension_root / "Configuration.xml").write_text(
            "<MetaDataObject extension='Existing'/>",
            encoding="utf-8",
        )
        extension_fingerprint = source_tree_fingerprint(extension_root)
        extensions = (
            ExistingExtensionInput(
                "Existing",
                extension_root,
                "selected-infobase-extension:Existing",
                extension_fingerprint,
                True,
                True,
                extension_fingerprint,
            ),
        )
    return PreparedInfobaseCapture(
        root,
        "Selected DEV",
        InfobaseTransport.CLIENT_SERVER,
        "a" * 64,
        base,
        base_fingerprint,
        extensions,
        "b" * 64,
    )


def test_capture_replaces_manual_workspace_with_run_owned_internal_source(tmp_path: Path) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path)

    config = local_runtime_config_from_capture(template, capture)

    assert config.workspace_root == capture.base_source_root
    assert config.source_origin == capture.source_origin
    assert config.source_revision == capture.capture_fingerprint
    assert config.change_mode is ChangeMode.DIRECT
    assert config.preexisting_extensions == ()
    assert template.workspace_root != config.workspace_root


def test_capture_preserves_effective_extensions_as_separate_runtime_inputs(tmp_path: Path) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path, with_extension=True)

    config = local_runtime_config_from_capture(template, capture)

    assert config.schema_version == 4
    assert [item.name for item in config.preexisting_extensions] == ["Existing"]
    assert config.preexisting_extensions[0].source_root != config.workspace_root
    assert config.effective_configuration_manifest.fingerprint


def test_runtime_identity_contains_only_sanitized_capture_identity(tmp_path: Path) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path)

    config = local_runtime_config_from_capture(template, capture)
    serialized = json.dumps(config.identity_payload(), ensure_ascii=False, sort_keys=True)

    assert "srv-1" not in serialized
    assert "capture-user" not in serialized
    assert "super-secret" not in serialized
    assert capture.destination_identity not in serialized
    assert capture.source_origin in serialized
    assert capture.capture_fingerprint in serialized
