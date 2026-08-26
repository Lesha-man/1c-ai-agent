from __future__ import annotations

import hashlib
import io
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, cast

import pytest

import integrations.enterprise.cc1c_web as web_module
from integrations.enterprise import AcceptanceScenario, AcceptanceStep, AcceptanceStepKind
from integrations.enterprise._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner
from integrations.enterprise._cc1c_source import Cc1cWebTestSettings
from integrations.enterprise._types import EnterpriseBackendResult, EnterpriseOutcome
from integrations.enterprise.cc1c_web import Cc1cWebTestBackend
from scripts.ci import pinned_https_download as download
from tools.onec import MutationState, OperationControls
from tools.onec import TestScenarioId as ScenarioId

_GPU_FAILURE = (
    "[err] GPU process launch failed: error_code=63\n"
    "[err] The GPU process has crashed 6 time(s)\n"
    "[err] GPU process isn't usable. Goodbye.\n"
)
_CONTEXT_CLOSED_FAILURE = (
    _GPU_FAILURE + "browser.newContext: Target page, context or browser has been closed\n"
)


class _Runner:
    def __init__(self, outcomes: list[TreeProcessOutcome]) -> None:
        self._outcomes = list(outcomes)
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
        return self._outcomes.pop(0)


class _Response:
    def __init__(self, payload: bytes) -> None:
        self._stream = io.BytesIO(payload)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        return self._stream.read(size)

    def geturl(self) -> str:
        return "https://example.test/file.zip"


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.browser-transient-chain"),
        name="Browser transient chain",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
    )


def _settings(tmp_path: Path) -> Cc1cWebTestSettings:
    return cast(
        Cc1cWebTestSettings,
        SimpleNamespace(
            runtime_root=tmp_path / "runtime",
            cc_skills_root=tmp_path / "pinned",
            apache_root=tmp_path / "apache",
            evidence_root=tmp_path / "evidence",
            onec_bin=tmp_path / "onec",
            port=18080,
            publication_name="fixture",
        ),
    )


def _failure(stderr: str) -> TreeProcessOutcome:
    return TreeProcessOutcome(
        started=True,
        exit_code=0x80000003,
        stderr=stderr,
        termination_confirmed=True,
    )


def _patch_web_runtime(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counters = {"publish": 0, "wait": 0, "artifact": 0, "stop": 0}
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
        return True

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
        return True

    def normalize(
        settings: Cc1cWebTestSettings,
        scenario: AcceptanceScenario,
        started: float,
        execution: TreeProcessOutcome,
    ) -> EnterpriseBackendResult:
        del settings, scenario, started
        outcome = (
            EnterpriseOutcome.PASSED
            if execution.exit_code == 0
            else EnterpriseOutcome.BROWSER_ERROR
        )
        return EnterpriseBackendResult(
            outcome,
            0.1,
            "passed" if outcome is EnterpriseOutcome.PASSED else "browser startup failed",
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
async def test_gpu_then_context_closed_gets_one_final_cleanup_confirmed_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    counters = _patch_web_runtime(monkeypatch)
    runner = _Runner(
        [
            _failure(_GPU_FAILURE),
            _failure(_CONTEXT_CLOSED_FAILURE),
            TreeProcessOutcome(started=True, exit_code=0, stdout="structured-success"),
        ]
    )
    backend = Cc1cWebTestBackend(_settings(tmp_path), runner=cast(WindowsOwnedTreeRunner, runner))

    result = await backend.run(_scenario(), OperationControls(timeout_seconds=30.0))

    assert result.outcome is EnterpriseOutcome.PASSED
    assert result.cleanup_confirmed
    assert len(runner.calls) == 3
    assert counters == {"publish": 1, "wait": 3, "artifact": 3, "stop": 1}
    timeouts = [call.timeout_seconds for call in runner.calls]
    assert all(timeout is not None for timeout in timeouts)
    concrete_timeouts = [cast(float, timeout) for timeout in timeouts]
    assert concrete_timeouts == sorted(concrete_timeouts, reverse=True)


def test_pinned_download_retries_one_transient_open_inside_original_timeout_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"repository-pinned-retry"
    attempts = 0

    def urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError(TimeoutError("simulated connect timeout"))
        return _Response(payload)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(download, "sleep", lambda _seconds: None)
    destination = tmp_path / "artifact.zip"

    download.download_pinned_https(
        "https://example.test/file.zip",
        destination,
        hashlib.sha256(payload).hexdigest(),
        timeout_seconds=3.0,
    )

    assert attempts == 2
    assert destination.read_bytes() == payload
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []


def test_pinned_download_does_not_retry_http_status_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = 0

    def urlopen(*_args: Any, **_kwargs: Any) -> _Response:
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(
            "https://example.test/file.zip",
            503,
            "service unavailable",
            hdrs=Message(),
            fp=None,
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    destination = tmp_path / "artifact.zip"

    with pytest.raises(urllib.error.HTTPError):
        download.download_pinned_https(
            "https://example.test/file.zip",
            destination,
            "0" * 64,
            timeout_seconds=3.0,
        )

    assert attempts == 1
    assert not destination.exists()
    assert [item for item in tmp_path.iterdir() if item.name.startswith(".")] == []
