from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.realistic.runner import _cleanup_aborted_session


class _FakeEnvironment:
    def __init__(self, run_root: Path) -> None:
        self.settings = SimpleNamespace(run_root=run_root)
        self.cleanup_called = False

    def cleanup(self) -> None:
        self.cleanup_called = True


class _FakeWorkspace:
    def __init__(self) -> None:
        self.cleanup_called = False

    def cleanup(self) -> None:
        self.cleanup_called = True


class _FakeSession:
    def __init__(self, run_root: Path) -> None:
        self.environment = _FakeEnvironment(run_root)
        self.workspace = _FakeWorkspace()
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_aborted_realistic_task_closes_provider_and_owned_runtime_state(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "onec-run"
    run_root.mkdir()
    session = _FakeSession(run_root)
    failure = RuntimeError("boom")

    await _cleanup_aborted_session(cast(Any, session), failure)

    assert session.closed
    assert session.environment.cleanup_called
    assert session.workspace.cleanup_called
    assert not getattr(failure, "__notes__", ())
