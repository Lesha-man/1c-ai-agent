from __future__ import annotations

import sys
from pathlib import Path

import pytest

from integrations import local_runtime_base
from integrations.effective_configuration import ExistingExtensionInput
from integrations.local_runtime_base import LocalRuntimeError
from integrations.local_runtime_config import LocalRuntimeConfig


def _source(root: Path, value: str) -> Path:
    root.mkdir(parents=True)
    (root / "Configuration.xml").write_text(value, encoding="utf-8")
    return root


def _config(
    tmp_path: Path,
    *,
    with_extension: bool = True,
) -> LocalRuntimeConfig:
    workspace = _source(tmp_path / "runtime" / "base", "base")
    task_root = tmp_path / "runtime" / "tasks"
    mcp_root = tmp_path / "runtime" / "mcp"
    skills_root = tmp_path / "runtime" / "skills"
    for path in (task_root, mcp_root, skills_root):
        path.mkdir(parents=True)
    extensions: tuple[ExistingExtensionInput, ...] = ()
    if with_extension:
        source = _source(tmp_path / "private" / "Existing", "extension")
        extensions = (
            ExistingExtensionInput(
                "Existing",
                source,
                "fixture:Existing",
                "revision:Existing",
            ),
        )
    return LocalRuntimeConfig(
        workspace_root=workspace,
        task_root=task_root,
        mcp_root=mcp_root,
        skills_root=skills_root,
        python_executable=Path(sys.executable),
        onec_executable=None,
        provider="openai",
        model="gpt-test",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="medium",
        source_origin="fixture:base",
        source_revision="revision:base",
        schema_version=4,
        preexisting_extensions=extensions,
    )


def test_new_task_captures_immutable_extension_snapshot_without_changing_identity(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    paths = config.task_paths("task-12345678")

    runtime, created = local_runtime_base._materialize_effective_runtime_config(
        config,
        paths,
        initialized=False,
    )

    assert created
    snapshot = paths.effective_extension_source_root
    assert snapshot is not None and snapshot.is_dir()
    assert runtime.identity_payload() == config.identity_payload()
    assert runtime.preexisting_extensions[0].source_root.is_relative_to(snapshot)
    assert runtime.preexisting_extensions[0].source_root != config.preexisting_extensions[0].source_root
    assert (
        runtime.preexisting_extensions[0].source_fingerprint
        == config.preexisting_extensions[0].source_fingerprint
    )
    local_runtime_base._cleanup_effective_extension_snapshot(paths)
    assert not snapshot.exists()


def test_resume_reopens_exact_snapshot_and_rejects_missing_snapshot(tmp_path: Path) -> None:
    config = _config(tmp_path)
    paths = config.task_paths("task-12345678")
    first, created = local_runtime_base._materialize_effective_runtime_config(
        config,
        paths,
        initialized=False,
    )
    assert created

    resumed, created_again = local_runtime_base._materialize_effective_runtime_config(
        config,
        paths,
        initialized=True,
    )

    assert not created_again
    assert resumed.preexisting_extensions[0].source_root == first.preexisting_extensions[0].source_root
    local_runtime_base._cleanup_effective_extension_snapshot(paths)
    with pytest.raises(LocalRuntimeError, match="could not reopen"):
        local_runtime_base._materialize_effective_runtime_config(
            config,
            paths,
            initialized=True,
        )


def test_resume_fails_closed_when_configured_extension_source_drifted(tmp_path: Path) -> None:
    config = _config(tmp_path)
    paths = config.task_paths("task-12345678")
    local_runtime_base._materialize_effective_runtime_config(
        config,
        paths,
        initialized=False,
    )
    source = config.preexisting_extensions[0].source_root / "Configuration.xml"
    source.write_text("changed after task creation", encoding="utf-8")

    with pytest.raises(LocalRuntimeError, match="source changed since configuration capture"):
        local_runtime_base._materialize_effective_runtime_config(
            config,
            paths,
            initialized=True,
        )

    local_runtime_base._cleanup_effective_extension_snapshot(paths)


def test_empty_manifest_rejects_unexpected_persisted_extension_snapshot(tmp_path: Path) -> None:
    config = _config(tmp_path, with_extension=False)
    paths = config.task_paths("task-12345678")
    snapshot = paths.effective_extension_source_root
    assert snapshot is not None
    snapshot.mkdir()

    with pytest.raises(LocalRuntimeError, match="configured manifest is empty"):
        local_runtime_base._materialize_effective_runtime_config(
            config,
            paths,
            initialized=True,
        )
