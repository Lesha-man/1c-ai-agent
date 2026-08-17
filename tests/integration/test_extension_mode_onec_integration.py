from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.onec import OperationControls, OperationScope, OperationStatus, SourcePath

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("extension-mode 1C integration requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_extension_source_loads_into_fresh_test_without_mutating_base_source(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)
    base_before = _tree_digest(base_source)
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            base_source,
            tmp_path / "owned-test",
            tmp_path / "evidence" / "bootstrap",
        )
    )
    controls = OperationControls(timeout_seconds=180)

    try:
        created = await environment.ensure(controls)
        assert created
        adapter = OneCExtensionAdapter(
            OneCExtensionSettings(
                environment.infobase_path,
                extension_source,
                EXTENSION_NAME,
                tmp_path / "evidence" / "extension",
                executable,
                disposable_test_infobase=True,
            )
        )
        loaded = await adapter.load_changes(
            (SourcePath("Configuration.xml"),),
            OperationScope.full(),
            controls,
        )
        assert loaded.status is OperationStatus.SUCCEEDED
        checked = await adapter.check_configuration(controls)
        assert checked.status is OperationStatus.SUCCEEDED
        updated = await adapter.update_database(controls)
        assert updated.status is OperationStatus.SUCCEEDED

        dump_root = tmp_path / "dumped-extension"
        result_path = tmp_path / "extension-dump.result"
        log_path = tmp_path / "extension-dump.log"
        outcome = await AsyncOwnedProcessRunner().run(
            ProcessRequest(
                executable,
                (
                    "DESIGNER",
                    "/F",
                    str(environment.infobase_path),
                    "/DumpConfigToFiles",
                    str(dump_root),
                    "-Extension",
                    EXTENSION_NAME,
                    "-Format",
                    "Hierarchical",
                    "/Out",
                    str(log_path),
                    "/DumpResult",
                    str(result_path),
                    "/DisableStartupDialogs",
                ),
            ),
            controls,
        )
        assert outcome.exit_code == 0
        assert result_path.read_text(encoding="utf-8-sig").strip() == "0"
        dumped_module = dump_root / "CommonModules" / "М" / "Ext" / "Module.bsl"
        assert "OneCAITest_ЗначениеФикстуры" in dumped_module.read_text(encoding="utf-8-sig")
        assert _tree_digest(base_source) == base_before
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()

    assert not environment.settings.run_root.exists()
