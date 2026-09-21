from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from integrations.onec_cli.process import AsyncOwnedProcessRunner, ProcessOutcome, ProcessRequest
from tools.onec import OperationControls


def _spawning_parent(ready: Path, marker: Path, *, marker_delay: float = 2.0) -> str:
    child = (
        "import pathlib,time; "
        f"time.sleep({marker_delay}); "
        f"pathlib.Path({str(marker)!r}).write_text('survived', encoding='utf-8')"
    )
    return (
        "import pathlib,subprocess,sys; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(ready)!r}).write_text('ready', encoding='utf-8')"
    )


async def _wait_for_file(path: Path, timeout_seconds: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while not path.is_file():
        if loop.time() >= deadline:
            pytest.fail(f"timed out waiting for marker: {path}")
        await asyncio.sleep(0.01)


def test_process_outcome_rejects_unconfirmed_normal_completion() -> None:
    with pytest.raises(
        ValueError,
        match="unconfirmed process termination requires timeout or cancellation",
    ):
        ProcessOutcome(
            started=True,
            exit_code=0,
            duration_seconds=0.01,
            termination_confirmed=False,
        )


@pytest.mark.asyncio
async def test_owned_process_timeout_terminates_descendant_after_parent_exit(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "parent-ready.txt"
    marker = tmp_path / "descendant-survived.txt"
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=2.0,
    )

    outcome = await runner.run(
        ProcessRequest(
            executable=Path(sys.executable),
            arguments=("-c", _spawning_parent(ready, marker, marker_delay=1.25)),
        ),
        OperationControls(timeout_seconds=0.5),
    )

    assert outcome.started
    assert outcome.timed_out
    assert outcome.termination_confirmed
    assert ready.is_file()
    await asyncio.sleep(1.35)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_task_cancel_terminates_descendant_after_parent_exit(tmp_path: Path) -> None:
    ready = tmp_path / "parent-ready.txt"
    marker = tmp_path / "descendant-survived.txt"
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=2.0,
    )
    task = asyncio.create_task(
        runner.run(
            ProcessRequest(
                executable=Path(sys.executable),
                arguments=("-c", _spawning_parent(ready, marker, marker_delay=0.75)),
            ),
            OperationControls(timeout_seconds=5.0),
        )
    )

    await _wait_for_file(ready)
    assert not task.done()
    task.cancel()
    outcome = await task

    assert outcome.started
    assert outcome.cancelled
    assert outcome.termination_confirmed
    await asyncio.sleep(0.85)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_owned_process_capture_keeps_only_bounded_stdout_and_stderr_tails() -> None:
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=2.0,
        capture_limit_chars=64,
    )
    code = (
        "import os; "
        "[(os.write(1, b'a' * 4096), os.write(2, b'b' * 4096)) for _ in range(64)]; "
        "os.write(1, b'OUT-END'); os.write(2, b'ERR-END')"
    )

    outcome = await runner.run(
        ProcessRequest(Path(sys.executable), ("-c", code)),
        OperationControls(timeout_seconds=5.0),
    )

    assert outcome.exit_code == 0
    assert not outcome.timed_out
    assert outcome.termination_confirmed
    assert outcome.stdout_truncated
    assert outcome.stderr_truncated
    assert len(outcome.stdout) == 64
    assert len(outcome.stderr) == 64
    assert outcome.stdout.endswith("OUT-END")
    assert outcome.stderr.endswith("ERR-END")


@pytest.mark.asyncio
async def test_bounded_capture_does_not_deadlock_timeout(tmp_path: Path) -> None:
    emitted = tmp_path / "emitted.txt"
    code = (
        "import os,pathlib,time; "
        "[(os.write(1, b'x' * 4096), os.write(2, b'y' * 4096)) for _ in range(64)]; "
        f"pathlib.Path({str(emitted)!r}).write_text('done', encoding='utf-8'); "
        "time.sleep(30)"
    )
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=2.0,
        capture_limit_chars=128,
    )

    outcome = await runner.run(
        ProcessRequest(Path(sys.executable), ("-c", code)),
        OperationControls(timeout_seconds=0.5),
    )

    assert emitted.is_file()
    assert outcome.timed_out
    assert outcome.termination_confirmed
    assert outcome.stdout_truncated
    assert outcome.stderr_truncated
    assert len(outcome.stdout) <= 128
    assert len(outcome.stderr) <= 128
