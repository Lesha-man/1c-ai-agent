from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from integrations.onec_cli import AsyncOwnedProcessRunner, ProcessRequest
from tools.onec import OperationControls

pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="owned CLI process-tree cleanup is Windows-specific",
)


def _spawning_parent(marker: Path, *, marker_delay: float = 2.0) -> str:
    child = (
        "import pathlib,time; "
        f"time.sleep({marker_delay}); "
        f"pathlib.Path({str(marker)!r}).write_text('survived', encoding='utf-8')"
    )
    return (
        "import subprocess,sys; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_cli_timeout_terminates_owned_descendant_tree_but_not_unrelated(
    tmp_path: Path,
) -> None:
    unrelated = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    marker = tmp_path / "timeout-descendant-survived.txt"
    try:
        runner = AsyncOwnedProcessRunner(
            poll_interval_seconds=0.01,
            termination_grace_seconds=3.0,
        )
        outcome = await runner.run(
            ProcessRequest(
                Path(sys.executable),
                ("-c", _spawning_parent(marker)),
            ),
            OperationControls(timeout_seconds=1.0),
        )

        assert outcome.started
        assert outcome.timed_out
        assert outcome.termination_confirmed
        assert unrelated.returncode is None
        await asyncio.sleep(2.0)
        assert not marker.exists()
    finally:
        if unrelated.returncode is None:
            unrelated.terminate()
        await asyncio.wait_for(unrelated.wait(), timeout=5.0)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_cli_task_cancel_terminates_owned_descendant_tree(tmp_path: Path) -> None:
    ready = tmp_path / "cancel-parent-ready.txt"
    marker = tmp_path / "cancel-descendant-survived.txt"
    child = (
        "import pathlib,time; "
        "time.sleep(2); "
        f"pathlib.Path({str(marker)!r}).write_text('survived', encoding='utf-8')"
    )
    parent = (
        "import pathlib,subprocess,sys; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(ready)!r}).write_text('ready', encoding='utf-8')"
    )
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=3.0,
    )
    task = asyncio.create_task(
        runner.run(
            ProcessRequest(Path(sys.executable), ("-c", parent)),
            OperationControls(timeout_seconds=10.0),
        )
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3.0
    while not ready.is_file():
        if loop.time() >= deadline:
            pytest.fail("owned Windows target did not start")
        await asyncio.sleep(0.01)

    assert not task.done()
    task.cancel()
    outcome = await task

    assert outcome.started
    assert outcome.cancelled
    assert outcome.termination_confirmed
    await asyncio.sleep(2.0)
    assert not marker.exists()
