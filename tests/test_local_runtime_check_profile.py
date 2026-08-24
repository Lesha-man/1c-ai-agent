from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from integrations.local_runtime_config import LocalRuntimeConfigError, load_local_runtime_config
from integrations.onec_cli import (
    ConfigurationCheckProfile,
    configuration_check_profile_for_source_origin,
)


def _payload(tmp_path: Path, *, source_origin: str) -> dict[str, object]:
    workspace = tmp_path / "workspace"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    for path in (workspace, mcp, skills):
        path.mkdir()
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    return {
        "schema_version": 1,
        "workspace_root": str(workspace),
        "task_root": str(tmp_path / "tasks"),
        "mcp_root": str(mcp),
        "skills_root": str(skills),
        "python_executable": sys.executable,
        "onec_executable": str(executable),
        "provider": "openai",
        "model": "gpt-test",
        "api_key_env": "OPENAI_API_KEY",
        "source_origin": source_origin,
        "source_revision": "rev-1",
    }


def test_runtime_json_cannot_select_server_check_profile(tmp_path: Path) -> None:
    payload = _payload(tmp_path, source_origin="private-profile:owner-real-cf")
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    config = load_local_runtime_config(path)

    assert config.configuration_check_profile is ConfigurationCheckProfile.STRICT
    assert (
        configuration_check_profile_for_source_origin(config.source_origin)
        is ConfigurationCheckProfile.STRICT
    )
    assert "configuration_check_profile" not in config.identity_payload()

    payload["configuration_check_profile"] = "server"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(LocalRuntimeConfigError, match="unknown local runtime config fields"):
        load_local_runtime_config(path)


def test_programmatic_server_profile_is_identity_bound_to_trusted_provenance(
    tmp_path: Path,
) -> None:
    payload = _payload(tmp_path, source_origin="private-profile:owner-real-cf")
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    strict = load_local_runtime_config(path)

    server = strict.with_overrides(
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
    )

    assert server.configuration_check_profile is ConfigurationCheckProfile.SERVER
    assert server.source_origin == "private-profile:owner-real-cf"
    assert (
        configuration_check_profile_for_source_origin(server.source_origin)
        is ConfigurationCheckProfile.SERVER
    )
    assert server.identity_payload()["configuration_check_profile"] == "server"
    assert server.runtime_identity != strict.runtime_identity


def test_server_profile_rejects_untrusted_source_provenance(tmp_path: Path) -> None:
    payload = _payload(tmp_path, source_origin="local-workspace")
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    config = load_local_runtime_config(path)

    with pytest.raises(LocalRuntimeConfigError, match="trusted owner-real-cf provenance"):
        config.with_overrides(configuration_check_profile=ConfigurationCheckProfile.SERVER)
