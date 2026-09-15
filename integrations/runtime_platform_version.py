from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path

from tools.onec import DEFAULT_CONTROLS, OperationControls

from .onec_cli.process import (
    AsyncOwnedProcessRunner,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)

_PLATFORM_BUILD = re.compile(r"(?P<build>\d+\.\d+\.\d+(?:\.\d+)?)")
_VERSION_ATTEST_TIMEOUT_SECONDS = 30.0


class PlatformVersionAttestationError(RuntimeError):
    """The configured 1C executable version could not be attested safely."""


async def attest_onec_platform_build(
    executable: Path,
    controls: OperationControls = DEFAULT_CONTROLS,
    *,
    runner: ProcessRunner | None = None,
) -> str:
    """Attest the exact normalized 1C executable file build."""

    try:
        resolved = executable.resolve(strict=True)
    except OSError as exc:
        raise PlatformVersionAttestationError(
            "cannot resolve configured 1C executable for version attestation"
        ) from exc
    if not _is_windows_runtime():
        raise PlatformVersionAttestationError(
            "exact 1C platform version attestation requires the Windows 1C runtime"
        )
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        raise PlatformVersionAttestationError(
            "PowerShell is unavailable for exact 1C platform version attestation"
        )

    literal = str(resolved).replace("'", "''")
    request = ProcessRequest(
        Path(powershell),
        (
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-Item -LiteralPath '{literal}').VersionInfo.FileVersion",
        ),
    )
    try:
        outcome = await (runner or AsyncOwnedProcessRunner()).run(
            request,
            _attestation_controls(controls),
        )
    except ProcessStartupError as exc:
        raise PlatformVersionAttestationError(
            "cannot start PowerShell for exact 1C platform version attestation"
        ) from exc
    if outcome.cancelled:
        raise asyncio.CancelledError
    if outcome.timed_out:
        raise PlatformVersionAttestationError(
            "exact 1C platform version attestation exceeded the runtime deadline"
        )
    if not outcome.termination_confirmed:
        raise PlatformVersionAttestationError(
            "exact 1C platform version attestation process termination is unconfirmed"
        )
    value = outcome.stdout.strip()
    match = _PLATFORM_BUILD.search(value)
    if outcome.exit_code != 0 or match is None:
        raise PlatformVersionAttestationError("cannot attest installed 1C platform file version")
    return match.group("build")


async def attest_onec_platform_version(
    executable: Path,
    controls: OperationControls = DEFAULT_CONTROLS,
    *,
    runner: ProcessRunner | None = None,
) -> str:
    """Attest the 1C documentation version while preserving the existing 8.3.x contract."""

    build = await attest_onec_platform_build(executable, controls, runner=runner)
    return ".".join(build.split(".")[:3])


def _is_windows_runtime() -> bool:
    return os.name == "nt"


def _attestation_controls(controls: OperationControls) -> OperationControls:
    timeout = _VERSION_ATTEST_TIMEOUT_SECONDS
    if controls.timeout_seconds is not None:
        timeout = min(timeout, controls.timeout_seconds)
    return OperationControls(
        timeout_seconds=timeout,
        deadline=controls.deadline,
        cancellation=controls.cancellation,
    )


__all__ = [
    "PlatformVersionAttestationError",
    "attest_onec_platform_build",
    "attest_onec_platform_version",
]
