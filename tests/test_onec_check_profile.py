from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_cli import (
    ConfigurationCheckProfile,
    OneCCliAdapter,
    OneCCliSettings,
    ProcessOutcome,
    ProcessRequest,
    ProcessRunner,
    configuration_check_profile_for_source_origin,
)
from tools.onec import CapabilityName, OperationControls, OperationStatus


class RecordingRunner(ProcessRunner):
    def __init__(self) -> None:
        self.requests: list[ProcessRequest] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.requests.append(request)
        arguments = request.arguments
        log_path = Path(arguments[arguments.index("/Out") + 1])
        result_path = Path(arguments[arguments.index("/DumpResult") + 1])
        log_path.write_text("designer log", encoding="utf-8")
        result_path.write_text("0", encoding="utf-8")
        return ProcessOutcome(started=True, exit_code=0, duration_seconds=0.01)


def _settings(
    tmp_path: Path,
    *,
    profile: ConfigurationCheckProfile = ConfigurationCheckProfile.STRICT,
) -> OneCCliSettings:
    executable = tmp_path / "1c" / "1cv8.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"stub")
    infobase = tmp_path / "test-base"
    infobase.mkdir()
    (infobase / "1Cv8.1CD").write_bytes(b"stub")
    return OneCCliSettings(
        infobase_path=infobase,
        evidence_root=tmp_path / "evidence",
        executable=executable,
        disposable_test_infobase=True,
        configuration_check_profile=profile,
    )


def test_source_origin_profile_is_exact_and_fail_closed() -> None:
    assert (
        configuration_check_profile_for_source_origin("private-profile:owner-real-cf")
        is ConfigurationCheckProfile.SERVER
    )
    for origin in (
        "local-workspace",
        "private-profile:OWNER-REAL-CF",
        "private-profile:owner-real-cf ",
        "private-profile:owner-real-cf-extra",
    ):
        assert (
            configuration_check_profile_for_source_origin(origin)
            is ConfigurationCheckProfile.STRICT
        )


def test_settings_require_typed_profile(tmp_path: Path) -> None:
    executable = tmp_path / "1cv8.exe"
    executable.write_bytes(b"stub")
    infobase = tmp_path / "base"
    infobase.mkdir()

    with pytest.raises(ValueError, match="ConfigurationCheckProfile"):
        OneCCliSettings(
            infobase_path=infobase,
            evidence_root=tmp_path / "evidence",
            executable=executable,
            configuration_check_profile="server",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_default_check_profile_remains_strict(tmp_path: Path) -> None:
    runner = RecordingRunner()
    adapter = OneCCliAdapter(_settings(tmp_path), runner=runner)

    result = await adapter.check_configuration()

    assert result.status is OperationStatus.SUCCEEDED
    arguments = runner.requests[0].arguments
    assert arguments[arguments.index("/CheckConfig") + 1 : arguments.index("/Out")] == (
        "-ConfigLogIntegrity",
        "-Server",
    )
    limitation = adapter.capabilities().require(CapabilityName.CHECK_CONFIGURATION).limitations
    assert limitation == ("Designer /CheckConfig -ConfigLogIntegrity -Server",)


@pytest.mark.asyncio
async def test_server_profile_uses_server_only_designer_check(tmp_path: Path) -> None:
    runner = RecordingRunner()
    adapter = OneCCliAdapter(
        _settings(tmp_path, profile=ConfigurationCheckProfile.SERVER),
        runner=runner,
    )

    result = await adapter.check_configuration()

    assert result.status is OperationStatus.SUCCEEDED
    arguments = runner.requests[0].arguments
    assert arguments[arguments.index("/CheckConfig") + 1 : arguments.index("/Out")] == (
        "-Server",
    )
    assert "-ConfigLogIntegrity" not in arguments
    limitation = adapter.capabilities().require(CapabilityName.CHECK_CONFIGURATION).limitations
    assert limitation == ("Designer /CheckConfig -Server",)
