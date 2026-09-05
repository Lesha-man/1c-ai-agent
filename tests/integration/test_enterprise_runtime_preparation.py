from __future__ import annotations

from pathlib import Path

import pytest

from integrations.enterprise import (
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise._types import EnterpriseBackendResult, EnterpriseOutcome
from integrations.enterprise.local_backend import LocalCc1cWebTestBackend
from tools.onec import FailureKind, OperationControls, OperationStatus
from tools.onec import TestScenarioId as ScenarioId


class _PreparableBackend:
    def __init__(self, preparation: EnterpriseBackendResult | None = None) -> None:
        self.preparation = preparation
        self.prepare_timeouts: list[float | None] = []
        self.run_timeouts: list[float | None] = []

    def availability_reason(self) -> str | None:
        return None

    async def prepare_runtime(self, controls: OperationControls) -> EnterpriseBackendResult | None:
        self.prepare_timeouts.append(controls.timeout_seconds)
        return self.preparation

    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult:
        del scenario
        self.run_timeouts.append(controls.timeout_seconds)
        return EnterpriseBackendResult(
            EnterpriseOutcome.TIMEOUT,
            0.1,
            "scenario timed out",
        )

    async def close(self) -> None:
        pass


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=ScenarioId("fixture.runtime-budget"),
        name="Runtime budget fixture",
        steps=(AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),),
        timeout_seconds=120.0,
    )


@pytest.mark.asyncio
async def test_enterprise_runtime_preparation_uses_outer_operation_budget(
    tmp_path: Path,
) -> None:
    item = _scenario()
    backend = _PreparableBackend()
    adapter = EnterpriseAcceptanceAdapter((item,), backend, evidence_root=tmp_path)

    result = await adapter.run_test(
        item.scenario_id,
        OperationControls(timeout_seconds=180.0),
    )

    assert backend.prepare_timeouts == [180.0]
    assert backend.run_timeouts == [120.0]
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.TIMEOUT


@pytest.mark.asyncio
async def test_enterprise_runtime_preparation_consumes_outer_operation_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter((10.0, 80.0))
    monkeypatch.setattr(
        "integrations.enterprise.adapter.perf_counter",
        lambda: next(clock),
    )
    item = _scenario()
    backend = _PreparableBackend()
    adapter = EnterpriseAcceptanceAdapter((item,), backend, evidence_root=tmp_path)

    result = await adapter.run_test(
        item.scenario_id,
        OperationControls(timeout_seconds=180.0),
    )

    assert backend.prepare_timeouts == [180.0]
    assert backend.run_timeouts == [110.0]
    assert result.status is OperationStatus.FAILED
    assert result.duration_seconds == pytest.approx(70.1)


@pytest.mark.asyncio
async def test_enterprise_runtime_preparation_exhausts_outer_operation_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter((10.0, 191.0))
    monkeypatch.setattr(
        "integrations.enterprise.adapter.perf_counter",
        lambda: next(clock),
    )
    item = _scenario()
    backend = _PreparableBackend()
    adapter = EnterpriseAcceptanceAdapter((item,), backend, evidence_root=tmp_path)

    result = await adapter.run_test(
        item.scenario_id,
        OperationControls(timeout_seconds=180.0),
    )

    assert backend.prepare_timeouts == [180.0]
    assert backend.run_timeouts == []
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.TIMEOUT
    assert result.duration_seconds == pytest.approx(181.0)


@pytest.mark.asyncio
async def test_enterprise_runtime_preparation_failure_stops_before_scenario(
    tmp_path: Path,
) -> None:
    item = _scenario()
    backend = _PreparableBackend(
        EnterpriseBackendResult(
            EnterpriseOutcome.TIMEOUT,
            179.0,
            "runtime bootstrap timed out",
        )
    )
    adapter = EnterpriseAcceptanceAdapter((item,), backend, evidence_root=tmp_path)

    result = await adapter.run_test(
        item.scenario_id,
        OperationControls(timeout_seconds=180.0),
    )

    assert backend.prepare_timeouts == [180.0]
    assert backend.run_timeouts == []
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is FailureKind.TIMEOUT


@pytest.mark.asyncio
async def test_cached_enterprise_preparation_creates_evidence_root_before_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "run"
    infobase = run_root / "infobase"
    infobase.mkdir(parents=True)
    (infobase / "1Cv8.1CD").write_bytes(b"db")
    (run_root / ".onec-ai-disposable-test").write_text(
        "onec-ai-disposable-test-v1\n",
        encoding="utf-8",
    )
    evidence = tmp_path / "evidence" / "enterprise"
    backend = LocalCc1cWebTestBackend(
        run_root=run_root,
        infobase_path=infobase,
        evidence_root=evidence,
        python_executable=tmp_path / "python.exe",
        onec_bin=tmp_path / "onec-bin",
        prepare_script=tmp_path / "prepare.ps1",
    )
    monkeypatch.setattr(
        "integrations.enterprise.local_backend._bootstrap_complete",
        lambda _run_root: True,
    )

    result = await backend._ensure_prepared(
        OperationControls(timeout_seconds=30.0),
        0.0,
    )

    assert result is None
    assert evidence.is_dir()
