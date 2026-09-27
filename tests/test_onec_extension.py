from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_cli.check_profile import ConfigurationCheckProfile
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.onec import (
    MAX_DIAGNOSTIC_RAW_CHARS,
    ConfigurationTarget,
    EvidenceKind,
    MutationState,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    SourcePath,
)


class _Runner:
    def __init__(
        self,
        outcome: ProcessOutcome,
        *,
        log_text: str = "ok",
        result_text: str = "0",
    ) -> None:
        self.outcome = outcome
        self.log_text = log_text
        self.result_text = result_text
        self.requests: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        result_path = Path(request.arguments[request.arguments.index("/DumpResult") + 1])
        log_path = Path(request.arguments[request.arguments.index("/Out") + 1])
        result_path.write_text(self.result_text, encoding="utf-8")
        log_path.write_text(self.log_text, encoding="utf-8")
        return self.outcome


def _adapter(tmp_path: Path, runner: _Runner) -> OneCExtensionAdapter:
    infobase = tmp_path / "ib"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"test")
    source = tmp_path / "extension"
    source.mkdir()
    (source / "Configuration.xml").write_text("<test/>", encoding="utf-8")
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"exe")
    return OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase,
            source,
            "TaskExtension",
            tmp_path / "evidence",
            executable,
            disposable_test_infobase=True,
        ),
        runner=runner,
    )


@pytest.mark.asyncio
async def test_extension_load_uses_typed_designer_extension_arguments(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.1))
    adapter = _adapter(tmp_path, runner)
    path = SourcePath("Configuration.xml")
    scope = OperationScope.partial((ResourceRef.from_source_path(path),))
    result = await adapter.load_changes((path,), scope)
    assert result.status is OperationStatus.SUCCEEDED
    arguments = runner.requests[0].arguments
    assert arguments[:3] == ("DESIGNER", "/F", str(adapter.settings.infobase_path))
    assert "/LoadConfigFromFiles" in arguments
    assert arguments[arguments.index("-Extension") + 1] == "TaskExtension"
    assert any(item.location.endswith("onec.result") for item in result.evidence)


@pytest.mark.asyncio
async def test_extension_check_uses_configured_server_profile(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.1))
    base = _adapter(tmp_path, runner)
    settings = OneCExtensionSettings(
        base.settings.infobase_path,
        base.settings.source_root,
        "TaskExtension",
        tmp_path / "evidence-server",
        base.settings.executable,
        disposable_test_infobase=True,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
    )
    adapter = OneCExtensionAdapter(settings, runner=runner)

    result = await adapter.check_configuration()

    assert result.status is OperationStatus.SUCCEEDED
    arguments = runner.requests[0].arguments
    assert "-Server" in arguments
    assert "-ConfigLogIntegrity" not in arguments


@pytest.mark.asyncio
async def test_extension_check_failure_surfaces_bounded_designer_log(tmp_path: Path) -> None:
    runner = _Runner(
        ProcessOutcome(True, 1, 0.1),
        log_text=("x" * (MAX_DIAGNOSTIC_RAW_CHARS + 100)) + "\nDesigner validation detail",
    )
    adapter = _adapter(tmp_path, runner)

    result = await adapter.check_configuration()

    assert result.status is OperationStatus.FAILED
    diagnostic = next(item for item in result.diagnostics if item.code == "onec.extension.out")
    assert "Designer validation detail" in diagnostic.raw_excerpt
    assert len(diagnostic.raw_excerpt) <= MAX_DIAGNOSTIC_RAW_CHARS
    assert any(item.code == "onec.extension.process_exit_nonzero" for item in result.diagnostics)


@pytest.mark.asyncio
async def test_extension_mutation_timeout_is_unknown_and_requires_reconciliation(
    tmp_path: Path,
) -> None:
    runner = _Runner(ProcessOutcome(True, None, 1.0, timed_out=True))
    adapter = _adapter(tmp_path, runner)
    path = SourcePath("Configuration.xml")
    result = await adapter.load_changes(
        (path,),
        OperationScope.partial((ResourceRef.from_source_path(path),)),
    )
    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.mutation_state is MutationState.UNKNOWN


@pytest.mark.asyncio
async def test_extension_mutation_refuses_non_disposable_infobase(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.1))
    adapter = _adapter(tmp_path, runner)
    settings = OneCExtensionSettings(
        adapter.settings.infobase_path,
        adapter.settings.source_root,
        "TaskExtension",
        tmp_path / "evidence-2",
        adapter.settings.executable,
        disposable_test_infobase=False,
    )
    unsafe = OneCExtensionAdapter(settings, runner=runner)
    path = SourcePath("Configuration.xml")
    result = await unsafe.load_changes(
        (path,),
        OperationScope.partial((ResourceRef.from_source_path(path),)),
    )
    assert result.status is OperationStatus.FAILED
    assert not runner.requests


@pytest.mark.asyncio
async def test_extension_dump_uses_exact_targeted_designer_arguments(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.1))
    adapter = _adapter(tmp_path, runner)
    target = ConfigurationTarget("Catalog", "GoldenItem")
    source = adapter.settings.source_root / "Catalogs" / "GoldenItem.xml"
    source.parent.mkdir()
    source.write_text("<Catalog />", encoding="utf-8")
    scope = OperationScope.partial((ResourceRef.from_target(target),))

    result = await adapter.dump_objects((target,), scope)

    assert result.status is OperationStatus.SUCCEEDED
    assert result.value == (SourcePath("Catalogs/GoldenItem.xml"),)
    arguments = runner.requests[0].arguments
    assert "/DumpConfigToFiles" in arguments
    assert arguments[arguments.index("/DumpConfigToFiles") + 1] == str(adapter.settings.source_root)
    assert arguments[arguments.index("-Extension") + 1] == "TaskExtension"
    list_path = Path(arguments[arguments.index("-listFile") + 1])
    assert list_path.read_text(encoding="utf-8-sig").splitlines() == ["Catalog.GoldenItem"]
    assert any(item.kind is EvidenceKind.SOURCE_DUMP for item in result.evidence)


@pytest.mark.asyncio
async def test_extension_dump_failure_surfaces_bounded_designer_log(tmp_path: Path) -> None:
    runner = _Runner(
        ProcessOutcome(True, 1, 0.1),
        log_text="extension dump validation detail",
        result_text="1",
    )
    adapter = _adapter(tmp_path, runner)
    target = ConfigurationTarget("Catalog", "GoldenItem")
    source = adapter.settings.source_root / "Catalogs" / "GoldenItem.xml"
    source.parent.mkdir()
    source.write_text("<Catalog />", encoding="utf-8")
    scope = OperationScope.partial((ResourceRef.from_target(target),))

    result = await adapter.dump_objects((target,), scope)

    assert result.status is OperationStatus.UNKNOWN
    diagnostic = next(item for item in result.diagnostics if item.code == "onec.extension.out")
    assert diagnostic.raw_excerpt == "extension dump validation detail"
    assert any(item.code == "onec.extension.process_exit_nonzero" for item in result.diagnostics)


@pytest.mark.asyncio
async def test_extension_dump_timeout_after_start_requires_reconciliation(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, None, 1.0, timed_out=True))
    adapter = _adapter(tmp_path, runner)
    target = ConfigurationTarget("Catalog", "GoldenItem")
    source = adapter.settings.source_root / "Catalogs" / "GoldenItem.xml"
    source.parent.mkdir()
    source.write_text("<Catalog />", encoding="utf-8")
    scope = OperationScope.partial((ResourceRef.from_target(target),))

    result = await adapter.dump_objects((target,), scope)

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.mutation_state is MutationState.UNKNOWN


@pytest.mark.asyncio
async def test_extension_update_database_reports_configuration_mutation(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.1))
    adapter = _adapter(tmp_path, runner)

    result = await adapter.update_database()

    assert result.status is OperationStatus.SUCCEEDED
    assert result.scope == OperationScope.full()
    assert len(result.affected_resources) == 1
    affected = result.affected_resources[0]
    assert affected.kind is ResourceKind.CONFIGURATION
    assert affected.identifier == "infobase-configuration"
    assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in result.evidence)


@pytest.mark.asyncio
async def test_extension_update_database_unknown_reports_configuration_mutation(
    tmp_path: Path,
) -> None:
    runner = _Runner(ProcessOutcome(True, None, 1.0, timed_out=True))
    adapter = _adapter(tmp_path, runner)

    result = await adapter.update_database()

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.mutation_state is MutationState.UNKNOWN
    assert len(result.affected_resources) == 1
    assert result.affected_resources[0].kind is ResourceKind.CONFIGURATION


@pytest.mark.asyncio
async def test_extension_update_database_non_disposable_failure_reports_no_mutation(
    tmp_path: Path,
) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.1))
    adapter = _adapter(tmp_path, runner)
    settings = OneCExtensionSettings(
        adapter.settings.infobase_path,
        adapter.settings.source_root,
        "TaskExtension",
        tmp_path / "evidence-unsafe-update",
        adapter.settings.executable,
        disposable_test_infobase=False,
    )
    unsafe = OneCExtensionAdapter(settings, runner=runner)

    result = await unsafe.update_database()

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.mutation_state is MutationState.NOT_MUTATED
    assert result.affected_resources == ()
    assert not runner.requests
