from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.effective_configuration import ExistingExtensionInput, source_tree_fingerprint
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from tools.onec import OperationControls

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"
_PROBE_TOKEN = "ONEC_AI_PREEXISTING_EXTENSION_E2E"
_BASELINE_TOKEN = "baseline"
_EXTENSION_TOKEN = "extension"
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
