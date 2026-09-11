from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent.change_policy import ChangeMode
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.infobase_extension_state import create_product_infobase_intake
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.infobase_runtime import (
    local_runtime_config_from_runtime_input,
    prepare_infobase_runtime_input,
)
from integrations.local_runtime_config import LocalRuntimeConfig
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from tools.onec import OperationControls, OperationStatus

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("selected-infobase integration requires the configured Windows 1C runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _runtime_template(tmp_path: Path, executable: Path) -> LocalRuntimeConfig:
    workspace = tmp_path / "template-workspace"
    mcp = tmp_path / "mcp"
    skills = tmp_path / "skills"
    for path in (workspace, mcp, skills):
        path.mkdir()
    return LocalRuntimeConfig(
        workspace_root=workspace,
        task_root=tmp_path / "tasks",
        mcp_root=mcp,
        skills_root=skills,
        python_executable=Path(sys.executable).resolve(),
        onec_executable=executable,
        provider="openai",
        model="gpt-test",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort=None,
        source_origin="integration-template",
        source_revision="integration-template-revision",
        change_mode=ChangeMode.DIRECT,
        schema_version=4,
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_selected_file_infobase_capture_builds_separate_attested_test(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    controls = OperationControls(timeout_seconds=180)
    selected_environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            FIXTURE,
            tmp_path / "selected-run",
            tmp_path / "selected-evidence",
        )
    )
    runtime_environment: DisposableOneCEnvironment | None = None
    intake = create_product_infobase_intake(
        InfobaseIntakeSettings(
            executable,
            tmp_path / "capture",
            tmp_path / "capture-evidence",
        )
    )
    verify_intake = create_product_infobase_intake(
        InfobaseIntakeSettings(
            executable,
            tmp_path / "verify-capture",
            tmp_path / "verify-evidence",
        )
    )

    try:
        assert await selected_environment.ensure(controls)
        selected_path = selected_environment.infobase_path
        selected = SelectedInfobase(
            "Runner selected DEV",
            InfobasePurpose.DEV_TEST,
            InfobaseTransport.FILE,
            file_path=selected_path,
        )

        prepared = await prepare_infobase_runtime_input(
            intake,
            selected,
            InfobaseCredentials(),
            controls,
        )
        template = _runtime_template(tmp_path, executable)
        config = await local_runtime_config_from_runtime_input(
            template,
            prepared,
            controls,
        )

        assert config.workspace_root == prepared.capture.base_source_root
        assert config.source_revision == prepared.baseline_fingerprint
        assert config.workspace_root != selected_path

        runtime_environment = DisposableOneCEnvironment(
            DisposableOneCSettings(
                executable,
                config.workspace_root,
                tmp_path / "task-test-run",
                tmp_path / "task-test-evidence",
                config.preexisting_extensions,
            )
        )
        assert await runtime_environment.ensure(controls)
        assert runtime_environment.infobase_path != selected_path

        independent = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=runtime_environment.infobase_path,
                evidence_root=tmp_path / "independent-check",
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        checked = await independent.check_configuration(controls)
        assert checked.status is OperationStatus.SUCCEEDED

        recaptured = await prepare_infobase_runtime_input(
            verify_intake,
            selected,
            InfobaseCredentials(),
            controls,
        )
        assert recaptured.capture.base_source_fingerprint == (
            prepared.capture.base_source_fingerprint
        )
        assert recaptured.capture.capture_fingerprint == prepared.capture.capture_fingerprint
    finally:
        if runtime_environment is not None and runtime_environment.settings.run_root.exists():
            runtime_environment.cleanup()
        if verify_intake.settings.capture_root.exists():
            verify_intake.cleanup()
        if intake.settings.capture_root.exists():
            intake.cleanup()
        if selected_environment.settings.run_root.exists():
            selected_environment.cleanup()


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_selected_client_server_infobase_uses_same_runtime_input_path_when_configured(
    tmp_path: Path,
) -> None:
    reference = os.environ.get("ONEC_TEST_CLIENT_SERVER_REF", "").strip()
    if not reference:
        pytest.skip("runner has no ONEC_TEST_CLIENT_SERVER_REF")
    executable = _require_windows_onec()
    username = os.environ.get("ONEC_TEST_CLIENT_SERVER_USER", "").strip()
    password = os.environ.get("ONEC_TEST_CLIENT_SERVER_PASSWORD", "")
    credentials = InfobaseCredentials(username, password)
    controls = OperationControls(timeout_seconds=180)
    intake = create_product_infobase_intake(
        InfobaseIntakeSettings(
            executable,
            tmp_path / "client-server-capture",
            tmp_path / "client-server-evidence",
        )
    )
    runtime_environment: DisposableOneCEnvironment | None = None

    try:
        selected = SelectedInfobase(
            "Runner client-server DEV",
            InfobasePurpose.DEV_TEST,
            InfobaseTransport.CLIENT_SERVER,
            client_server_ref=reference,
        )
        prepared = await prepare_infobase_runtime_input(
            intake,
            selected,
            credentials,
            controls,
        )
        config = await local_runtime_config_from_runtime_input(
            _runtime_template(tmp_path, executable),
            prepared,
            controls,
        )
        runtime_environment = DisposableOneCEnvironment(
            DisposableOneCSettings(
                executable,
                config.workspace_root,
                tmp_path / "client-server-task-test-run",
                tmp_path / "client-server-task-test-evidence",
                config.preexisting_extensions,
            )
        )
        assert await runtime_environment.ensure(controls)
        assert runtime_environment.infobase_path.is_dir()
        assert prepared.capture.transport is InfobaseTransport.CLIENT_SERVER
    finally:
        if runtime_environment is not None and runtime_environment.settings.run_root.exists():
            runtime_environment.cleanup()
        if intake.settings.capture_root.exists():
            intake.cleanup()
