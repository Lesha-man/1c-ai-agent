from __future__ import annotations

from pathlib import Path

import pytest

import cli
from agent.runtime import RuntimeRunResult
from agent.runtime_store import RuntimeStoreError
from agent.state import TaskStatus
from integrations.local_runtime import LocalSessionFinalization
from integrations.local_runtime_config import LocalRuntimeConfig
from tests.test_cli import _FakeSession, _config


class _FinalizeFailureSession(_FakeSession):
    def __init__(self, task_id: str) -> None:
        super().__init__(task_id, TaskStatus.COMPLETED)
        self.cleanup_calls = 0

    def finalize(self, _result: RuntimeRunResult) -> LocalSessionFinalization:
        raise RuntimeError("sensitive-finalize-detail")

    def cleanup_terminal(self, _result: RuntimeRunResult) -> None:
        self.cleanup_calls += 1


@pytest.mark.asyncio
async def test_argparse_invalid_value_uses_configuration_exit_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    called = False

    def loader(_path: Path) -> LocalRuntimeConfig:
        nonlocal called
        called = True
        return _config(tmp_path)

    code = await cli.run_cli_async(
        ["Fake task", "--max-attempts", "not-an-int"],
        config_loader=loader,
    )

    assert code == cli.EXIT_CONFIGURATION
    assert not called
    assert "invalid" in capsys.readouterr().err.casefold()


@pytest.mark.asyncio
async def test_resume_runtime_store_error_is_sanitized_and_uses_runtime_exit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)

    def resume_factory(_config: LocalRuntimeConfig, _path: Path) -> _FakeSession:
        raise RuntimeStoreError("sensitive-store-detail")

    code = await cli.run_cli_async(
        ["--resume", "missing-task"],
        config_loader=lambda _path: config,
        resume_factory=resume_factory,
    )

    output = capsys.readouterr()
    assert code == cli.EXIT_RUNTIME
    assert "sensitive-store-detail" not in output.err
    assert "durable runtime state" in output.err


@pytest.mark.asyncio
async def test_terminal_cleanup_runs_when_final_report_persistence_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    session = _FinalizeFailureSession("d" * 32)

    code = await cli.run_cli_async(
        ["Fake task", "--json"],
        config_loader=lambda _path: config,
        new_factory=lambda _config, **_kwargs: session,
    )

    output = capsys.readouterr()
    assert code == cli.EXIT_RUNTIME
    assert session.cleanup_calls == 1
    assert session.closed
    assert "sensitive-finalize-detail" not in output.err
    assert "final-report error: RuntimeError" in output.err
