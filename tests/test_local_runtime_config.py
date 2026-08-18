from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.change_policy import ChangeMode
from integrations.local_runtime_config import (
    LocalRuntimeConfigError,
    load_local_runtime_config,
)


def _roots(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    workspace = tmp_path / "workspace"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    task_root = tmp_path / "tasks"
    executable = tmp_path / "1cv8.exe"
    for path in (workspace, mcp, skills):
        path.mkdir()
    executable.write_bytes(b"stub")
    return workspace, mcp, skills, task_root, executable


def _config_payload(tmp_path: Path) -> dict[str, object]:
    workspace, mcp, skills, task_root, executable = _roots(tmp_path)
    return {
        "schema_version": 1,
        "workspace_root": str(workspace),
        "task_root": str(task_root),
        "mcp_root": str(mcp),
        "skills_root": str(skills),
        "python_executable": __import__("sys").executable,
        "onec_executable": str(executable),
        "provider": "openai",
        "model": "gpt-test",
        "api_key_env": "OPENAI_API_KEY",
        "source_revision": "rev-1",
    }


def test_runtime_config_resolves_safe_paths_and_identity_without_secret_values(
    tmp_path: Path,
) -> None:
    payload = _config_payload(tmp_path)
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    config = load_local_runtime_config(config_file)

    assert config.provider == "openai"
    assert config.model == "gpt-test"
    assert config.change_mode is ChangeMode.DIRECT
    assert config.schema_version == 1
    assert "change_mode" not in config.identity_payload()
    assert "extension_source_root" not in config.identity_payload()
    assert config.runtime_identity.config_fingerprint
    assert config.runtime_identity.source_revision == "rev-1"
    paths = config.task_paths("0123456789abcdef0123456789abcdef")
    assert paths.task_dir.parent == config.task_root
    assert paths.workspace_state_root.name.startswith(".workspace-")
    assert paths.onec_run_root.name.startswith(".onec-test-")
    assert paths.evidence_root == paths.task_dir / "evidence"


def test_schema_v2_defaults_new_configs_to_extension_first(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["schema_version"] = 2
    config_file = tmp_path / "runtime-v2.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    config = load_local_runtime_config(config_file)

    assert config.schema_version == 2
    assert config.change_mode is ChangeMode.EXTENSION_FIRST
    assert config.identity_payload()["change_mode"] == ChangeMode.EXTENSION_FIRST.value


def test_legacy_policy_override_explicitly_upgrades_schema(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")
    config = load_local_runtime_config(config_file)

    updated = config.with_overrides(change_mode=ChangeMode.EXTENSION_FIRST)

    assert updated.schema_version == 2
    assert updated.change_mode is ChangeMode.EXTENSION_FIRST


def test_config_load_does_not_require_creation_template_for_resume(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["schema_version"] = 2
    template = tmp_path / "extension-template"
    template.mkdir()
    payload["extension_source_root"] = str(template)
    config_file = tmp_path / "runtime-v2.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")
    template.rmdir()

    config = load_local_runtime_config(config_file)

    assert config.extension_source_root == template


def test_deepseek_config_uses_provider_scoped_defaults(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["provider"] = "DeepSeek"
    payload.pop("model")
    payload.pop("api_key_env")
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    config = load_local_runtime_config(config_file)

    assert config.provider == "deepseek"
    assert config.model == "deepseek-v4-pro"
    assert config.api_key_env == "DEEPSEEK_API_KEY"
    assert config.reasoning_effort is None
    assert "DEEPSEEK_API_KEY" in repr(config.identity_payload())
    assert "private" not in repr(config.identity_payload()).casefold()


def test_provider_override_replaces_old_provider_defaults(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["reasoning_effort"] = "minimal"
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")
    config = load_local_runtime_config(config_file)

    updated = config.with_overrides(provider="deepseek")

    assert updated.provider == "deepseek"
    assert updated.model == "deepseek-v4-pro"
    assert updated.api_key_env == "DEEPSEEK_API_KEY"
    assert updated.reasoning_effort is None
    assert updated.runtime_identity != config.runtime_identity


def test_deepseek_config_rejects_unsupported_reasoning_effort(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["provider"] = "deepseek"
    payload["model"] = "deepseek-v4-flash"
    payload["api_key_env"] = "DEEPSEEK_API_KEY"
    payload["reasoning_effort"] = "minimal"
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(LocalRuntimeConfigError, match="deepseek reasoning_effort"):
        load_local_runtime_config(config_file)


def test_runtime_config_rejects_inline_secrets(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["api_key"] = "should-never-be-here"
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(LocalRuntimeConfigError, match="secrets must come from environment"):
        load_local_runtime_config(config_file)


def test_runtime_config_rejects_task_root_inside_mutable_workspace(tmp_path: Path) -> None:
    workspace, mcp, skills, _, executable = _roots(tmp_path)
    payload = {
        "workspace_root": str(workspace),
        "task_root": str(workspace / "tasks"),
        "mcp_root": str(mcp),
        "skills_root": str(skills),
        "python_executable": __import__("sys").executable,
        "onec_executable": str(executable),
        "model": "gpt-test",
    }
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(LocalRuntimeConfigError, match="task_root"):
        load_local_runtime_config(config_file)


def test_runtime_config_rejects_unknown_fields_and_unsafe_task_ids(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    payload["provider_native_tool"] = "call_tool"
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(LocalRuntimeConfigError, match="unknown local runtime config fields"):
        load_local_runtime_config(config_file)

    payload.pop("provider_native_tool")
    config_file.write_text(json.dumps(payload), encoding="utf-8")
    config = load_local_runtime_config(config_file)
    with pytest.raises(LocalRuntimeConfigError, match="task_id"):
        config.task_paths("../escape")


def test_runtime_config_applies_validated_cli_overrides(tmp_path: Path) -> None:
    payload = _config_payload(tmp_path)
    config_file = tmp_path / "runtime.json"
    config_file.write_text(json.dumps(payload), encoding="utf-8")
    config = load_local_runtime_config(config_file)
    alternate_workspace = tmp_path / "alternate-workspace"
    alternate_workspace.mkdir()
    alternate_tasks = tmp_path / "alternate-tasks"

    updated = config.with_overrides(
        workspace_root=alternate_workspace,
        task_root=alternate_tasks,
        provider="openai",
        model="gpt-override",
        max_attempts=5,
        model_timeout_seconds=30,
        operation_timeout_seconds=60,
        max_cycles=6,
    )

    assert updated.workspace_root == alternate_workspace
    assert updated.task_root == alternate_tasks
    assert updated.model == "gpt-override"
    assert updated.max_attempts == 5
    assert updated.model_timeout_seconds == 30
    assert updated.operation_timeout_seconds == 60
    assert updated.max_cycles == 6

    with pytest.raises(LocalRuntimeConfigError, match="provider"):
        config.with_overrides(provider="custom-provider")
