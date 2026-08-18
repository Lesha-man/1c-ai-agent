from __future__ import annotations

import sys
from pathlib import Path

from agent.change_policy import ChangeMode
from integrations.local_runtime_config import LocalRuntimeConfig


def _config(
    tmp_path: Path,
    *,
    change_mode: ChangeMode = ChangeMode.EXTENSION_FIRST,
) -> LocalRuntimeConfig:
    return LocalRuntimeConfig(
        workspace_root=tmp_path / "base",
        task_root=tmp_path / "tasks",
        mcp_root=tmp_path / "mcp",
        skills_root=tmp_path / "skills",
        python_executable=Path(sys.executable),
        onec_executable=None,
        provider="openai",
        model="gpt-test",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="medium",
        source_origin="test",
        source_revision="rev",
        change_mode=change_mode,
    )


def test_extension_first_is_the_default_and_direct_fallback_is_off(tmp_path: Path) -> None:
    config = _config(tmp_path)
    assert config.change_mode is ChangeMode.EXTENSION_FIRST
    assert config.allow_direct_fallback is False


def test_change_policy_participates_in_runtime_identity(tmp_path: Path) -> None:
    extension = _config(tmp_path, change_mode=ChangeMode.EXTENSION_ONLY)
    direct = _config(tmp_path, change_mode=ChangeMode.DIRECT)
    assert (
        extension.runtime_identity.config_fingerprint != direct.runtime_identity.config_fingerprint
    )


def test_task_paths_keep_extension_source_and_snapshot_stores_separate(tmp_path: Path) -> None:
    paths = _config(tmp_path).task_paths("task-12345678")
    assert paths.extension_source_root is not None
    assert paths.extension_state_root is not None
    assert paths.extension_source_root != paths.workspace_state_root
    assert paths.extension_state_root != paths.workspace_state_root
