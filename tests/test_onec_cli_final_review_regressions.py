from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from integrations.onec_cli import (
    OneCCliAdapter,
    OneCCliSettings,
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)
from tools.onec import (
    MAX_DIAGNOSTIC_RAW_CHARS,
    MAX_FAILURE_MESSAGE_CHARS,
    EvidenceKind,
    FailureKind,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)


def _settings(tmp_path: Path, *, result_settle_seconds: float = 0.5) -> OneCCliSettings:
    executable = tmp_path / "1C bin" / "1cv8.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fake executable")
    infobase = tmp_path / "TEST base"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"fake infobase")
    return OneCCliSettings(
        infobase_path=infobase,
        evidence_root=tmp_path / "evidence",
        executable=executable,
        disposable_test_infobase=True,
        result_settle_seconds=result_settle_seconds,
    )


def _evidence_paths(request: ProcessRequest) -> tuple[Path, Path]:
    arguments = request.arguments
    log_path = Path(arguments[arguments.index("/Out") + 1])
    result_path = Path(arguments[arguments.index("/DumpResult") + 1])
    return log_path, result_path


class SettlingRunner(ProcessRunner):
    def __init__(self) -> None:
        self.returned = asyncio.Event()

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        log_path, _ = _evidence_paths(request)
        log_path.write_text("process completed before native result", encoding="utf-8")
        self.returned.set()
        return ProcessOutcome(started=True, exit_code=0, duration_seconds=0.01)


class InterruptedEvidenceRunner(ProcessRunner):
    def __init__(self, *, cancelled: bool = False, timed_out: bool = False) -> None:
        self._cancelled = cancelled
        self._timed_out = timed_out

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        log_path, result_path = _evidence_paths(request)
        log_path.write_text("retained /Out", encoding="utf-8")
        result_path.write_text("0", encoding="utf-8")
        return ProcessOutcome(
            started=True,
            exit_code=None,
            duration_seconds=0.01,
            cancelled=self._cancelled,
            timed_out=self._timed_out,
        )


class LongStartupFailureRunner(ProcessRunner):
    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del request, controls
        raise ProcessStartupError("x" * (MAX_FAILURE_MESSAGE_CHARS * 2))


@pytest.mark.asyncio
async def test_task_cancel_during_native_result_settle_returns_unknown_update(
    tmp_path: Path,
) -> None:
    runner = SettlingRunner()
    adapter = OneCCliAdapter(
        _settings(tmp_path, result_settle_seconds=1.0),
        runner=runner,
    )
    task = asyncio.create_task(
        adapter.update_database(OperationControls(timeout_seconds=2.0))
    )

    await runner.returned.wait()
    await asyncio.sleep(0.05)
    task.cancel()
    result = await task

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    assert result.failure.retryability is Retryability.AFTER_RECONCILIATION
    assert result.failure.mutation_state is MutationState.UNKNOWN
    assert any(item.kind is EvidenceKind.LOG for item in result.evidence)
    assert any(item.code == "onec.task_cancelled_after_process" for item in result.diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["cancelled", "timed_out"])
async def test_interrupted_update_retains_native_and_log_evidence(
    tmp_path: Path,
    interruption: str,
) -> None:
    runner = InterruptedEvidenceRunner(
        cancelled=interruption == "cancelled",
        timed_out=interruption == "timed_out",
    )
    adapter = OneCCliAdapter(_settings(tmp_path), runner=runner)

    result = await adapter.update_database()

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is FailureKind.UNKNOWN_STATE
    kinds = {item.kind for item in result.evidence}
    assert EvidenceKind.NATIVE_RESULT in kinds
    assert EvidenceKind.LOG in kinds
    assert all(item.sha256 is not None for item in result.evidence)


@pytest.mark.asyncio
async def test_long_platform_startup_error_stays_inside_structured_failure(
    tmp_path: Path,
) -> None:
    adapter = OneCCliAdapter(
        _settings(tmp_path),
        runner=LongStartupFailureRunner(),
    )

    result = await adapter.check_configuration()

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.PLATFORM_STARTUP
    assert len(result.failure.message) <= MAX_FAILURE_MESSAGE_CHARS
    assert result.failure.message.endswith("…")
    diagnostic = next(item for item in result.diagnostics if item.code == "onec.platform_startup")
    assert len(diagnostic.raw_excerpt) <= MAX_DIAGNOSTIC_RAW_CHARS
