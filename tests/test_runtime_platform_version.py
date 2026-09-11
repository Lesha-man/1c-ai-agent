from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from integrations import runtime_platform_version
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from integrations.runtime_platform_version import (
    PlatformVersionAttestationError,
    attest_onec_platform_build,
    attest_onec_platform_version,
)
from tools.onec import OperationControls


@dataclass
class FakeProcessRunner:
    outcome: ProcessOutcome
    requests: list[ProcessRequest] = field(default_factory=list)
    controls: list[OperationControls] = field(default_factory=list)

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        self.requests.append(request)
        self.controls.append(controls)
        return self.outcome


def _windows_attestation_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"fixture")
    powershell = tmp_path / "powershell.exe"
    powershell.write_bytes(b"fixture")
    module_state = vars(runtime_platform_version)
    monkeypatch.setitem(module_state, "_is_windows_runtime", lambda: True)
    monkeypatch.setattr(
        module_state["shutil"],
        "which",
        lambda _: str(powershell),
    )
    return executable


@pytest.mark.asyncio
async def test_version_attestation_uses_owned_runner_with_bounded_controls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    executable = _windows_attestation_environment(monkeypatch, tmp_path)
    runner = FakeProcessRunner(
        ProcessOutcome(
            started=True,
            exit_code=0,
            duration_seconds=0.01,
            stdout="8.3.27.1644\r\n",
        )
    )

    version = await attest_onec_platform_version(
        executable,
        OperationControls(timeout_seconds=120.0),
        runner=runner,
    )

    assert version == "8.3.27"
    assert len(runner.requests) == 1
    assert runner.requests[0].executable.name == "powershell.exe"
    assert runner.controls[0].timeout_seconds == 30.0


@pytest.mark.asyncio
async def test_build_attestation_preserves_exact_file_build(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    executable = _windows_attestation_environment(monkeypatch, tmp_path)
    runner = FakeProcessRunner(
        ProcessOutcome(
            started=True,
            exit_code=0,
            duration_seconds=0.01,
            stdout="8.3.27.1644\r\n",
        )
    )

    build = await attest_onec_platform_build(executable, runner=runner)

    assert build == "8.3.27.1644"
    assert len(runner.requests) == 1


@pytest.mark.asyncio
async def test_version_attestation_propagates_owned_process_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    executable = _windows_attestation_environment(monkeypatch, tmp_path)
    runner = FakeProcessRunner(
        ProcessOutcome(
            started=True,
            exit_code=None,
            duration_seconds=0.01,
            cancelled=True,
        )
    )

    with pytest.raises(asyncio.CancelledError):
        await attest_onec_platform_version(executable, runner=runner)


@pytest.mark.asyncio
async def test_version_attestation_fails_closed_on_runtime_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    executable = _windows_attestation_environment(monkeypatch, tmp_path)
    runner = FakeProcessRunner(
        ProcessOutcome(
            started=True,
            exit_code=None,
            duration_seconds=0.01,
            timed_out=True,
        )
    )

    with pytest.raises(PlatformVersionAttestationError, match="runtime deadline"):
        await attest_onec_platform_version(executable, runner=runner)
