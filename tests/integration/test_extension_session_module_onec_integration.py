from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.onec import OperationControls, OperationScope, OperationStatus, SourcePath

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"
SESSION_MODULE = SourcePath("Ext/SessionModule.bsl")
_MARKER = "ONEC_AI_SESSION_EXTENSION_EXECUTED"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("session-module extension integration requires the configured Windows runner")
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


def _session_module_source() -> str:
    return f'''Процедура ПриНачалеСеанса()\n\tВызватьИсключение "{_MARKER}";\nКонецПроцедуры\n'''


async def _run_enterprise_probe(
    executable: Path,
    infobase: Path,
    log_path: Path,
    *,
    timeout_seconds: float,
) -> ProcessOutcome:
    return await AsyncOwnedProcessRunner().run(
        ProcessRequest(
            executable,
            (
                "ENTERPRISE",
                "/F",
                str(infobase),
                "/Out",
                str(log_path),
                "/DisableStartupDialogs",
                "/DisableStartupMessages",
            ),
        ),
        OperationControls(timeout_seconds=timeout_seconds),
    )


def _environment(
    executable: Path,
    base_source: Path,
    tmp_path: Path,
    name: str,
) -> DisposableOneCEnvironment:
    return DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            base_source,
            tmp_path / f"{name}-test",
            tmp_path / "evidence" / name / "bootstrap",
        )
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_session_module_extension_executes_on_enterprise_startup_without_base_mutation(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)

    base_ext = base_source / "Ext"
    extension_ext = extension_source / "Ext"
    base_ext.mkdir()
    extension_ext.mkdir()
    (base_ext / "SessionModule.bsl").write_text("// repository-owned baseline\n", encoding="utf-8")
    (extension_ext / "SessionModule.bsl").write_text(_session_module_source(), encoding="utf-8")
    base_before = _tree_digest(base_source)

    controls = OperationControls(timeout_seconds=180)

    control_environment = _environment(executable, base_source, tmp_path, "session-control")
    control_log = tmp_path / "session-control.log"
    try:
        assert await control_environment.ensure(controls)
        control = await _run_enterprise_probe(
            executable,
            control_environment.infobase_path,
            control_log,
            timeout_seconds=8.0,
        )
        assert control.started
        assert control.timed_out
        assert not control.cancelled
        assert control.termination_confirmed
        control_text = control_log.read_text(encoding="utf-8-sig") if control_log.exists() else ""
        assert _MARKER not in control_text
    finally:
        if control_environment.settings.run_root.exists():
            control_environment.cleanup()
    assert not control_environment.settings.run_root.exists()

    environment = _environment(executable, base_source, tmp_path, "session-effective")
    effective_log = tmp_path / "session-effective.log"
    try:
        assert await environment.ensure(controls)
        adapter = OneCExtensionAdapter(
            OneCExtensionSettings(
                environment.infobase_path,
                extension_source,
                EXTENSION_NAME,
                tmp_path / "evidence" / "session-extension",
                executable,
                disposable_test_infobase=True,
            )
        )
        loaded = await adapter.load_changes((SESSION_MODULE,), OperationScope.full(), controls)
        assert loaded.status is OperationStatus.SUCCEEDED
        checked = await adapter.check_configuration(controls)
        assert checked.status is OperationStatus.SUCCEEDED
        updated = await adapter.update_database(controls)
        assert updated.status is OperationStatus.SUCCEEDED

        effective = await _run_enterprise_probe(
            executable,
            environment.infobase_path,
            effective_log,
            timeout_seconds=30.0,
        )
        assert effective.started
        assert not effective.cancelled
        assert effective.termination_confirmed
        effective_text = (
            effective_log.read_text(encoding="utf-8-sig") if effective_log.exists() else ""
        )
        assert _MARKER in effective_text

        dump_root = tmp_path / "dumped-session-extension"
        result_path = tmp_path / "session-extension-dump.result"
        log_path = tmp_path / "session-extension-dump.log"
        dumped = await AsyncOwnedProcessRunner().run(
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
        assert dumped.exit_code == 0
        assert result_path.read_text(encoding="utf-8-sig").strip() == "0"
        dumped_session = dump_root / "Ext" / "SessionModule.bsl"
        assert _MARKER in dumped_session.read_text(encoding="utf-8-sig")
        assert _tree_digest(base_source) == base_before
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()

    assert not environment.settings.run_root.exists()
