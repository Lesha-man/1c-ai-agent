from __future__ import annotations

from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment
from integrations.infobase_intake import InfobaseCredentials
from integrations.infobase_runtime import (
    local_runtime_config_from_runtime_input,
    prepare_infobase_runtime_input,
    reopen_infobase_runtime_input,
)
from tests.test_disposable_onec import _Runner as _DisposableRunner
from tests.test_disposable_onec import _settings as _disposable_settings
from tests.test_disposable_onec import _Updater
from tests.test_infobase_runtime import (
    _capture,
    _CaptureStore,
    _matching_build,
    _selected,
    _settings,
    _template,
)
from tools.onec import OperationControls


@pytest.mark.asyncio
async def test_runtime_resume_preserves_mutable_workspace_and_immutable_capture(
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
    immutable_before = (capture.base_source_root / "Configuration.xml").read_text(encoding="utf-8")
    workspace_file = prepared.workspace_root / "Configuration.xml"
    workspace_file.write_text("<MetaDataObject edited='true'/>", encoding="utf-8")

    reopened = await reopen_infobase_runtime_input(
        store,
        controls,
        platform_build_resolver=_matching_build,
    )
    config = await local_runtime_config_from_runtime_input(
        template,
        reopened,
        controls,
        platform_build_resolver=_matching_build,
    )

    assert reopened.workspace_root == prepared.workspace_root
    assert workspace_file.read_text(encoding="utf-8") == "<MetaDataObject edited='true'/>"
    assert (capture.base_source_root / "Configuration.xml").read_text(
        encoding="utf-8"
    ) == immutable_before
    assert config.workspace_root == prepared.workspace_root
    assert config.workspace_root != capture.base_source_root


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stale_ready",
    [
        "onec-ai-disposable-test-ready-v1\n",
        "onec-ai-disposable-test-ready-v2:" + ("0" * 64) + "\n",
    ],
)
async def test_pre_checkconfig_ready_markers_force_fresh_rebuild(
    tmp_path: Path,
    stale_ready: str,
) -> None:
    runner = _DisposableRunner()
    verifier = _Updater()
    environment = DisposableOneCEnvironment(
        _disposable_settings(tmp_path),
        runner=runner,
        cli_factory=lambda _settings: verifier,
    )
    controls = OperationControls(timeout_seconds=30)
    assert await environment.ensure(controls) is True
    first_request_count = len(runner.requests)
    (environment.settings.run_root / ".onec-ai-ready").write_text(stale_ready, encoding="ascii")

    rebuilt = await environment.ensure(controls)

    assert rebuilt is True
    assert len(runner.requests) == first_request_count + 2
    assert (
        (environment.settings.run_root / ".onec-ai-ready")
        .read_text(encoding="ascii")
        .startswith("onec-ai-disposable-test-ready-v3:")
    )
