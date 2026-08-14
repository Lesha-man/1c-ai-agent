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
        OperationControls(timeout_seconds=0.05),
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
    await asyncio.sleep(0.05)
    task.cancel()
    outcome = await task

    assert outcome.cancelled
    assert outcome.termination_confirmed
