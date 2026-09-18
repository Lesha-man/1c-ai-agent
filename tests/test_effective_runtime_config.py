from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from agent.change_policy import ChangeMode
from integrations.effective_configuration import (
    ExistingExtensionInput,
    ExistingExtensionMutationTarget,
)
from integrations.local_runtime_config import (
    LocalRuntimeConfig,
    LocalRuntimeConfigError,
    load_local_runtime_config,
)


def _source(root: Path, value: str = "source") -> Path:
    root.mkdir(parents=True)
    (root / "Configuration.xml").write_text(value, encoding="utf-8")
    return root


def _config(
    tmp_path: Path,
    extensions: tuple[ExistingExtensionInput, ...],
    *,
    change_mode: ChangeMode = ChangeMode.DIRECT,
    extension_name: str = "OneCAIAgent",
) -> LocalRuntimeConfig:
    workspace = _source(tmp_path / "base", "base")
    tasks = tmp_path / "tasks"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    for path in (tasks, mcp, skills):
        path.mkdir()
    return LocalRuntimeConfig(
        workspace_root=workspace,
        task_root=tasks,
        mcp_root=mcp,
        skills_root=skills,
        python_executable=Path(sys.executable),
        onec_executable=None,
        provider="openai",
        model="gpt-test",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort="medium",
        source_origin="base-origin",
        source_revision="base-revision",
        change_mode=change_mode,
        extension_name=extension_name,
        schema_version=4,
        preexisting_extensions=extensions,
    )


def _extension(tmp_path: Path, name: str, value: str = "one") -> ExistingExtensionInput:
    return ExistingExtensionInput(
        name,
        _source(tmp_path / name, value),
        f"origin:{name}",
        f"revision:{name}",
    )


def test_schema_v4_runtime_identity_changes_when_effective_layer_changes(tmp_path: Path) -> None:
    extension_root = _source(tmp_path / "external" / "Existing", "one")
    first = ExistingExtensionInput("Existing", extension_root, "origin", "revision")
    first_config = _config(tmp_path / "first", (first,))

    (extension_root / "Configuration.xml").write_text("two", encoding="utf-8")
    second = ExistingExtensionInput("Existing", extension_root, "origin", "revision")
    second_config = _config(tmp_path / "second", (second,))

    assert (
        first_config.runtime_identity.config_fingerprint
        != second_config.runtime_identity.config_fingerprint
    )


def test_schema_v4_identity_has_sanitized_effective_manifest_without_customer_path(
    tmp_path: Path,
) -> None:
    extension = _extension(tmp_path / "private", "Existing")
    config = _config(tmp_path / "runtime", (extension,))
    payload = config.identity_payload()
    serialized = json.dumps(payload, ensure_ascii=False)
    fingerprint = extension.source_fingerprint

    assert fingerprint is not None
    assert payload["effective_configuration"] == config.effective_configuration_manifest.to_dict()
    assert str(extension.source_root) not in serialized
    assert fingerprint in serialized


def test_legacy_schemas_remain_base_only_and_unchanged_by_default(tmp_path: Path) -> None:
    workspace = tmp_path / "base"
    tasks = tmp_path / "tasks"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    for path in (workspace, tasks, mcp, skills):
        path.mkdir()
    config = LocalRuntimeConfig(
        workspace,
        tasks,
        mcp,
        skills,
        Path(sys.executable),
        None,
        "openai",
        "gpt-test",
        "OPENAI_API_KEY",
        None,
        "origin",
        "revision",
        change_mode=ChangeMode.DIRECT,
        schema_version=3,
    )
    assert config.preexisting_extensions == ()
    assert "effective_configuration" not in config.identity_payload()


def test_preexisting_extensions_require_schema_v4(tmp_path: Path) -> None:
    extension = _extension(tmp_path / "private", "Existing")
    with pytest.raises(LocalRuntimeConfigError, match="schema version 4"):
        LocalRuntimeConfig(
            workspace_root=tmp_path / "base",
            task_root=tmp_path / "tasks",
            mcp_root=tmp_path / "mcp",
            skills_root=tmp_path / "skills",
            python_executable=Path(sys.executable),
            onec_executable=None,
            provider="openai",
            model="gpt-test",
            api_key_env="OPENAI_API_KEY",
            reasoning_effort=None,
            source_origin="origin",
            source_revision="revision",
            change_mode=ChangeMode.DIRECT,
            schema_version=3,
            preexisting_extensions=(extension,),
        )


def test_task_owned_extension_name_cannot_collide_with_existing_layer(tmp_path: Path) -> None:
    extension = _extension(tmp_path / "private", "Existing")
    with pytest.raises(LocalRuntimeConfigError, match="collides"):
        _config(
            tmp_path / "runtime",
            (extension,),
            change_mode=ChangeMode.EXTENSION_FIRST,
            extension_name="existing",
        )


def test_preexisting_extension_cannot_overlap_mutable_base(tmp_path: Path) -> None:
    workspace = _source(tmp_path / "runtime" / "base")
    extension = ExistingExtensionInput(
        "Existing",
        workspace,
        "origin",
        "revision",
    )
    tasks = tmp_path / "runtime" / "tasks"
    mcp = tmp_path / "runtime" / "mcp"
    skills = tmp_path / "runtime" / "skills"
    for path in (tasks, mcp, skills):
        path.mkdir()
    with pytest.raises(LocalRuntimeConfigError, match="separate from mutable"):
        LocalRuntimeConfig(
            workspace,
            tasks,
            mcp,
            skills,
            Path(sys.executable),
            None,
            "openai",
            "gpt-test",
            "OPENAI_API_KEY",
            None,
            "origin",
            "revision",
            change_mode=ChangeMode.DIRECT,
            schema_version=4,
            preexisting_extensions=(extension,),
        )


@pytest.mark.parametrize("dependency_name", ["mcp", "skills"])
def test_preexisting_extension_cannot_overlap_dependency_roots(
    tmp_path: Path,
    dependency_name: str,
) -> None:
    workspace = _source(tmp_path / "base", "base")
    tasks = tmp_path / "tasks"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    tasks.mkdir()
    mcp.mkdir()
    skills.mkdir()
    dependency_root = mcp if dependency_name == "mcp" else skills
    extension = ExistingExtensionInput(
        "Existing",
        _source(dependency_root / "extension"),
        "origin",
        "revision",
    )

    dependency_label = "MCP" if dependency_name == "mcp" else "skills"
    with pytest.raises(
        LocalRuntimeConfigError,
        match=f"separate from {dependency_label}",
    ):
        LocalRuntimeConfig(
            workspace_root=workspace,
            task_root=tasks,
            mcp_root=mcp,
            skills_root=skills,
            python_executable=Path(sys.executable),
            onec_executable=None,
            provider="openai",
            model="gpt-test",
            api_key_env="OPENAI_API_KEY",
            reasoning_effort=None,
            source_origin="origin",
            source_revision="revision",
            change_mode=ChangeMode.DIRECT,
            schema_version=4,
            preexisting_extensions=(extension,),
        )


def test_loader_accepts_sanitized_multiple_extension_manifest(tmp_path: Path) -> None:
    base = _source(tmp_path / "base", "base")
    alpha = _source(tmp_path / "alpha", "alpha")
    beta = _source(tmp_path / "beta", "beta")
    for name in ("tasks", "mcp", "skills"):
        (tmp_path / name).mkdir()
    config_path = tmp_path / "runtime.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "workspace_root": str(base),
                "task_root": "tasks",
                "mcp_root": "mcp",
                "skills_root": "skills",
                "python_executable": sys.executable,
                "provider": "openai",
                "model": "gpt-test",
                "api_key_env": "OPENAI_API_KEY",
                "source_origin": "base-origin",
                "source_revision": "base-revision",
                "change_mode": "direct",
                "preexisting_extensions": [
                    {
                        "name": "Beta",
                        "source_root": str(beta),
                        "source_origin": "origin-beta",
                        "source_revision": "rev-beta",
                        "active": True,
                        "safe_mode": True,
                    },
                    {
                        "name": "Alpha",
                        "source_root": str(alpha),
                        "source_origin": "origin-alpha",
                        "source_revision": "rev-alpha",
                        "active": True,
                        "safe_mode": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    loaded = load_local_runtime_config(config_path)
    assert [item.name for item in loaded.preexisting_extensions] == ["Alpha", "Beta"]
    assert loaded.task_paths("task-12345678").effective_extension_source_root is not None


def test_dependency_alias_cannot_hide_extension_source_overlap(tmp_path: Path) -> None:
    extension = ExistingExtensionInput(
        "Existing",
        _source(tmp_path / "private-extension"),
        "fixture:existing",
        "revision:existing",
    )
    config = _config(tmp_path / "runtime", (extension,))
    alias = tmp_path / "dependency-alias"
    try:
        alias.symlink_to(extension.source_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation is unavailable")

    with pytest.raises(LocalRuntimeConfigError, match="MCP dependency root"):
        replace(config, mcp_root=alias)



def test_schema_v5_selects_existing_extension_by_exact_fingerprint(tmp_path: Path) -> None:
    selected = _extension(tmp_path / "private", "CustomerPatch")
    fingerprint = selected.source_fingerprint
    assert fingerprint is not None
    config = replace(
        _config(
            tmp_path / "runtime",
            (selected,),
            change_mode=ChangeMode.EXTENSION_ONLY,
        ),
        schema_version=5,
        extension_source_root=None,
        existing_extension_mutation_target=ExistingExtensionMutationTarget(
            "customerpatch",
            fingerprint,
        ),
    )

    assert config.selected_existing_extension == selected
    assert config.mutation_extension_name == "CustomerPatch"
    assert config.mutation_extension_source_root == selected.source_root
    assert config.identity_payload()["existing_extension_mutation_target"] == {
        "extension_name": "customerpatch",
        "expected_source_fingerprint": fingerprint,
    }


def test_existing_extension_target_rejects_unknown_or_wrong_fingerprint(tmp_path: Path) -> None:
    selected = _extension(tmp_path / "private", "CustomerPatch")
    base = _config(
        tmp_path / "runtime",
        (selected,),
        change_mode=ChangeMode.EXTENSION_ONLY,
    )
    with pytest.raises(LocalRuntimeConfigError, match="not present"):
        replace(
            base,
            schema_version=5,
            extension_source_root=None,
            existing_extension_mutation_target=ExistingExtensionMutationTarget(
                "Missing",
                "a" * 64,
            ),
        )
    with pytest.raises(LocalRuntimeConfigError, match="fingerprint mismatch"):
        replace(
            base,
            schema_version=5,
            extension_source_root=None,
            existing_extension_mutation_target=ExistingExtensionMutationTarget(
                "CustomerPatch",
                "b" * 64,
            ),
        )


@pytest.mark.parametrize(
    ("mode", "fallback", "template", "message"),
    [
        (ChangeMode.DIRECT, False, False, "requires an extension change mode"),
        (ChangeMode.EXTENSION_FIRST, True, False, "cannot allow direct/base fallback"),
        (ChangeMode.EXTENSION_ONLY, False, True, "cannot also use extension_source_root"),
    ],
)
def test_existing_extension_target_rejects_unsafe_mutation_policy(
    tmp_path: Path,
    mode: ChangeMode,
    fallback: bool,
    template: bool,
    message: str,
) -> None:
    selected = _extension(tmp_path / "private", "CustomerPatch")
    fingerprint = selected.source_fingerprint
    assert fingerprint is not None
    base = _config(tmp_path / "runtime", (selected,), change_mode=ChangeMode.DIRECT)
    extension_template = _source(tmp_path / "template") if template else None

    with pytest.raises(LocalRuntimeConfigError, match=message):
        replace(
            base,
            schema_version=5,
            change_mode=mode,
            allow_direct_fallback=fallback,
            extension_source_root=extension_template,
            existing_extension_mutation_target=ExistingExtensionMutationTarget(
                "CustomerPatch",
                fingerprint,
            ),
        )


def test_loader_accepts_trusted_existing_extension_target_without_customer_path(
    tmp_path: Path,
) -> None:
    base = _source(tmp_path / "base", "base")
    selected = _source(tmp_path / "private" / "CustomerPatch", "selected")
    extension = ExistingExtensionInput(
        "CustomerPatch",
        selected,
        "origin-customer",
        "rev-customer",
    )
    fingerprint = extension.source_fingerprint
    assert fingerprint is not None
    for name in ("tasks", "mcp", "skills"):
        (tmp_path / name).mkdir()
    config_path = tmp_path / "runtime.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": 5,
                "workspace_root": str(base),
                "task_root": "tasks",
                "mcp_root": "mcp",
                "skills_root": "skills",
                "python_executable": sys.executable,
                "provider": "openai",
                "model": "gpt-test",
                "api_key_env": "OPENAI_API_KEY",
                "source_origin": "base-origin",
                "source_revision": "base-revision",
                "change_mode": "extension-only",
                "preexisting_extensions": [
                    {
                        "name": extension.name,
                        "source_root": str(extension.source_root),
                        "source_origin": extension.source_origin,
                        "source_revision": extension.source_revision,
                        "source_fingerprint": fingerprint,
                    }
                ],
                "existing_extension_mutation_target": {
                    "extension_name": "CustomerPatch",
                    "expected_source_fingerprint": fingerprint,
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = load_local_runtime_config(config_path)
    payload = loaded.identity_payload()
    serialized = json.dumps(payload, ensure_ascii=False)

    assert loaded.selected_existing_extension is not None
    assert loaded.mutation_extension_name == "CustomerPatch"
    assert str(extension.source_root) not in serialized
    assert payload["existing_extension_mutation_target"] == {
        "extension_name": "CustomerPatch",
        "expected_source_fingerprint": fingerprint,
    }
