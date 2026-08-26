from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import integrations.enterprise.cc1c_web as web_module
from integrations.enterprise import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind
from integrations.enterprise._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner
from integrations.enterprise._cc1c_source import Cc1cWebTestSettings
from integrations.enterprise._types import EnterpriseBackendResult, EnterpriseOutcome
from integrations.enterprise.cc1c_web import Cc1cWebTestBackend
from tools.onec import MutationState, OperationControls
from tools.onec import TestScenarioId as ScenarioId

_GPU_FAILURE = (
    "[err] GPU process launch failed: error_code=63\n"
    "[err] The GPU process has crashed 6 time(s)\n"
    "[err] GPU process isn't usable. Goodbye.\n"
)


class _Cancellation:
    def __init__(self) -> None:
        self.cancelled = False

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled


class _Runner:
    def __init__(
        self,
        outcomes: list[TreeProcessOutcome],
        *,
        cancellation: _Cancellation | None = None,
        cancel_after_call: int | None = None,
    ) -> None:
        self._outcomes = list(outcomes)
        self._cancellation = cancellation
        self._cancel_after_call = cancel_after_call
        self.calls: list[OperationControls] = []

    async def run(
        self,
        executable: Path,
        arguments: tuple[str, ...],
        controls: OperationControls,
        **kwargs: object,
    ) -> TreeProcessOutcome:
        del executable, arguments, kwargs
        self.calls.append(controls)
        if self._cancel_after_call == len(self.calls) and self._cancellation is not None:
            self._cancellation.cancelled = True
        return self._outcomes.pop(0)


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.browser-retry"),
        name="Browser retry",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )


def _settings(tmp_path: Path) -> Cc1cWebTestSettings:
    runtime = tmp_path / "runtime"
    return cast(
        Cc1cWebTestSettings,
        SimpleNamespace(
            runtime_root=runtime,
            cc_skills_root=tmp_path / "pinned",
            apache_root=tmp_path / "apache",
            evidence_root=tmp_path / "evidence",
            onec_bin=tmp_path / "onec",
            port=18080,
            publication_name="fixture",
        ),
    )


def _browser_failure(stderr: str = _GPU_FAILURE) -> TreeProcessOutcome:
    return TreeProcessOutcome(
        started=True,
        exit_code=0x80000003,
        stderr=stderr,
        termination_confirmed=True,
    )


def _success() -> TreeProcessOutcome:
    return TreeProcessOutcome(started=True, exit_code=0, stdout="structured-success")


def _patch_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    wait_results: list[bool] | None = None,
    artifact_results: list[bool] | None = None,
) -> dict[str, int]:
    counters: dict[str, int] = {
        "publish": 0,
        "wait": 0,
        "artifact": 0,
        "stop": 0,
    }
    waits = list(wait_results or [True, True, True])
    artifacts = list(artifact_results or [True, True, True])

    monkeypatch.setattr(Cc1cWebTestBackend, "availability_reason", lambda self: None)
    monkeypatch.setattr(web_module, "_port_available", lambda port: True)
    monkeypatch.setattr(web_module, "harden_run_owned_web_runtime", lambda root: True)

    async def publish(
        settings: Cc1cWebTestSettings,
        runner: object,
        environment: dict[str, str],
        controls: OperationControls,
    ) -> TreeProcessOutcome:
        del settings, runner, environment, controls
        counters["publish"] += 1
        return TreeProcessOutcome(started=True, exit_code=0)

    async def wait_for_browser_exit(
        browser_root: Path,
        runner: object,
        environment: dict[str, str],
    ) -> bool:
        del browser_root, runner, environment
        counters["wait"] += 1
        return waits.pop(0)

    async def stop_apache(
        settings: Cc1cWebTestSettings,
        runner: object,
        environment: dict[str, str],
    ) -> bool:
        del settings, runner, environment
        counters["stop"] += 1
        return True

    def remove_generated_web_test_artifacts(web_test_dir: Path) -> bool:
        del web_test_dir
        counters["artifact"] += 1
        return artifacts.pop(0)

    def normalize(
        settings: Cc1cWebTestSettings,
        scenario: AcceptanceScenario,
        started: float,
        execution: TreeProcessOutcome,
    ) -> EnterpriseBackendResult:
        del settings, scenario, started
        if execution.stderr == "assertion":
            return EnterpriseBackendResult(
                EnterpriseOutcome.ASSERTION_FAILED,
                0.1,
                "assertion failed",
                mutation_state=MutationState.NOT_MUTATED,
                execution_started=True,
            )
        if execution.exit_code == 0:
            return EnterpriseBackendResult(
                EnterpriseOutcome.PASSED,
                0.1,
                "passed",
                mutation_state=MutationState.NOT_MUTATED,
                execution_started=True,
            )
        return EnterpriseBackendResult(
            EnterpriseOutcome.BROWSER_ERROR,
            0.1,
            "browser startup failed",
            mutation_state=MutationState.NOT_MUTATED,
            execution_started=True,
        )

    monkeypatch.setattr(web_module, "publish", publish)
    monkeypatch.setattr(web_module, "wait_for_browser_exit", wait_for_browser_exit)
    monkeypatch.setattr(web_module, "stop_apache", stop_apache)
    monkeypatch.setattr(
        web_module,
        "remove_generated_web_test_artifacts",
        remove_generated_web_test_artifacts,
    )
    monkeypatch.setattr(web_module, "restore_run_owned_web_runtime", lambda runtime, pinned: True)
    monkeypatch.setattr(web_module, "normalize_web_execution", normalize)
    return counters


@pytest.mark.asyncio
async def test_cleanup_confirmed_gpu_startup_failure_retries_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_runtime(monkeypatch)
    runner = _Runner([_browser_failure(), _success()])
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert result.outcome is EnterpriseOutcome.PASSED
    assert result.cleanup_confirmed
    assert len(runner.calls) == 2
    assert counters["publish"] == 1
    assert counters["wait"] == 2
    assert counters["artifact"] == 2
    first_timeout = runner.calls[0].timeout_seconds
    second_timeout = runner.calls[1].timeout_seconds
    assert first_timeout is not None
    assert second_timeout is not None
    assert second_timeout <= first_timeout


@pytest.mark.asyncio
async def test_second_gpu_startup_failure_is_final_without_retry_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_runtime(monkeypatch)
    runner = _Runner([_browser_failure(), _browser_failure()])
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert result.outcome is EnterpriseOutcome.BROWSER_ERROR
    assert len(runner.calls) == 2
    assert counters["publish"] == 1


@pytest.mark.asyncio
async def test_unconfirmed_browser_cleanup_blocks_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_runtime(monkeypatch, wait_results=[False, True])
    runner = _Runner([_browser_failure()])
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert result.outcome is EnterpriseOutcome.BROWSER_ERROR
    assert not result.cleanup_confirmed
    assert len(runner.calls) == 1
    assert counters["wait"] == 2
    assert counters["publish"] == 1


@pytest.mark.asyncio
async def test_artifact_cleanup_failure_blocks_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_runtime(monkeypatch, artifact_results=[False, True])
    runner = _Runner([_browser_failure()])
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert result.outcome is EnterpriseOutcome.BROWSER_ERROR
    assert not result.cleanup_confirmed
    assert len(runner.calls) == 1
    assert counters["artifact"] == 2


@pytest.mark.asyncio
async def test_cancellation_between_attempts_prevents_second_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_runtime(monkeypatch)
    cancellation = _Cancellation()
    runner = _Runner(
        [_browser_failure()],
        cancellation=cancellation,
        cancel_after_call=1,
    )
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    result = await backend.run(
        _scenario(),
        OperationControls(timeout_seconds=30.0, cancellation=cancellation),
    )

    assert result.outcome is EnterpriseOutcome.CANCELLED
    assert len(runner.calls) == 1
    assert counters["publish"] == 1


@pytest.mark.asyncio
async def test_deadline_exhaustion_between_attempts_prevents_second_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_runtime(monkeypatch)
    runner = _Runner([_browser_failure()])
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))
    times = iter((0.0, 0.0, 31.0))
    monkeypatch.setattr(web_module, "perf_counter", lambda: next(times))

    result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert result.outcome is EnterpriseOutcome.TIMEOUT
    assert len(runner.calls) == 1
    assert counters["publish"] == 1


@pytest.mark.asyncio
async def test_non_startup_browser_or_assertion_failures_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _patch_runtime(monkeypatch)
    incomplete = _browser_failure("GPU process launch failed: error_code=63")
    runner = _Runner([incomplete])
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    browser_result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert browser_result.outcome is EnterpriseOutcome.BROWSER_ERROR
    assert len(runner.calls) == 1

    _patch_runtime(monkeypatch)
    assertion_runner = _Runner([TreeProcessOutcome(started=True, exit_code=1, stderr="assertion")])
    assertion_backend = Cc1cWebTestBackend(
        _settings(tmp_path),
        runner=cast(WindowsOwnedTreeRunner, assertion_runner),
    )

    assertion_result = await assertion_backend.run(
        _scenario(),
        OperationControls(timeout_seconds=30.0),
    )

    assert assertion_result.outcome is EnterpriseOutcome.ASSERTION_FAILED
    assert len(assertion_runner.calls) == 1
