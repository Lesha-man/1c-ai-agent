from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from integrations.onec_cli import AsyncOwnedProcessRunner, ProcessRequest
from tools.onec import OperationControls

pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="owned CLI Job Object regressions are Windows-specific",
)


def _nested_parent(parent_ready: Path, grandchild_ready: Path, marker: Path) -> str:
    grandchild = (
        "from pathlib import Path\n"
        "import time\n"
        f"Path({str(grandchild_ready)!r}).write_text('ready', encoding='utf-8')\n"
        "time.sleep(4)\n"
        f"Path({str(marker)!r}).write_text('survived', encoding='utf-8')\n"
    )
    child = (
        "from pathlib import Path\n"
        "import subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"ready = Path({str(grandchild_ready)!r})\n"
        "deadline = time.monotonic() + 2\n"
        "while not ready.is_file():\n"
        "    if time.monotonic() >= deadline:\n"
        "        raise SystemExit(9)\n"
        "    time.sleep(0.01)\n"
    )
    return (
        "from pathlib import Path\n"
        "import subprocess,sys\n"
        f"completed = subprocess.run([sys.executable, '-c', {child!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "if completed.returncode:\n"
        "    raise SystemExit(completed.returncode)\n"
        f"Path({str(parent_ready)!r}).write_text('ready', encoding='utf-8')\n"
    )


async def _wait_for_file(path: Path, timeout_seconds: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while not path.is_file():
        if loop.time() >= deadline:
            pytest.fail(f"timed out waiting for marker: {path}")
        await asyncio.sleep(0.01)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_cli_timeout_terminates_grandchild_after_parent_and_child_exit(
    tmp_path: Path,
) -> None:
    parent_ready = tmp_path / "parent-exited.txt"
    grandchild_ready = tmp_path / "grandchild-ready.txt"
    marker = tmp_path / "grandchild-survived.txt"
    runner = AsyncOwnedProcessRunner(
        poll_interval_seconds=0.01,
        termination_grace_seconds=3.0,
    )

    outcome = await runner.run(
        ProcessRequest(
            Path(sys.executable),
            ("-c", _nested_parent(parent_ready, grandchild_ready, marker)),
        ),
        OperationControls(timeout_seconds=2.0),
    )

    assert outcome.started
    assert outcome.timed_out
    assert outcome.termination_confirmed
    assert grandchild_ready.is_file()
    assert parent_ready.is_file()
    await asyncio.sleep(4.0)
    assert not marker.exists()


class _SlowTerminationRunner(AsyncOwnedProcessRunner):
    def __init__(self) -> None:
        super().__init__(
            poll_interval_seconds=0.01,
            termination_grace_seconds=3.0,
        )
        self.cleanup_started = asyncio.Event()
        self.allow_cleanup = asyncio.Event()

    async def _terminate_owned_tree(
        self,
        process: asyncio.subprocess.Process,
        launch: Any,
    ) -> bool:
        self.cleanup_started.set()
        await self.allow_cleanup.wait()
        return await super()._terminate_owned_tree(process, launch)


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_cli_repeated_task_cancel_cannot_interrupt_owned_tree_cleanup(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "target-ready.txt"
    child_code = (
        "from pathlib import Path\n"
        "import time\n"
        f"Path({str(ready)!r}).write_text('ready', encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    runner = _SlowTerminationRunner()
    task = asyncio.create_task(
        runner.run(
            ProcessRequest(Path(sys.executable), ("-c", child_code)),
            OperationControls(timeout_seconds=10.0),
        )
    )

    await _wait_for_file(ready)
    task.cancel()
    await asyncio.wait_for(runner.cleanup_started.wait(), timeout=3.0)
    task.cancel()
    await asyncio.sleep(0)
    runner.allow_cleanup.set()
    outcome = await asyncio.wait_for(task, timeout=5.0)

    assert outcome.started
    assert outcome.cancelled
    assert outcome.termination_confirmed
