from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent.change_policy import ChangeMode
from integrations.effective_configuration import ExistingExtensionInput, source_tree_fingerprint
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    PreparedInfobaseCapture,
    SelectedInfobase,
)
from integrations.infobase_runtime import (
    InfobaseRuntimeInputError,
    local_runtime_config_from_capture,
    local_runtime_config_from_runtime_input,
    prepare_infobase_runtime_input,
    reopen_infobase_runtime_input,
)
from integrations.local_runtime_config import LocalRuntimeConfig, load_local_runtime_config
from tools.onec import OperationControls

_PLATFORM_BUILD = "8.3.27.1644"


class _CaptureStore:
    def __init__(self, settings: InfobaseIntakeSettings, capture: PreparedInfobaseCapture) -> None:
        self.settings = settings
        self.capture = capture
        self.prepare_calls = 0
        self.reopen_calls = 0
        self.cleanup_calls = 0

    async def prepare(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PreparedInfobaseCapture:
        del selected, credentials, controls
        self.prepare_calls += 1
        return self.capture

    def reopen(self) -> PreparedInfobaseCapture:
        self.reopen_calls += 1
        return self.capture

    def cleanup(self) -> None:
        self.cleanup_calls += 1


async def _matching_build(executable: Path, controls: OperationControls) -> str:
    del executable, controls
    return _PLATFORM_BUILD


async def _different_build(executable: Path, controls: OperationControls) -> str:
    del executable, controls
    return "8.3.27.1700"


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


def _settings(tmp_path: Path, executable: Path) -> InfobaseIntakeSettings:
    return InfobaseIntakeSettings(
        executable,
        tmp_path / "capture-store",
        tmp_path / "capture-evidence",
    )


def _selected() -> SelectedInfobase:
    return SelectedInfobase(
        "Selected DEV",
        InfobasePurpose.DEV_TEST,
        InfobaseTransport.CLIENT_SERVER,
        client_server_ref="srv-1\\DevBase",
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


def test_capture_can_bind_trusted_existing_extension_name_to_captured_fingerprint(
    tmp_path: Path,
) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path, with_extension=True)
    selected = capture.extensions[0]
    fingerprint = selected.source_fingerprint
    assert fingerprint is not None

    config = local_runtime_config_from_capture(
        template,
        capture,
        selected_existing_extension_name="existing",
    )

    assert config.schema_version == 5
    assert config.change_mode is ChangeMode.EXTENSION_ONLY
    assert not config.allow_direct_fallback
    assert config.selected_existing_extension == selected
    assert config.existing_extension_mutation_target is not None
    assert config.existing_extension_mutation_target.extension_name == "Existing"
    assert config.existing_extension_mutation_target.expected_source_fingerprint == fingerprint


def test_capture_existing_extension_selection_fails_closed_on_unknown_or_drifted_target(
    tmp_path: Path,
) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path, with_extension=True)

    with pytest.raises(InfobaseRuntimeInputError, match="absent or ambiguous"):
        local_runtime_config_from_capture(
            template,
            capture,
            selected_existing_extension_name="Missing",
        )
    with pytest.raises(InfobaseRuntimeInputError, match="differs from the captured baseline"):
        local_runtime_config_from_capture(
            template,
            capture,
            selected_existing_extension_name="Existing",
            expected_source_fingerprint="a" * 64,
        )
    with pytest.raises(InfobaseRuntimeInputError, match="requires an explicit selected"):
        local_runtime_config_from_capture(
            template,
            capture,
            expected_source_fingerprint="a" * 64,
        )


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


@pytest.mark.asyncio
async def test_product_runtime_input_binds_capture_to_exact_platform_without_secrets(
    tmp_path: Path,
) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path)
    assert template.onec_executable is not None
    store = _CaptureStore(_settings(tmp_path, template.onec_executable), capture)

    prepared = await prepare_infobase_runtime_input(
        store,
        _selected(),
        InfobaseCredentials("capture-user", "super-secret"),
        OperationControls(timeout_seconds=30),
        platform_build_resolver=_matching_build,
    )

    assert prepared.platform_build == _PLATFORM_BUILD
    assert prepared.baseline_fingerprint != capture.capture_fingerprint
    assert store.prepare_calls == 1
    persisted = prepared.manifest_path.read_text(encoding="utf-8")
    assert "srv-1" not in persisted
    assert "capture-user" not in persisted
    assert "super-secret" not in persisted
    payload = json.loads(persisted)
    assert payload["capture_fingerprint"] == capture.capture_fingerprint
    assert payload["destination_identity"] == capture.destination_identity
    assert payload["platform_build"] == _PLATFORM_BUILD


@pytest.mark.asyncio
async def test_resume_reopens_prepared_input_without_recapture_and_rejects_platform_drift(
    tmp_path: Path,
) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path)
    assert template.onec_executable is not None
    store = _CaptureStore(_settings(tmp_path, template.onec_executable), capture)
    controls = OperationControls(timeout_seconds=30)
    prepared = await prepare_infobase_runtime_input(
        store,
        _selected(),
        InfobaseCredentials(),
        controls,
        platform_build_resolver=_matching_build,
    )

    reopened = await reopen_infobase_runtime_input(
        store,
        controls,
        platform_build_resolver=_matching_build,
    )

    assert reopened == prepared
    assert store.prepare_calls == 1
    assert store.reopen_calls == 1
    with pytest.raises(InfobaseRuntimeInputError, match="build changed"):
        await reopen_infobase_runtime_input(
            store,
            controls,
            platform_build_resolver=_different_build,
        )
    assert store.prepare_calls == 1


@pytest.mark.asyncio
async def test_runtime_config_uses_composite_baseline_identity_and_blocks_wrong_platform(
    tmp_path: Path,
) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path, with_extension=True)
    assert template.onec_executable is not None
    store = _CaptureStore(_settings(tmp_path, template.onec_executable), capture)
    controls = OperationControls(timeout_seconds=30)
    prepared = await prepare_infobase_runtime_input(
        store,
        _selected(),
        InfobaseCredentials(),
        controls,
        platform_build_resolver=_matching_build,
    )

    config = await local_runtime_config_from_runtime_input(
        template,
        prepared,
        controls,
        platform_build_resolver=_matching_build,
    )

    assert config.source_origin == capture.source_origin
    assert config.source_revision == prepared.baseline_fingerprint
    assert config.runtime_identity.source_revision == prepared.baseline_fingerprint
    assert [item.name for item in config.preexisting_extensions] == ["Existing"]

    selected = await local_runtime_config_from_runtime_input(
        template,
        prepared,
        controls,
        selected_existing_extension_name="Existing",
        platform_build_resolver=_matching_build,
    )
    assert selected.change_mode is ChangeMode.EXTENSION_ONLY
    assert selected.selected_existing_extension == capture.extensions[0]
    assert selected.existing_extension_mutation_target is not None
    assert (
        selected.existing_extension_mutation_target.expected_source_fingerprint
        == capture.extensions[0].source_fingerprint
    )

    with pytest.raises(InfobaseRuntimeInputError, match="differs"):
        await local_runtime_config_from_runtime_input(
            template,
            prepared,
            controls,
            platform_build_resolver=_different_build,
        )


@pytest.mark.asyncio
async def test_incomplete_runtime_input_persistence_cleans_owned_capture(tmp_path: Path) -> None:
    template = _template(tmp_path)
    capture = _capture(tmp_path)
    assert template.onec_executable is not None
    store = _CaptureStore(_settings(tmp_path, template.onec_executable), capture)
    (capture.capture_root / "runtime-input.json").write_text("occupied", encoding="utf-8")

    with pytest.raises(InfobaseRuntimeInputError, match="already exists"):
        await prepare_infobase_runtime_input(
            store,
            _selected(),
            InfobaseCredentials(),
            OperationControls(timeout_seconds=30),
            platform_build_resolver=_matching_build,
        )

    assert store.cleanup_calls == 1
