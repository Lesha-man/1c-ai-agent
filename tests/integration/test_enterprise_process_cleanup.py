from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from integrations.enterprise._cc1c_process import WindowsOwnedTreeRunner
from tools.onec import OperationControls

pytestmark = pytest.mark.skipif(os.name != "nt", reason="owned process cleanup is Windows-specific")


@pytest.mark.asyncio
async def test_owned_process_timeout_terminates_child() -> None:
    runner = WindowsOwnedTreeRunner(poll_seconds=0.01)
    outcome = await runner.run(
        Path(sys.executable),
        ("-c", "import time; time.sleep(60)"),
        OperationControls(timeout_seconds=1.0),
    )

    assert outcome.timed_out
    assert outcome.termination_confirmed


@pytest.mark.asyncio
async def test_task_cancellation_terminates_owned_child() -> None:
    runner = WindowsOwnedTreeRunner(poll_seconds=0.01)
    task = asyncio.create_task(
        runner.run(
            Path(sys.executable),
            ("-c", "import time; time.sleep(60)"),
            OperationControls(timeout_seconds=30.0),
        )
    )
    await asyncio.sleep(0.5)
    task.cancel()
    outcome = await task

    assert outcome.cancelled
    assert outcome.termination_confirmed


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_timeout_terminates_owned_descendant_tree(tmp_path: Path) -> None:
    pid_path = tmp_path / "descendant.pid"
    script = (
        "import subprocess,sys,time; from pathlib import Path; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        f"Path({str(pid_path)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    runner = WindowsOwnedTreeRunner(poll_seconds=0.01)
    outcome = await runner.run(
        Path(sys.executable),
        ("-c", script),
        OperationControls(timeout_seconds=3.0),
    )

    assert outcome.timed_out
    assert outcome.termination_confirmed
    assert pid_path.is_file()
    descendant_pid = int(pid_path.read_text(encoding="utf-8"))
    probe = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-Command",
        (
            f"if (Get-Process -Id {descendant_pid} -ErrorAction SilentlyContinue) "
            "{ exit 2 } else { exit 0 }"
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await probe.communicate()
    assert probe.returncode == 0, (stdout + stderr).decode("utf-8", errors="replace")
