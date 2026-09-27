from __future__ import annotations

import asyncio
import shutil
import threading
from pathlib import Path

import pytest

from integrations import disposable_onec as disposable_onec_module
from integrations.disposable_onec import (
    DisposableOneCEnvironment,
    DisposableOneCError,
    DisposableOneCSettings,
)
from integrations.onec_cli import ConfigurationCheckProfile, OneCCliSettings
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tests.test_disposable_onec import _Updater
from tools.onec import OperationControls


class _Runner:
    def __init__(self, *, fail_support: bool = False) -> None:
        self.fail_support = fail_support
        self.requests: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        arguments = request.arguments
        result_path = Path(arguments[arguments.index("/DumpResult") + 1])
        result_path.parent.mkdir(parents=True, exist_ok=True)
        failed = self.fail_support and "/ManageCfgSupport" in arguments
        result_path.write_text("1" if failed else "0", encoding="utf-8")
        return ProcessOutcome(True, 1 if failed else 0, 0.01)


def _settings(tmp_path: Path) -> DisposableOneCSettings:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    source = tmp_path / "source"
    source.mkdir()
    (source / "Configuration.xml").write_text("<MetaDataObject/>", encoding="utf-8")
    return DisposableOneCSettings(
        executable,
        source,
        tmp_path / "run",
        tmp_path / "evidence",
    )


def _baseline(tmp_path: Path) -> Path:
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "1Cv8.1CD").write_bytes(b"trusted-baseline")
    return baseline


@pytest.mark.asyncio
async def test_baseline_clone_disables_support_before_ready(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    baseline = _baseline(tmp_path)
    runner = _Runner()
    environment = DisposableOneCEnvironment(
        settings,
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )

    created = await environment.clone_from_baseline(
        baseline,
        OperationControls(timeout_seconds=30),
    )

    assert created is True
    assert len(runner.requests) == 1
    arguments = runner.requests[0].arguments
    assert arguments[:7] == (
        "DESIGNER",
        "/F",
        str(environment.infobase_path),
        "/ManageCfgSupport",
        "-disableSupport",
        "-force",
        "/DisableStartupDialogs",
    )
    assert (baseline / "1Cv8.1CD").read_bytes() == b"trusted-baseline"
    assert (environment.infobase_path / "1Cv8.1CD").read_bytes() == b"trusted-baseline"


@pytest.mark.asyncio
async def test_baseline_clone_uses_configured_check_profile(tmp_path: Path) -> None:
    base = _settings(tmp_path)
    settings = DisposableOneCSettings(
        base.onec_executable,
        base.source_root,
        base.run_root,
        base.evidence_root,
        configuration_check_profile=ConfigurationCheckProfile.SERVER,
    )
    baseline = _baseline(tmp_path)
    captured: list[OneCCliSettings] = []

    def cli_factory(cli_settings: OneCCliSettings) -> _Updater:
        captured.append(cli_settings)
        return _Updater()

    environment = DisposableOneCEnvironment(
        settings,
        runner=_Runner(),
        cli_factory=cli_factory,
    )

    created = await environment.clone_from_baseline(
        baseline,
        OperationControls(timeout_seconds=30),
    )

    assert created is True
    assert len(captured) == 1
    assert captured[0].configuration_check_profile is ConfigurationCheckProfile.SERVER


@pytest.mark.asyncio
async def test_baseline_clone_forwards_operation_timeout_to_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    baseline = _baseline(tmp_path)
    runner = _Runner()
    environment = DisposableOneCEnvironment(
        settings,
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )
    observed: list[tuple[float | None, bool]] = []

    def observed_copy(
        source: Path,
        destination: Path,
        *,
        controls: OperationControls,
        local_cancel: threading.Event,
    ) -> None:
        observed.append((controls.timeout_seconds, local_cancel.is_set()))
        shutil.copytree(source, destination, symlinks=False)

    monkeypatch.setattr(disposable_onec_module, "_copy_tree_fast", observed_copy)

    created = await environment.clone_from_baseline(
        baseline,
        OperationControls(timeout_seconds=17.5),
    )

    assert created is True
    assert observed == [(17.5, False)]


@pytest.mark.asyncio
async def test_baseline_clone_cancellation_waits_for_copy_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    baseline = _baseline(tmp_path)
    environment = DisposableOneCEnvironment(settings, runner=_Runner())
    entered = threading.Event()
    stopped = threading.Event()

    def blocking_copy(
        source: Path,
        destination: Path,
        *,
        controls: OperationControls,
        local_cancel: threading.Event,
    ) -> None:
        del source, destination, controls
        entered.set()
        while not local_cancel.wait(0.01):
            pass
        stopped.set()
        raise asyncio.CancelledError("copy cancelled")

    monkeypatch.setattr(disposable_onec_module, "_copy_tree_fast", blocking_copy)
    task = asyncio.create_task(
        environment.clone_from_baseline(
            baseline,
            OperationControls(timeout_seconds=30),
        )
    )

    assert await asyncio.to_thread(entered.wait, 1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped.is_set()
    assert not settings.run_root.exists()


@pytest.mark.asyncio
async def test_baseline_clone_cleans_up_when_support_disable_fails(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    baseline = _baseline(tmp_path)
    runner = _Runner(fail_support=True)
    environment = DisposableOneCEnvironment(settings, runner=runner)

    with pytest.raises(DisposableOneCError, match="disable-support"):
        await environment.clone_from_baseline(
            baseline,
            OperationControls(timeout_seconds=30),
        )

    assert not settings.run_root.exists()
    assert (baseline / "1Cv8.1CD").read_bytes() == b"trusted-baseline"
