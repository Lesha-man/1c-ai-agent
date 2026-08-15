from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from agent.discovery import DiscoveryRequest
from agent.runtime import RuntimeControls, RuntimeRunResult, TaskRunner
from agent.runtime_store import MutationWindowStatus, TaskRunStore
from agent.state import TaskStatus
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
    def __init__(self, run_root: Path | None = None) -> None:
        self.ensure_calls = 0
        self.cleanup_calls = 0
        self.created = False
        self.settings = SimpleNamespace(run_root=run_root or Path("missing-test-run"))

    async def ensure(self, _controls: object) -> bool:
        self.ensure_calls += 1
        if self.settings.run_root != Path("missing-test-run"):
            self.settings.run_root.mkdir(parents=True, exist_ok=True)
            self.created = True
        return self.created

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        if self.settings.run_root.exists():
            shutil.rmtree(self.settings.run_root)


class _CancellingEnvironment(_Environment):
    async def ensure(self, _controls: object) -> bool:
        self.ensure_calls += 1
        raise asyncio.CancelledError


class _PreflightBlockedRunner:
    def __init__(self, result: RuntimeRunResult) -> None:
        self.result = result
        self.run_calls = 0

    async def preflight_resume(self, _store: object) -> RuntimeRunResult:
        return self.result

    async def run(self, *_args: object, **_kwargs: object) -> RuntimeRunResult:
        self.run_calls += 1
        raise AssertionError("runtime must not run after failed preflight")


class _CrashingRunner:
    async def preflight_resume(self, _store: object) -> None:
        return None

    async def run(self, *_args: object, **_kwargs: object) -> RuntimeRunResult:
        raise RuntimeError("sensitive-provider-detail")


class _PostBootstrapBlockedRunner:
    def __init__(self, result: RuntimeRunResult) -> None:
        self.result = result
        self.preflight_calls = 0
        self.run_calls = 0

    async def preflight_resume(self, _store: object) -> RuntimeRunResult | None:
        self.preflight_calls += 1
        return None if self.preflight_calls == 1 else self.result

    async def run(self, *_args: object, **_kwargs: object) -> RuntimeRunResult:
        self.run_calls += 1
        raise AssertionError("runner must not start after post-bootstrap drift")


class _CancellationRunner:
    def __init__(self, result: RuntimeRunResult) -> None:
        self.result = result
        self.cancel_calls = 0

    async def preflight_resume(self, _store: object) -> None:
        return None

    async def cancel_before_mutation(self, *_args: object, **_kwargs: object) -> RuntimeRunResult:
        self.cancel_calls += 1
        return self.result


class _FailingClose:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    async def close(self) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("close failed")


def _session(
    tmp_path: Path,
    runner: object,
    environment: _Environment,
    *,
    recovery: object | None = None,
    model: object | None = None,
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
        model=cast(OpenAIResponsesModel, model or SimpleNamespace()),
        recovery=cast(_LocalRecovery, recovery or SimpleNamespace()),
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
async def test_post_bootstrap_preflight_failure_discards_new_test_environment(
    tmp_path: Path,
) -> None:
    state, _ = _state_and_plan()
    blocked = RuntimeRunResult(state, "workspace changed during bootstrap", runtime_blocked=True)
    runner = _PostBootstrapBlockedRunner(blocked)
    environment = _Environment(tmp_path / "fresh-test")
    session = _session(tmp_path, runner, environment)

    result = await session.run(now=lambda: NOW)

    assert result is blocked
    assert runner.preflight_calls == 2
    assert runner.run_calls == 0
    assert environment.cleanup_calls == 1
    assert not environment.settings.run_root.exists()


@pytest.mark.asyncio
async def test_bootstrap_cancellation_is_persisted_by_runtime_runner(tmp_path: Path) -> None:
    state, _ = _state_and_plan()
    cancelled = RuntimeRunResult(
        state.transition(TaskStatus.CANCELLED, updated_at=NOW),
        "cancelled while preparing disposable TEST environment",
    )
    runner = _CancellationRunner(cancelled)
    environment = _CancellingEnvironment()
    session = _session(tmp_path, runner, environment)

    result = await session.run(now=lambda: NOW)

    assert result.state.status is TaskStatus.CANCELLED
    assert runner.cancel_calls == 1


@pytest.mark.asyncio
async def test_unexpected_task_runtime_exception_is_sanitized(tmp_path: Path) -> None:
    environment = _Environment()
    session = _session(tmp_path, _CrashingRunner(), environment)

    result = await session.run(now=lambda: NOW)

    assert result.runtime_blocked
    assert result.reason == "task runtime component failed"
    assert "sensitive-provider-detail" not in result.reason
    assert environment.ensure_calls == 1


@pytest.mark.asyncio
async def test_model_close_is_attempted_when_mcp_close_fails(tmp_path: Path) -> None:
    mcp = _FailingClose(fail=True)
    model = _FailingClose()
    recovery = SimpleNamespace(mcp=mcp)
    session = _session(tmp_path, _CrashingRunner(), _Environment(), recovery=recovery, model=model)

    with pytest.raises(RuntimeError, match="close failed"):
        await session.close()

    assert mcp.calls == 1
    assert model.calls == 1
