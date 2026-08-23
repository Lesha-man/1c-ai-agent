from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from agent.change_policy import MutationTarget
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tools.onec import OperationControls, OperationScope, OperationStatus, SourcePath
from tools.workspace import WorkspacePath

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"
MODULE = SourcePath("Ext/ManagedApplicationModule.bsl")
_BEHAVIOR_TOKEN = "ONEC_AI_EXTENSION_E2E"
_DISABLED_TOKEN = "ONEC_AI_EXTENSION_DISABLED"
_BASE_BEHAVIOR_PROBE = f"""Процедура ПередНачаломРаботыСистемы(Отказ)
\tЕсли ПараметрЗапуска = \"{_BEHAVIOR_TOKEN}\" Тогда
\t\t// Control path deliberately leaves the client open.
\t\tВозврат;
\tКонецЕсли;
КонецПроцедуры
"""


def _extension_behavior_probe(sentinel: Path) -> str:
    path = str(sentinel).replace('"', '""')
    return f"""&Вместо(\"ПередНачаломРаботыСистемы\")
Процедура OneCAITest_ПередНачаломРаботыСистемы(Отказ)
\tЕсли ПараметрЗапуска = \"{_DISABLED_TOKEN}\" Тогда
\t\tЗапись = Новый ЗаписьТекста(\"{path}\", КодировкаТекста.UTF8);
\t\tЗапись.ЗаписатьСтроку(\"{_BEHAVIOR_TOKEN}\");
\t\tЗапись.Закрыть();
\t\tЗавершитьРаботуСистемы();
\t\tВозврат;
\tКонецЕсли;
\tПродолжитьВызов(Отказ);
КонецПроцедуры
"""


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


async def _run_enterprise_probe(
    executable: Path,
    infobase: Path,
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
                "/C",
                _BEHAVIOR_TOKEN,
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
async def test_extension_edit_executes_effective_behavior_without_mutating_base_source(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    sentinel = tmp_path / "extension-behavior.txt"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)

    # Root modules are external properties under Ext/ in a hierarchical source dump. The base
    # handler intentionally leaves the client open for the probe token. The extension template
    # initially listens for a different token; the authored edit changes only that condition.
    # A run-owned sentinel proves the exact extension behavior executed even if the 1C client
    # delays its own shutdown and the owned process runner must terminate it at the test bound.
    base_ext = base_source / "Ext"
    extension_ext = extension_source / "Ext"
    base_ext.mkdir()
    extension_ext.mkdir()
    (base_ext / "ManagedApplicationModule.bsl").write_text(
        _BASE_BEHAVIOR_PROBE,
        encoding="utf-8",
    )
    (extension_ext / "ManagedApplicationModule.bsl").write_text(
        _extension_behavior_probe(sentinel),
        encoding="utf-8",
    )

    base_before = _tree_digest(base_source)
    workspace = ScopedRuntimeWorkspace(
        base_source,
        extension_source,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    baseline = workspace.create_task_baseline()
    workspace.bind_policy("1" * 64, MutationTarget.EXTENSION)
    original = workspace.read_bytes(WorkspacePath(MODULE.value))
    assert _DISABLED_TOKEN.encode("utf-8") in original
    authored = original.replace(
        _DISABLED_TOKEN.encode("utf-8"),
        _BEHAVIOR_TOKEN.encode("utf-8"),
        1,
    )
    workspace.write_bytes(WorkspacePath(MODULE.value), authored)
    diff = workspace.diff(baseline)
    assert [item.path.value for item in diff.stats] == [f"extension/{MODULE.value}"]
    assert all(not item.path.value.startswith("base_configuration/") for item in diff.stats)

    controls = OperationControls(timeout_seconds=180)

    # The negative control intentionally force-terminates a non-exiting Enterprise client. Keep it
    # on a separate disposable TEST so any transient session/lock/cache state from that kill cannot
    # affect the authoritative extension behavior probe below.
    control_environment = _environment(executable, base_source, tmp_path, "control")
    try:
        control_created = await control_environment.ensure(controls)
        assert control_created
        control = await _run_enterprise_probe(
            executable,
            control_environment.infobase_path,
            timeout_seconds=8.0,
        )
        assert control.started
        assert control.timed_out
        assert not control.cancelled
        assert control.termination_confirmed
        assert not sentinel.exists()
    finally:
        if control_environment.settings.run_root.exists():
            control_environment.cleanup()
    assert not control_environment.settings.run_root.exists()

    environment = _environment(executable, base_source, tmp_path, "effective")
    try:
        created = await environment.ensure(controls)
        assert created

        adapter = OneCExtensionAdapter(
            OneCExtensionSettings(
                environment.infobase_path,
                workspace.extension_root,
                EXTENSION_NAME,
                tmp_path / "evidence" / "extension",
                executable,
                disposable_test_infobase=True,
            )
        )
        loaded = await adapter.load_changes((MODULE,), OperationScope.full(), controls)
        assert loaded.status is OperationStatus.SUCCEEDED
        checked = await adapter.check_configuration(controls)
        assert checked.status is OperationStatus.SUCCEEDED
        updated = await adapter.update_database(controls)
        assert updated.status is OperationStatus.SUCCEEDED

        effective = await _run_enterprise_probe(
            executable,
            environment.infobase_path,
            timeout_seconds=30.0,
        )
        assert effective.started
        assert not effective.cancelled
        assert effective.termination_confirmed
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _BEHAVIOR_TOKEN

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
        dumped_module = dump_root / "Ext" / "ManagedApplicationModule.bsl"
        dumped = dumped_module.read_text(encoding="utf-8-sig")
        assert 'Вместо("ПередНачаломРаботыСистемы")' in dumped
        assert f'ПараметрЗапуска = "{_BEHAVIOR_TOKEN}"' in dumped
        assert "ЗаписьТекста" in dumped
        assert "ЗавершитьРаботуСистемы();" in dumped
        assert _tree_digest(base_source) == base_before
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()
        workspace.cleanup()

    assert not environment.settings.run_root.exists()
    assert not workspace.state_root.exists()
