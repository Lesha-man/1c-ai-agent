from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import cast

import pytest

from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import ChangeMode, MutationTarget
from agent.planner import Plan
from agent.state import TaskState
from integrations.change_mode import ChangeTargetStore, PolicyAwareInitialAuthor
from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.extension_module_policy import ExtensionModuleClass
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from integrations.onec_cli import resolve_onec_executable
from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tests.realistic.extension_module_task import (
    CATALOG_EXTENSION_SOURCE,
    build_catalog_object_extension_plan,
    catalog_object_extension_task,
)
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import OperationControls, OperationScope, OperationStatus
from tools.workspace import WorkspacePath, WorkspaceSnapshot

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"
_BEHAVIOR_TOKEN = "ONEC_AI_CATALOG_E2E"
_BASELINE_TOKEN = "catalog-baseline"
_NOW = "2026-09-08T00:00:00Z"


class _NoopAuthor:
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        del state, plan, controls
        return InitialAuthoringResult(InitialAuthoringDecision.SUCCEEDED, (), "pre-model task")


class _CheckpointStore:
    def __init__(self) -> None:
        self.snapshots: list[WorkspaceSnapshot] = []

    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> object:
        assert updated_at == state.updated_at
        self.snapshots.append(checkpoint)
        return object()


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("catalog extension 1C integration requires the configured Windows runner")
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


def _base_object_module() -> str:
    return "// Base ObjectModule intentionally has no ПередЗаписью handler.\n"


def _base_behavior_probe(sentinel: Path) -> str:
    path = str(sentinel).replace('"', '""')
    return f"""Процедура ПередНачаломРаботыСистемы(Отказ)
\tЕсли ПараметрЗапуска = \"{_BEHAVIOR_TOKEN}\" Тогда
\t\tРезультат = \"{_BASELINE_TOKEN}\";
\t\tПопытка
\t\t\tЭлемент = Справочники.GoldenItem.СоздатьЭлемент();
\t\t\tЭлемент.Наименование = \"{_BASELINE_TOKEN}\";
\t\t\tЭлемент.Записать();
\t\tИсключение
\t\t\tЕсли СтрНайти(ОписаниеОшибки(), \"{_BEHAVIOR_TOKEN}\") > 0 Тогда
\t\t\t\tРезультат = \"{_BEHAVIOR_TOKEN}\";
\t\t\tИначе
\t\t\t\tРезультат = \"unexpected-catalog-error\";
\t\t\tКонецЕсли;
\t\tКонецПопытки;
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
async def test_realistic_catalog_object_extension_task_executes_without_mutating_base_source(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    task = catalog_object_extension_task()
    state, plan = build_catalog_object_extension_plan(task, now=_NOW)
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    sentinel = tmp_path / "catalog-extension-behavior.txt"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)

    base_object_module = base_source / "Catalogs" / "GoldenItem" / "Ext" / "ObjectModule.bsl"
    base_object_module.write_text(_base_object_module(), encoding="utf-8")
    base_object_bytes = base_object_module.read_bytes()
    base_ext = base_source / "Ext"
    base_ext.mkdir()
    (base_ext / "ManagedApplicationModule.bsl").write_text(
        _base_behavior_probe(sentinel),
        encoding="utf-8",
    )

    base_before = _tree_digest(base_source)
    workspace = ExtensionScopedRuntimeWorkspace(
        base_source,
        extension_source,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    baseline = workspace.create_task_baseline()
    task_dir = tmp_path / "change-policy"
    task_dir.mkdir()
    target_store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    policy_author = PolicyAwareInitialAuthor(
        _NoopAuthor(),
        workspace,
        target_store,
        checkpoints,
        mode=ChangeMode.EXTENSION_ONLY,
        allow_direct_fallback=False,
    )
    policy_result = await policy_author.author(state, plan)
    assert policy_result.decision is InitialAuthoringDecision.SUCCEEDED
    record = target_store.load()
    assert record is not None
    assert record.mutation_target is MutationTarget.EXTENSION
    assert len(record.extension_bindings) == 1
    assert record.extension_bindings[0].module_class is ExtensionModuleClass.CATALOG_OBJECT
    assert record.extension_bindings[0].logical_source == CATALOG_EXTENSION_SOURCE
    assert workspace.mutation_target is MutationTarget.EXTENSION
    assert len(checkpoints.snapshots) == 1

    path = WorkspacePath(CATALOG_EXTENSION_SOURCE.value)
    original = workspace.read_bytes(path)
    mutation = cast(dict[str, str], task["mutation"])
    before = mutation["before"].encode("utf-8")
    after = mutation["after"].encode("utf-8")
    assert original.count(before) == 1
    workspace.write_bytes(path, original.replace(before, after, 1))
    diff = workspace.diff(baseline)
    assert [item.path.value for item in diff.stats] == [
        f"extension/{CATALOG_EXTENSION_SOURCE.value}"
    ]
    assert workspace.read_logical_bytes(path) == base_object_bytes
    assert _tree_digest(base_source) == base_before

    controls = OperationControls(timeout_seconds=180)
    control_environment = _environment(executable, base_source, tmp_path, "catalog-control")
    try:
        assert await control_environment.ensure(controls)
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
    sentinel.unlink()

    environment = _environment(executable, base_source, tmp_path, "catalog-effective")
    try:
        assert await environment.ensure(controls)
        adapter = OneCExtensionAdapter(
            OneCExtensionSettings(
                environment.infobase_path,
                workspace.extension_root,
                EXTENSION_NAME,
                tmp_path / "evidence" / "catalog-extension",
                executable,
                disposable_test_infobase=True,
            )
        )
        loaded = await adapter.load_changes(
            (CATALOG_EXTENSION_SOURCE,),
            OperationScope.full(),
            controls,
        )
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
        assert effective.timed_out
        assert not effective.cancelled
        assert effective.termination_confirmed
        assert sentinel.read_text(encoding="utf-8-sig").strip() == _BEHAVIOR_TOKEN

        dump_root = tmp_path / "dumped-catalog-extension"
        result_path = tmp_path / "catalog-extension-dump.result"
        log_path = tmp_path / "catalog-extension-dump.log"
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
        dumped_module = dump_root / "Catalogs" / "GoldenItem" / "Ext" / "ObjectModule.bsl"
        dumped = dumped_module.read_text(encoding="utf-8-sig")
        assert "Процедура ПередЗаписью(Отказ)" in dumped
        assert mutation["after"] in dumped
        assert _tree_digest(base_source) == base_before
    finally:
        if environment.settings.run_root.exists():
            environment.cleanup()
        workspace.cleanup()

    assert not environment.settings.run_root.exists()
    assert not control_environment.settings.run_root.exists()
    assert not workspace.state_root.exists()
