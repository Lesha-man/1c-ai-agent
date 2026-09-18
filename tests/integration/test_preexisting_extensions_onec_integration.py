from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from integrations.cc_1c_skills.bootstrap import materialize as materialize_cc_1c_skills
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.effective_configuration import ExistingExtensionInput, source_tree_fingerprint
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from integrations.scoped_workspace import copy_extension_source
from tests.integration.test_extension_metadata_onec_integration import (
    _initialize_extension,
    _require_powershell,
)
from tools.onec import OperationControls, OperationStatus

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"
_PROBE_TOKEN = "ONEC_AI_PREEXISTING_EXTENSION_E2E"
_BASELINE_TOKEN = "baseline"
_EXTENSION_TOKEN = "extension"
_SELECTED_CLONE_TOKEN = "selected-clone"
_PASSIVE_EXTENSION_NAME = "Issue95MetadataExtension"
_CLIENT_MODULE_FALSE = "<ClientManagedApplication>false</ClientManagedApplication>"
_CLIENT_MODULE_TRUE = "<ClientManagedApplication>true</ClientManagedApplication>"


def _startup_probe(sentinel: Path) -> str:
    path = str(sentinel).replace('"', '""')
    return f"""Процедура ПередНачаломРаботыСистемы(Отказ)
	Если ПараметрЗапуска = "{_PROBE_TOKEN}" Тогда
		Результат = М.ЗначениеФикстуры();
		Запись = Новый ЗаписьТекста("{path}", КодировкаТекста.UTF8);
		Запись.ЗаписатьСтроку(Результат);
		Запись.Закрыть();
		Отказ = Истина;
	КонецЕсли;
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
        pytest.skip("pre-existing extension 1C integration requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


async def _run_probe(executable: Path, infobase: Path) -> ProcessOutcome:
    return await AsyncOwnedProcessRunner().run(
        ProcessRequest(
            executable,
            (
                "ENTERPRISE",
                "/F",
                str(infobase),
                "/C",
                _PROBE_TOKEN,
                "/DisableStartupDialogs",
                "/DisableStartupMessages",
            ),
        ),
        OperationControls(timeout_seconds=30),
    )


def _environment(
    executable: Path,
    base_source: Path,
    tmp_path: Path,
    name: str,
    *,
    extensions: tuple[ExistingExtensionInput, ...] = (),
) -> DisposableOneCEnvironment:
    return DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            base_source,
            tmp_path / f"{name}-test",
            tmp_path / "evidence" / name,
            extensions,
        )
    )


def _assert_completed_probe(outcome: ProcessOutcome) -> None:
    assert outcome.started
    assert not outcome.timed_out
    assert not outcome.cancelled
    assert outcome.termination_confirmed


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_preexisting_extension_changes_effective_behavior_and_survives_recreate(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    sentinel = tmp_path / "effective-behavior.txt"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)
    _enable_client_common_module(base_source)
    _enable_client_common_module(extension_source)
    base_ext = base_source / "Ext"
    base_ext.mkdir()
    (base_ext / "ManagedApplicationModule.bsl").write_text(
        _startup_probe(sentinel),
        encoding="utf-8",
    )

    extension = ExistingExtensionInput(
        EXTENSION_NAME,
        extension_source,
        "fixture:preexisting-extension",
        "revision:preexisting-extension-v1",
    )
    immutable_fingerprint = extension.source_fingerprint
    assert immutable_fingerprint is not None
    controls = OperationControls(timeout_seconds=180)

    base_environment = _environment(executable, base_source, tmp_path, "base-only")
    try:
        assert await base_environment.ensure(controls)
        _assert_completed_probe(await _run_probe(executable, base_environment.infobase_path))
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _BASELINE_TOKEN
    finally:
        if base_environment.settings.run_root.exists():
            base_environment.cleanup()
    assert not base_environment.settings.run_root.exists()
    sentinel.unlink()

    effective_environment = _environment(
        executable,
        base_source,
        tmp_path,
        "effective",
        extensions=(extension,),
    )
    try:
        assert await effective_environment.ensure(controls)
        _assert_completed_probe(await _run_probe(executable, effective_environment.infobase_path))
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _EXTENSION_TOKEN
        assert source_tree_fingerprint(extension_source) == immutable_fingerprint

        sentinel.unlink()
        assert await effective_environment.recreate(controls)
        _assert_completed_probe(await _run_probe(executable, effective_environment.infobase_path))
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _EXTENSION_TOKEN
        assert source_tree_fingerprint(extension_source) == immutable_fingerprint
    finally:
        if effective_environment.settings.run_root.exists():
            effective_environment.cleanup()

    assert not effective_environment.settings.run_root.exists()


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_selected_preexisting_extension_clone_replaces_only_selected_effective_layer(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    powershell = _require_powershell()
    base_source = tmp_path / "selected-base-source"
    selected_source = tmp_path / "selected-original-source"
    selected_clone = tmp_path / "selected-task-clone"
    passive_source = tmp_path / "passive-existing-source"
    skills_root = tmp_path / "cc-1c-skills"
    sentinel = tmp_path / "selected-effective-behavior.txt"

    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, selected_source)
    _enable_client_common_module(base_source)
    _enable_client_common_module(selected_source)
    base_ext = base_source / "Ext"
    base_ext.mkdir()
    (base_ext / "ManagedApplicationModule.bsl").write_text(
        _startup_probe(sentinel),
        encoding="utf-8",
    )

    materialized_skills = materialize_cc_1c_skills(skills_root)
    _initialize_extension(
        materialized_skills,
        powershell,
        base_source,
        passive_source,
        tmp_path,
    )
    selected = ExistingExtensionInput(
        EXTENSION_NAME,
        selected_source,
        "fixture:selected-existing-extension",
        "revision:selected-existing-v1",
    )
    passive = ExistingExtensionInput(
        _PASSIVE_EXTENSION_NAME,
        passive_source,
        "fixture:passive-existing-extension",
        "revision:passive-existing-v1",
    )
    selected_fingerprint = selected.source_fingerprint
    passive_fingerprint = passive.source_fingerprint
    assert selected_fingerprint is not None
    assert passive_fingerprint is not None

    copy_extension_source(selected_source, selected_clone)
    selected_module = selected_clone / "CommonModules" / "М" / "Ext" / "Module.bsl"
    module_text = selected_module.read_text(encoding="utf-8")
    assert f'Возврат "{_EXTENSION_TOKEN}";' in module_text
    selected_module.write_text(
        module_text.replace(
            f'Возврат "{_EXTENSION_TOKEN}";',
            f'Возврат "{_SELECTED_CLONE_TOKEN}";',
            1,
        ),
        encoding="utf-8",
    )
    clone_fingerprint = source_tree_fingerprint(selected_clone)
    assert clone_fingerprint != selected_fingerprint

    controls = OperationControls(timeout_seconds=180)
    environment = _environment(
        executable,
        base_source,
        tmp_path,
        "selected-existing-effective",
        extensions=(selected, passive),
    )
    adapter = OneCExtensionAdapter(
        OneCExtensionSettings(
            environment.infobase_path,
            selected_clone,
            EXTENSION_NAME,
            tmp_path / "evidence" / "selected-clone",
            executable,
            disposable_test_infobase=True,
        )
    )

    async def apply_selected_clone() -> None:
        loaded = await adapter.reload_source(controls)
        assert loaded.status is OperationStatus.SUCCEEDED
        checked = await adapter.check_configuration(controls)
        assert checked.status is OperationStatus.SUCCEEDED
        updated = await adapter.update_database(controls)
        assert updated.status is OperationStatus.SUCCEEDED
        verified = await adapter.check_configuration(controls)
        assert verified.status is OperationStatus.SUCCEEDED

    try:
        assert await environment.ensure(controls)
        _assert_completed_probe(await _run_probe(executable, environment.infobase_path))
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _EXTENSION_TOKEN

        sentinel.unlink()
        await apply_selected_clone()
        _assert_completed_probe(await _run_probe(executable, environment.infobase_path))
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _SELECTED_CLONE_TOKEN

        sentinel.unlink()
        assert await environment.recreate(controls)
        await apply_selected_clone()
        _assert_completed_probe(await _run_probe(executable, environment.infobase_path))
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _SELECTED_CLONE_TOKEN

        assert source_tree_fingerprint(selected_source) == selected_fingerprint
        assert source_tree_fingerprint(passive_source) == passive_fingerprint
        assert source_tree_fingerprint(selected_clone) == clone_fingerprint
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()

    assert not environment.settings.run_root.exists()
    assert source_tree_fingerprint(selected_source) == selected_fingerprint
    assert source_tree_fingerprint(passive_source) == passive_fingerprint
