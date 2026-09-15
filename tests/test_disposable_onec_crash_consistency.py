from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from integrations.disposable_onec import DisposableOneCEnvironment
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tests.test_disposable_onec import _Runner, _settings, _Updater
from tools.onec import OperationControls


class _CancelledRunner:
    async def run(
        self,
        _request: ProcessRequest,
        _controls: OperationControls,
    ) -> ProcessOutcome:
        return ProcessOutcome(True, None, 0.01, cancelled=True)


@pytest.mark.asyncio
async def test_owned_infobase_without_completed_bootstrap_marker_is_recreated(
    tmp_path: Path,
) -> None:
    runner = _Runner()
    settings = _settings(tmp_path)
    environment = DisposableOneCEnvironment(
        settings,
        runner=runner,
        cli_factory=lambda _settings: _Updater(),
    )
    run = settings.run_root
    run.mkdir()
    (run / ".onec-ai-disposable-test").write_text(
        "onec-ai-disposable-test-v1\n",
        encoding="ascii",
    )
    infobase = run / "infobase"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"partial-bootstrap")
    stale = run / "stale-before-load.txt"
    stale.write_text("must not survive", encoding="utf-8")

    created = await environment.ensure(OperationControls(timeout_seconds=30))

    assert created is True
    assert not stale.exists()
    assert (run / ".onec-ai-ready").read_text(encoding="ascii") == (
        "onec-ai-disposable-test-ready-v3:base-checkconfig\n"
    )
    assert [item.arguments[0] for item in runner.requests] == ["CREATEINFOBASE", "DESIGNER"]
    environment.cleanup()


@pytest.mark.asyncio
async def test_bootstrap_process_cancellation_propagates_after_owned_cleanup(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    environment = DisposableOneCEnvironment(
        settings,
        runner=_CancelledRunner(),
        cli_factory=lambda _settings: _Updater(),
    )

    with pytest.raises(asyncio.CancelledError):
        await environment.ensure(OperationControls(timeout_seconds=30))

    assert not settings.run_root.exists()
