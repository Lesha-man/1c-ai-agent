from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from integrations.onec_cli import (
    AsyncOwnedProcessRunner,
    OneCCliAdapter,
    OneCCliSettings,
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    resolve_onec_executable,
)
from tools.onec import (
    MAX_DIAGNOSTIC_RAW_CHARS,
    CapabilityName,
    EvidenceKind,
    FailureKind,
    MutationState,
    OperationControls,
    OperationStatus,
    Retryability,
)


class ScriptedRunner(ProcessRunner):
    def __init__(
        self,
        *,
        native_result: str | None = "0",
        log_text: str = "designer log",
        outcome: ProcessOutcome | None = None,
        result_delay_seconds: float = 0.0,
    ) -> None:
        self.native_result = native_result
        self.log_text = log_text
        self.outcome = outcome or ProcessOutcome(
            started=True,
            exit_code=0,
            duration_seconds=0.01,
        )
        self.result_delay_seconds = result_delay_seconds
        self.requests: list[ProcessRequest] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        arguments = request.arguments
        log_path = Path(arguments[arguments.index("/Out") + 1])
        result_path = Path(arguments[arguments.index("/DumpResult") + 1])
        log_path.write_text(self.log_text, encoding="utf-8")
        if self.native_result is not None:
            if self.result_delay_seconds:
                asyncio.create_task(self._write_result_later(result_path, self.native_result))
            else:
                result_path.write_text(self.native_result, encoding="utf-8")
        return self.outcome

    async def _write_result_later(self, path: Path, value: str) -> None:
        await asyncio.sleep(self.result_delay_seconds)
        path.write_text(value, encoding="utf-8")


class CancelledToken:
    @property
    def is_cancelled(self) -> bool:
        return True


def _settings(
    tmp_path: Path,
    *,
    disposable: bool = True,
    result_settle_seconds: float = 0.1,
) -> OneCCliSettings:
    executable = tmp_path / "1C bin" / "1cv8.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fake executable")
    infobase = tmp_path / "База с пробелом -Server"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"fake infobase")
    return OneCCliSettings(
        infobase_path=infobase,
        evidence_root=tmp_path / "evidence",
        executable=executable,
        disposable_test_infobase=disposable,
        result_settle_seconds=result_settle_seconds,
    )


def test_resolve_onec_executable_prefers_onec_exe_and_supports_onec_bin(tmp_path: Path) -> None:
    bin_dir = tmp_path / "1C Кириллица bin"
    bin_dir.mkdir()
    executable = bin_dir / "1cv8.exe"
    executable.write_bytes(b"binary")

    resolved, reason = resolve_onec_executable(environ={"ONEC_BIN": str(bin_dir)})
    assert resolved == executable.absolute()
    assert reason is None

    override = tmp_path / "override.exe"
    override.write_bytes(b"binary")
    resolved, reason = resolve_onec_executable(
        environ={"ONEC_EXE": str(override), "ONEC_BIN": str(bin_dir)}
    )
    assert resolved == override.absolute()
    assert reason is None


def test_manifest_exposes_only_check_and_explicit_disposable_update(tmp_path: Path) -> None:
    adapter = OneCCliAdapter(_settings(tmp_path, disposable=False), runner=ScriptedRunner())
    manifest = adapter.capabilities()

    check = manifest.require(CapabilityName.CHECK_CONFIGURATION)
    assert check.available
    update = manifest.get(CapabilityName.UPDATE_DATABASE)
    assert update is not None
    assert not update.available
    assert "disposable TEST infobase" in (update.unavailable_reason or "")
    assert not manifest.require(CapabilityName.CHECK_CONFIGURATION).supports_partial
    load = manifest.get(CapabilityName.LOAD_CHANGES)
    assert load is not None and not load.available


@pytest.mark.asyncio
async def test_owned_process_timeout_kills_only_the_created_child() -> None:
    unrelated = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        runner = AsyncOwnedProcessRunner(
            poll_interval_seconds=0.01,
            termination_grace_seconds=2.0,
        )
        outcome = await runner.run(
            ProcessRequest(
                executable=Path(sys.executable),
                arguments=("-c", "import time; time.sleep(30)"),
            ),
            OperationControls(timeout_seconds=1.0),
        )

        assert outcome.started
        assert outcome.timed_out
        assert outcome.termination_confirmed
        assert unrelated.returncode is None
    finally:
        if unrelated.returncode is None:
            unrelated.terminate()
        await asyncio.wait_for(unrelated.wait(), timeout=5)


@pytest.mark.asyncio
async def test_task_cancel_kills_owned_child_before_returning_cancelled_outcome(
    tmp_path: Path,
) -> None:
    started = tmp_path / "child-started.txt"
    marker = tmp_path / "child-survived.txt"
    child_code = (
        "import pathlib,time; "
        f"pathlib.Path({str(started)!r}).write_text('started', encoding='utf-8'); "
        "time.sleep(1); "
        f"pathlib.Path({str(marker)!r}).write_text('survived', encoding='utf-8')"
    )
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=2.0,
    )
    task = asyncio.create_task(
        runner.run(
            ProcessRequest(
                executable=Path(sys.executable),
                arguments=("-c", child_code),
            ),
            OperationControls(timeout_seconds=10),
        )
    )

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while not started.is_file():
        if loop.time() >= deadline:
            pytest.fail("owned child did not reach started marker")
        await asyncio.sleep(0.01)
    task.cancel()
    outcome = await task

    assert outcome.started
    assert outcome.cancelled
    assert outcome.termination_confirmed
    await asyncio.sleep(1.0)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_check_builds_allowlisted_args_without_shell_quoting(tmp_path: Path) -> None:
    runner = ScriptedRunner()
    settings = _settings(tmp_path)
    adapter = OneCCliAdapter(settings, runner=runner)

    result = await adapter.check_configuration()

    assert result.status is OperationStatus.SUCCEEDED
    assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in result.evidence)
    assert len(runner.requests) == 1
    arguments = runner.requests[0].arguments
    assert arguments[:3] == ("DESIGNER", "/F", str(settings.infobase_path))
    assert "/CheckConfig" in arguments
    assert "-ConfigLogIntegrity" in arguments
    assert "-Server" in arguments
    assert "/UpdateDBCfg" not in arguments
    assert arguments.count(str(settings.infobase_path)) == 1


@pytest.mark.asyncio
async def test_update_database_is_only_invoked_by_explicit_semantic_method(tmp_path: Path) -> None:
    runner = ScriptedRunner()
    adapter = OneCCliAdapter(_settings(tmp_path), runner=runner)

    check = await adapter.check_configuration()
    update = await adapter.update_database()

    assert check.succeeded
    assert update.succeeded
    assert "/UpdateDBCfg" not in runner.requests[0].arguments
    assert "/UpdateDBCfg" in runner.requests[1].arguments
    assert any(item.kind is EvidenceKind.NATIVE_RESULT for item in update.evidence)
    assert any(
        diagnostic.code == "onec.update_database.completed" for diagnostic in update.diagnostics
    )


@pytest.mark.asyncio
async def test_result_file_may_arrive_shortly_after_process_exit(tmp_path: Path) -> None:
    runner = ScriptedRunner(result_delay_seconds=0.02)
    adapter = OneCCliAdapter(
        _settings(tmp_path, result_settle_seconds=0.2),
        runner=runner,
    )

    result = await adapter.check_configuration(OperationControls(timeout_seconds=1))
    assert result.succeeded


@pytest.mark.asyncio
async def test_missing_result_is_check_failure_but_unknown_after_update_start(
    tmp_path: Path,
) -> None:
    check = OneCCliAdapter(
        _settings(tmp_path / "check", result_settle_seconds=0.01),
        runner=ScriptedRunner(native_result=None),
    )
    check_result = await check.check_configuration()
    assert check_result.status is OperationStatus.FAILED
    assert check_result.failure is not None
    assert check_result.failure.kind is FailureKind.CONFIGURATION_CHECK
    assert any(item.code == "onec.dump_result_missing" for item in check_result.diagnostics)

    update = OneCCliAdapter(
        _settings(tmp_path / "update", result_settle_seconds=0.01),
        runner=ScriptedRunner(native_result=None),
    )
    update_result = await update.update_database()
    assert update_result.status is OperationStatus.UNKNOWN
    assert update_result.failure is not None
    assert update_result.failure.kind is FailureKind.UNKNOWN_STATE
    assert update_result.failure.mutation_state is MutationState.UNKNOWN
    assert update_result.failure.retryability is Retryability.AFTER_RECONCILIATION


@pytest.mark.asyncio
async def test_malformed_and_nonzero_native_results_are_distinguishable(tmp_path: Path) -> None:
    malformed = OneCCliAdapter(
        _settings(tmp_path / "malformed"),
        runner=ScriptedRunner(native_result="not-a-number"),
    )
    malformed_result = await malformed.check_configuration()
    assert malformed_result.status is OperationStatus.FAILED
    assert any(item.code == "onec.dump_result_malformed" for item in malformed_result.diagnostics)

    nonzero = OneCCliAdapter(
        _settings(tmp_path / "nonzero"),
        runner=ScriptedRunner(native_result="7"),
    )
    nonzero_result = await nonzero.update_database()
    assert nonzero_result.status is OperationStatus.UNKNOWN
    assert any(item.code == "onec.native_result_nonzero" for item in nonzero_result.diagnostics)


@pytest.mark.asyncio
async def test_timeout_and_cancellation_do_not_claim_safe_update_retry(tmp_path: Path) -> None:
    timed_out = ProcessOutcome(
        started=True,
        exit_code=None,
        duration_seconds=1.0,
        timed_out=True,
    )
    update = OneCCliAdapter(
        _settings(tmp_path / "timeout-update"),
        runner=ScriptedRunner(native_result=None, outcome=timed_out),
    )
    update_result = await update.update_database()
    assert update_result.status is OperationStatus.UNKNOWN
    assert update_result.failure is not None
    assert update_result.failure.kind is FailureKind.UNKNOWN_STATE
    assert update_result.failure.retryability is Retryability.AFTER_RECONCILIATION

    check = OneCCliAdapter(
        _settings(tmp_path / "timeout-check"),
        runner=ScriptedRunner(native_result=None, outcome=timed_out),
    )
    check_result = await check.check_configuration()
    assert check_result.status is OperationStatus.FAILED
    assert check_result.failure is not None
    assert check_result.failure.kind is FailureKind.TIMEOUT
    assert check_result.failure.retryability is Retryability.SAFE

    pre_cancelled = OneCCliAdapter(
        _settings(tmp_path / "cancelled"),
        runner=ScriptedRunner(),
    )
    cancelled = await pre_cancelled.update_database(
        OperationControls(timeout_seconds=1, cancellation=CancelledToken())
    )
    assert cancelled.status is OperationStatus.CANCELLED
    assert cancelled.failure is not None
    assert cancelled.failure.mutation_state is MutationState.NOT_MUTATED


@pytest.mark.asyncio
async def test_native_log_and_process_output_are_bounded(tmp_path: Path) -> None:
    outcome = ProcessOutcome(
        started=True,
        exit_code=0,
        duration_seconds=0.01,
        stderr="stderr" * 5000,
    )
    runner = ScriptedRunner(log_text="log" * 10000, outcome=outcome)
    adapter = OneCCliAdapter(_settings(tmp_path), runner=runner)

    result = await adapter.check_configuration()

    assert result.succeeded
    assert result.diagnostics
    assert all(len(item.raw_excerpt) <= MAX_DIAGNOSTIC_RAW_CHARS for item in result.diagnostics)
