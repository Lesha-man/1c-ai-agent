from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from agent.discovery import DiscoveryRequest
from agent.runtime import RuntimeControls, RuntimeRunResult, TaskRunner
from agent.runtime_store import MutationWindowStatus, TaskRunStore
from integrations.disposable_onec import DisposableOneCEnvironment
from integrations.llm.openai import OpenAIResponsesModel
from integrations.local_runtime import LocalRuntimeSession, _LocalRecovery
from integrations.local_runtime_config import LocalRuntimeConfig, LocalTaskPaths
from integrations.resumable_workspace import ResumableFilesystemWorkspace
from tests.executor_test_support import NOW, _state_and_plan


class _Store:
    def __init__(self, state: object) -> None:
        self._state = state

    def load_state(self) -> object:
        return self._state

    def mutation_window_status(self) -> MutationWindowStatus:
        return MutationWindowStatus.CLOSED


class _Environment:
    def __init__(self) -> None:
        self.ensure_calls = 0

    async def ensure(self, _controls: object) -> None:
        self.ensure_calls += 1


class _PreflightBlockedRunner:
    def __init__(self, result: RuntimeRunResult) -> None:
        self.result = result
        self.run_calls = 0

    def preflight_resume(self, _store: object) -> RuntimeRunResult:
        return self.result

    async def run(self, *_args: object, **_kwargs: object) -> RuntimeRunResult:
        self.run_calls += 1
        raise AssertionError("runtime must not run after failed preflight")


class _CrashingRunner:
    def preflight_resume(self, _store: object) -> None:
        return None

    async def run(self, *_args: object, **_kwargs: object) -> RuntimeRunResult:
        raise RuntimeError("sensitive-provider-detail")


def _session(
    tmp_path: Path,
    runner: object,
    environment: _Environment,
) -> LocalRuntimeSession:
    state, _ = _state_and_plan()
    config = cast(
        LocalRuntimeConfig,
        SimpleNamespace(runtime_controls=RuntimeControls()),
    )
    paths = LocalTaskPaths(
        tmp_path / "task",
        tmp_path / "workspace-state",
        tmp_path / "onec-run",
        tmp_path / "evidence",
    )
    return LocalRuntimeSession(
        config=config,
        paths=paths,
        task_id=state.task_id,
        goal=state.goal,
        store=cast(TaskRunStore, _Store(state)),
        runner=cast(TaskRunner, runner),
        request=DiscoveryRequest(state.goal, ("Calculation",)),
        workspace=cast(ResumableFilesystemWorkspace, SimpleNamespace()),
        environment=cast(DisposableOneCEnvironment, environment),
        model=cast(OpenAIResponsesModel, SimpleNamespace()),
        recovery=cast(_LocalRecovery, SimpleNamespace()),
        initialized=True,
    )


@pytest.mark.asyncio
async def test_resume_preflight_blocks_before_test_environment_is_seeded(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    blocked = RuntimeRunResult(
        state,
        "workspace content changed outside the durable task lifecycle",
        runtime_blocked=True,
    )
    runner = _PreflightBlockedRunner(blocked)
    environment = _Environment()
    session = _session(tmp_path, runner, environment)

    result = await session.run(now=lambda: NOW)

    assert result is blocked
    assert environment.ensure_calls == 0
    assert runner.run_calls == 0


@pytest.mark.asyncio
async def test_unexpected_task_runtime_exception_is_sanitized(tmp_path: Path) -> None:
    environment = _Environment()
    session = _session(tmp_path, _CrashingRunner(), environment)

    result = await session.run(now=lambda: NOW)

    assert result.runtime_blocked
    assert result.reason == "task runtime component failed"
    assert "sensitive-provider-detail" not in result.reason
    assert environment.ensure_calls == 1
