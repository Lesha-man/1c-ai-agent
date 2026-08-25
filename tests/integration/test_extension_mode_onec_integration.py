from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from agent.change_policy import MutationTarget
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.extension_module_policy import ExtensionModuleClass, assess_extension_module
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
MODULE = SourcePath("CommonModules/М/Ext/Module.bsl")
_BEHAVIOR_TOKEN = "ONEC_AI_EXTENSION_E2E"
_BASELINE_TOKEN = "baseline"
_EXTENSION_FIXTURE_TOKEN = "extension"
_CLIENT_MODULE_FALSE = "<ClientManagedApplication>false</ClientManagedApplication>"
_CLIENT_MODULE_TRUE = "<ClientManagedApplication>true</ClientManagedApplication>"


def _base_behavior_probe(sentinel: Path) -> str:
    path = str(sentinel).replace('"', '""')
    return f"""Процедура ПередНачаломРаботыСистемы(Отказ)
\tЕсли ПараметрЗапуска = \"{_BEHAVIOR_TOKEN}\" Тогда
\t\tРезультат = М.ЗначениеФикстуры();
\t\tЗапись = Новый ЗаписьТекста(\"{path}\", КодировкаТекста.UTF8);
\t\tЗапись.ЗаписатьСтроку(Результат);
\t\tЗапись.Закрыть();
\t\tЕсли Результат = \"{_BEHAVIOR_TOKEN}\" Тогда
\t\t\tОтказ = Истина;
\t\tКонецЕсли;
\t\tВозврат;
\tКонецЕсли;
КонецПроцедуры
"""


def _enable_client_common_module(source_root: Path) -> None:
    metadata = source_root / "CommonModules" / "М.xml"
    text = metadata.read_text(encoding="utf-8")
    if text.count(_CLIENT_MODULE_FALSE) != 1:
        raise AssertionError("fixture common module client flag changed unexpectedly")
    metadata.write_text(
        text.replace(_CLIENT_MODULE_FALSE, _CLIENT_MODULE_TRUE, 1),
        encoding="utf-8",
    )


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

    # Reuse the fixture's real common-module interception as the runtime oracle. Make that adopted
    # module client-visible in both temporary copies before the task baseline is captured, then let
    # the base startup handler persist the value that Enterprise actually resolves at runtime.
    _enable_client_common_module(base_source)
    _enable_client_common_module(extension_source)
    base_ext = base_source / "Ext"
    base_ext.mkdir()
    (base_ext / "ManagedApplicationModule.bsl").write_text(
        _base_behavior_probe(sentinel),
        encoding="utf-8",
    )
    assessment = assess_extension_module(base_source, extension_source, MODULE)
    assert assessment.supported
    assert assessment.binding is not None
    assert assessment.binding.module_class is ExtensionModuleClass.COMMON_MODULE

    base_before = _tree_digest(base_source)
    workspace = ScopedRuntimeWorkspace(
        base_source,
        extension_source,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    baseline = workspace.create_task_baseline()
    workspace.bind_policy(assessment.binding.identity_sha256, MutationTarget.EXTENSION)
    original = workspace.read_bytes(WorkspacePath(MODULE.value))
    disabled = f'Возврат "{_EXTENSION_FIXTURE_TOKEN}";'.encode()
    authored_token = f'Возврат "{_BEHAVIOR_TOKEN}";'.encode()
    assert disabled in original
    authored = original.replace(disabled, authored_token, 1)
    workspace.write_bytes(WorkspacePath(MODULE.value), authored)
    diff = workspace.diff(baseline)
    assert [item.path.value for item in diff.stats] == [f"extension/{MODULE.value}"]
    assert all(not item.path.value.startswith("base_configuration/") for item in diff.stats)

    controls = OperationControls(timeout_seconds=180)

    # The negative control deliberately leaves the base-only Enterprise client open. Keep it on a
    # separate disposable TEST so force-termination cannot contaminate the authoritative probe.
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
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _BASELINE_TOKEN
    finally:
        if control_environment.settings.run_root.exists():
            control_environment.cleanup()
    assert not control_environment.settings.run_root.exists()
    sentinel.unlink()
    assert not sentinel.exists()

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
        assert not effective.timed_out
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
        dumped_module = dump_root / "CommonModules" / "М" / "Ext" / "Module.bsl"
        dumped = dumped_module.read_text(encoding="utf-8-sig")
        assert '&Вместо("ЗначениеФикстуры")' in dumped
        assert f'Возврат "{_BEHAVIOR_TOKEN}";' in dumped
        assert _tree_digest(base_source) == base_before
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()
        workspace.cleanup()

    assert not environment.settings.run_root.exists()
    assert not workspace.state_root.exists()
