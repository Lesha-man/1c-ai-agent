from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tools.onec import (
    MutationState,
    OperationControls,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)


class _Runner:
    def __init__(self, outcome: ProcessOutcome) -> None:
        self.outcome = outcome
        self.requests: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        result_path = Path(request.arguments[request.arguments.index("/DumpResult") + 1])
        log_path = Path(request.arguments[request.arguments.index("/Out") + 1])
        result_path.write_text("0", encoding="utf-8")
        log_path.write_text("ok", encoding="utf-8")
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
