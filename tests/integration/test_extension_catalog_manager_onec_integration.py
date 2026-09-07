from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from agent.change_policy import MutationTarget
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.onec import OperationControls, OperationScope, OperationStatus, SourcePath
from tools.workspace import WorkspacePath

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
MANAGER_PROBE_FIXTURE = ROOT / "fixtures" / "onec" / "ExtensionCatalogManagerProbe"
EXTENSION_NAME = "OneCAITestExtension"
MANAGER_MODULE = SourcePath("Catalogs/GoldenItem/Ext/ManagerModule.bsl")
_BEHAVIOR_TOKEN = "ONEC_AI_MANAGER_E2E"
_BASELINE_TOKEN = "manager-baseline"
_EXTENSION_FIXTURE_TOKEN = "manager-extension-fixture"


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("catalog manager extension probe requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _prepare_base_probe(base_source: Path, sentinel: Path) -> None:
    manager = base_source / MANAGER_MODULE.value
    manager.parent.mkdir(parents=True, exist_ok=True)
    manager.write_text(
        "Функция МаркерРасширения() Экспорт\n"
        f'\tВозврат "{_BASELINE_TOKEN}";\n'
        "КонецФункции\n",
        encoding="utf-8",
    )

    common_metadata = base_source / "CommonModules" / "М.xml"
    metadata = common_metadata.read_text(encoding="utf-8")
    marker = "<ServerCall>false</ServerCall>"
    assert metadata.count(marker) == 1
    common_metadata.write_text(
        metadata.replace(marker, "<ServerCall>true</ServerCall>", 1),
        encoding="utf-8",
    )
    (base_source / "CommonModules" / "М" / "Ext" / "Module.bsl").write_text(
        "Функция ВызватьМаркерМенеджера() Экспорт\n"
        "\tВозврат Справочники.GoldenItem.МаркерРасширения();\n"
        "КонецФункции\n",
        encoding="utf-8",
    )

    escaped = str(sentinel).replace('"', '""')
    ext = base_source / "Ext"
    ext.mkdir()
    (ext / "ManagedApplicationModule.bsl").write_text(
        f"""Процедура ПередНачаломРаботыСистемы(Отказ)
\tЕсли ПараметрЗапуска = \"{_BEHAVIOR_TOKEN}\" Тогда
\t\tПопытка
\t\t\tРезультат = М.ВызватьМаркерМенеджера();
\t\tИсключение
\t\t\tРезультат = \"unexpected-manager-error: \" + ОписаниеОшибки();
\t\tКонецПопытки;
\t\tЗапись = Новый ЗаписьТекста(\"{escaped}\", КодировкаТекста.UTF8);
\t\tЗапись.ЗаписатьСтроку(Результат);
\t\tЗапись.Закрыть();
\t\tОтказ = Истина;
\tКонецЕсли;
КонецПроцедуры
""",
        encoding="utf-8",
    )


def _prepare_extension_probe(extension_source: Path) -> None:
    shutil.copy2(
        MANAGER_PROBE_FIXTURE / "Configuration.xml",
        extension_source / "Configuration.xml",
    )
    shutil.copytree(
        MANAGER_PROBE_FIXTURE / "Catalogs",
        extension_source / "Catalogs",
        dirs_exist_ok=True,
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


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_catalog_manager_extension_interception_probe(tmp_path: Path) -> None:
    executable = _require_windows_onec()
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    sentinel = tmp_path / "catalog-manager-behavior.txt"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)
    _prepare_base_probe(base_source, sentinel)
    _prepare_extension_probe(extension_source)

    base_manager = base_source / MANAGER_MODULE.value
    base_manager_bytes = base_manager.read_bytes()
    base_before = _tree_digest(base_source)
    workspace = ExtensionScopedRuntimeWorkspace(
        base_source,
        extension_source,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    baseline = workspace.create_task_baseline()
    workspace.bind_target(MutationTarget.EXTENSION)
    path = WorkspacePath(MANAGER_MODULE.value)
    original = workspace.read_bytes(path)
    disabled = f'Возврат "{_EXTENSION_FIXTURE_TOKEN}";'.encode()
    authored = f'Возврат "{_BEHAVIOR_TOKEN}";'.encode()
    assert disabled in original
    workspace.write_bytes(path, original.replace(disabled, authored, 1))
    diff = workspace.diff(baseline)
    assert [item.path.value for item in diff.stats] == [f"extension/{MANAGER_MODULE.value}"]
    assert workspace.read_logical_bytes(path) == base_manager_bytes
    assert _tree_digest(base_source) == base_before

    controls = OperationControls(timeout_seconds=180)
    control_environment = _environment(executable, base_source, tmp_path, "manager-control")
    try:
        assert await control_environment.ensure(controls)
        control = await _run_enterprise_probe(
            executable,
            control_environment.infobase_path,
            timeout_seconds=30.0,
        )
        assert control.started
        assert not control.timed_out
        assert not control.cancelled
        assert control.termination_confirmed
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _BASELINE_TOKEN
    finally:
        if control_environment.settings.run_root.exists():
            control_environment.cleanup()
    sentinel.unlink()

    environment = _environment(executable, base_source, tmp_path, "manager-effective")
    try:
        assert await environment.ensure(controls)
        adapter = OneCExtensionAdapter(
            OneCExtensionSettings(
                environment.infobase_path,
                workspace.extension_root,
                EXTENSION_NAME,
                tmp_path / "evidence" / "catalog-manager-extension",
                executable,
                disposable_test_infobase=True,
            )
        )
        loaded = await adapter.load_changes((MANAGER_MODULE,), OperationScope.full(), controls)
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

        dump_root = tmp_path / "dumped-manager-extension"
        result_path = tmp_path / "catalog-manager-dump.result"
        log_path = tmp_path / "catalog-manager-dump.log"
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
        dumped_module = dump_root / MANAGER_MODULE.value
        dumped = dumped_module.read_text(encoding="utf-8-sig")
        assert '&Вместо("МаркерРасширения")' in dumped
        assert f'Возврат "{_BEHAVIOR_TOKEN}";' in dumped
        assert _tree_digest(base_source) == base_before
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()
        workspace.cleanup()

    assert not environment.settings.run_root.exists()
    assert not control_environment.settings.run_root.exists()
    assert not workspace.state_root.exists()
