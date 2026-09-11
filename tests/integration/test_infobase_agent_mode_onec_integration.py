from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.infobase_extension_state import create_product_infobase_intake
from integrations.infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeSettings,
    InfobasePurpose,
    InfobaseTransport,
    SelectedInfobase,
)
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.onec import OperationControls, OperationStatus

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("Designer Agent Mode integration requires the configured Windows 1C runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


async def _attach_extension(
    executable: Path,
    infobase: Path,
    evidence_root: Path,
    controls: OperationControls,
) -> None:
    adapter = OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase,
            EXTENSION_FIXTURE,
            EXTENSION_NAME,
            evidence_root,
            executable,
            disposable_test_infobase=True,
        )
    )
    loaded = await adapter.reload_source(controls)
    assert loaded.status is OperationStatus.SUCCEEDED
    checked = await adapter.check_configuration(controls)
    assert checked.status is OperationStatus.SUCCEEDED
    updated = await adapter.update_database(controls)
    assert updated.status is OperationStatus.SUCCEEDED


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_selected_infobase_extension_state_is_read_through_designer_agent_mode(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    controls = OperationControls(timeout_seconds=180)
    selected_environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            BASE_FIXTURE,
            tmp_path / "selected-run",
            tmp_path / "selected-evidence",
        )
    )
    intake = create_product_infobase_intake(
        InfobaseIntakeSettings(
            executable,
            tmp_path / "capture",
            tmp_path / "capture-evidence",
        )
    )

    try:
        assert await selected_environment.ensure(controls)
        await _attach_extension(
            executable,
            selected_environment.infobase_path,
            tmp_path / "extension-setup-evidence",
            controls,
        )
        selected = SelectedInfobase(
            "Runner selected DEV with extension",
            InfobasePurpose.DEV_TEST,
            InfobaseTransport.FILE,
            file_path=selected_environment.infobase_path,
        )

        prepared = await intake.prepare(
            selected,
            InfobaseCredentials(),
            controls,
        )

        assert [item.name for item in prepared.extensions] == [EXTENSION_NAME]
        assert prepared.extensions[0].active is True
        assert prepared.extensions[0].safe_mode is True
    finally:
        if intake.settings.capture_root.exists():
            intake.cleanup()
        if selected_environment.settings.run_root.exists():
            selected_environment.cleanup()
