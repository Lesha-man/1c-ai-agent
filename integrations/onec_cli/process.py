from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Protocol

from tools.onec import OperationControls


class ProcessStartupError(RuntimeError):
    """The owned platform process could not be started."""


@dataclass(frozen=True, slots=True)
class ProcessRequest:
    executable: Path
    arguments: tuple[str, ...]
    cwd: Path | None = None

    def __post_init__(self) -> None:
        if not self.arguments:
            raise ValueError("process request requires semantic arguments")
        if any("\x00" in argument for argument in self.arguments):
            raise ValueError("process arguments must not contain NUL")


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    started: bool
    exit_code: int | None
    duration_seconds: float
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    termination_confirmed: bool = True


class ProcessRunner(Protocol):
    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome: ...


class AsyncOwnedProcessRunner:
    """Run one owned process without shell parsing or global 1C process management."""

    def __init__(
        self,
        *,
        poll_interval_seconds: float = 0.05,
        termination_grace_seconds: float = 5.0,
        capture_limit_chars: int = 8192,
    ) -> None:
        if poll_interval_seconds <= 0 or termination_grace_seconds <= 0:
            raise ValueError("process polling and termination grace must be positive")
        if capture_limit_chars < 1:
            raise ValueError("capture_limit_chars must be positive")
        self._poll_interval_seconds = poll_interval_seconds
        self._termination_grace_seconds = termination_grace_seconds
        self._capture_limit_chars = capture_limit_chars

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        started_at = perf_counter()
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return ProcessOutcome(
                started=False,
                exit_code=None,
                duration_seconds=0.0,
                cancelled=True,
            )

        limit_seconds = _effective_limit_seconds(controls)
        if limit_seconds <= 0:
            return ProcessOutcome(
                started=False,
                exit_code=None,
                duration_seconds=0.0,
                timed_out=True,
            )

        try:
            process = await asyncio.create_subprocess_exec(
                str(request.executable),
                *request.arguments,
                cwd=str(request.cwd) if request.cwd is not None else None,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError) as exc:
            raise ProcessStartupError(str(exc)) from exc

        communicate = asyncio.create_task(process.communicate())
        try:
            while not communicate.done():
                if controls.cancellation is not None and controls.cancellation.is_cancelled:
                    stdout, stderr, terminated = await self._stop_owned(process, communicate)
                    return self._outcome(
                        started_at,
                        process.returncode,
                        stdout,
                        stderr,
                        cancelled=True,
                        termination_confirmed=terminated,
                    )

                remaining = limit_seconds - (perf_counter() - started_at)
                if remaining <= 0:
                    stdout, stderr, terminated = await self._stop_owned(process, communicate)
                    return self._outcome(
                        started_at,
                        process.returncode,
                        stdout,
                        stderr,
                        timed_out=True,
                        termination_confirmed=terminated,
                    )
                await asyncio.wait(
                    {communicate},
                    timeout=min(self._poll_interval_seconds, remaining),
                )

            stdout, stderr = await communicate
            return self._outcome(started_at, process.returncode, stdout, stderr)
        except asyncio.CancelledError:
            # Task.cancel() is another cancellation boundary, distinct from the contract token.
            # Normalize it only after the exact child owned by this runner has been killed and
            # awaited, so UpdateDBCfg can report unknown mutation state through the adapter.
            stdout, stderr, terminated = await self._stop_owned_after_task_cancel(
                process,
                communicate,
            )
            return self._outcome(
                started_at,
                process.returncode,
                stdout,
                stderr,
                cancelled=True,
                termination_confirmed=terminated,
            )

    async def _stop_owned_after_task_cancel(
        self,
        process: asyncio.subprocess.Process,
        communicate: asyncio.Task[tuple[bytes, bytes]],
    ) -> tuple[bytes, bytes, bool]:
        cleanup = asyncio.create_task(self._stop_owned(process, communicate))
        while True:
            try:
                return await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                # Repeated caller cancellation must not interrupt owned-child cleanup.
                if cleanup.done():
                    return cleanup.result()

    async def _stop_owned(
        self,
        process: asyncio.subprocess.Process,
        communicate: asyncio.Task[tuple[bytes, bytes]],
    ) -> tuple[bytes, bytes, bool]:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        if communicate.cancelled():
            try:
                await asyncio.wait_for(
                    process.wait(),
                    timeout=self._termination_grace_seconds,
                )
            except TimeoutError:
                return b"", b"", process.returncode is not None
            return b"", b"", True
        try:
            stdout, stderr = await asyncio.wait_for(
                asyncio.shield(communicate),
                timeout=self._termination_grace_seconds,
            )
            return stdout, stderr, True
        except TimeoutError:
            communicate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await communicate
            return b"", b"", process.returncode is not None

    def _outcome(
        self,
        started_at: float,
        exit_code: int | None,
        stdout: bytes,
        stderr: bytes,
        *,
        timed_out: bool = False,
        cancelled: bool = False,
        termination_confirmed: bool = True,
    ) -> ProcessOutcome:
        return ProcessOutcome(
            started=True,
            exit_code=exit_code,
            duration_seconds=max(0.0, perf_counter() - started_at),
            stdout=_decode_tail(stdout, self._capture_limit_chars),
            stderr=_decode_tail(stderr, self._capture_limit_chars),
            timed_out=timed_out,
            cancelled=cancelled,
            termination_confirmed=termination_confirmed,
        )


def _effective_limit_seconds(controls: OperationControls) -> float:
    limits: list[float] = []
    if controls.timeout_seconds is not None:
        limits.append(controls.timeout_seconds)
    if controls.deadline is not None:
        limits.append((controls.deadline - datetime.now(UTC)).total_seconds())
    return min(limits)


def _decode_tail(data: bytes, max_chars: int) -> str:
    text = data.decode("utf-8", errors="replace")
    return text if len(text) <= max_chars else text[-max_chars:]
