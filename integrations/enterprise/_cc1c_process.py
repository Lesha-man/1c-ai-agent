from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from tools.onec import OperationControls

_MAX_CAPTURE_CHARS = 8192


@dataclass(frozen=True, slots=True)
class TreeProcessOutcome:
    started: bool
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    termination_confirmed: bool = True


class WindowsOwnedTreeRunner:
    """Run one exact child and terminate that PID tree on timeout/cancellation."""

    def __init__(
        self, *, poll_seconds: float = 0.05, capture_chars: int = _MAX_CAPTURE_CHARS
    ) -> None:
        if poll_seconds <= 0 or capture_chars <= 0:
            raise ValueError("runner bounds must be positive")
        self._poll_seconds = poll_seconds
        self._capture_chars = capture_chars

    async def run(
        self,
        executable: Path,
        arguments: tuple[str, ...],
        controls: OperationControls,
        *,
        cwd: Path | None = None,
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
    ) -> TreeProcessOutcome:
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return TreeProcessOutcome(started=False, exit_code=None, cancelled=True)
        limit = _timeout_seconds(controls)
        if limit <= 0:
            return TreeProcessOutcome(started=False, exit_code=None, timed_out=True)
        try:
            process = await asyncio.create_subprocess_exec(
                str(executable),
                *arguments,
                cwd=str(cwd) if cwd is not None else None,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=dict(env) if env is not None else None,
            )
        except (OSError, ValueError) as exc:
            return TreeProcessOutcome(started=False, exit_code=None, stderr=str(exc))
        communicate = asyncio.create_task(process.communicate(stdin))
        started = perf_counter()
        try:
            while not communicate.done():
                if controls.cancellation is not None and controls.cancellation.is_cancelled:
                    stdout, stderr, confirmed = await self._stop_tree(process, communicate)
                    return self._outcome(
                        process.returncode,
                        stdout,
                        stderr,
                        cancelled=True,
                        termination_confirmed=confirmed,
                    )
                if perf_counter() - started >= limit:
                    stdout, stderr, confirmed = await self._stop_tree(process, communicate)
                    return self._outcome(
                        process.returncode,
                        stdout,
                        stderr,
                        timed_out=True,
                        termination_confirmed=confirmed,
                    )
                await asyncio.wait({communicate}, timeout=self._poll_seconds)
            stdout, stderr = await communicate
            return self._outcome(process.returncode, stdout, stderr)
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(self._stop_tree(process, communicate))
            while True:
                try:
                    stdout, stderr, confirmed = await asyncio.shield(cleanup)
                    return self._outcome(
                        process.returncode,
                        stdout,
                        stderr,
                        cancelled=True,
                        termination_confirmed=confirmed,
                    )
                except asyncio.CancelledError:
                    if cleanup.done():
                        stdout, stderr, confirmed = cleanup.result()
                        return self._outcome(
                            process.returncode,
                            stdout,
                            stderr,
                            cancelled=True,
                            termination_confirmed=confirmed,
                        )

    async def _stop_tree(
        self,
        process: asyncio.subprocess.Process,
        communicate: asyncio.Task[tuple[bytes, bytes]],
    ) -> tuple[bytes, bytes, bool]:
        if process.returncode is None:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill.exe",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=10.0)
                tree_confirmed = killer.returncode == 0
                if not tree_confirmed and process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
            except (OSError, TimeoutError):
                tree_confirmed = False
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        else:
            tree_confirmed = True
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.shield(communicate), timeout=10.0)
            return stdout, stderr, tree_confirmed and process.returncode is not None
        except TimeoutError:
            communicate.cancel()
            try:
                await communicate
            except asyncio.CancelledError:
                pass
            return b"", b"", tree_confirmed and process.returncode is not None

    def _outcome(
        self,
        exit_code: int | None,
        stdout: bytes,
        stderr: bytes,
        *,
        timed_out: bool = False,
        cancelled: bool = False,
        termination_confirmed: bool = True,
    ) -> TreeProcessOutcome:
        return TreeProcessOutcome(
            started=True,
            exit_code=exit_code,
            stdout=_tail(stdout, self._capture_chars),
            stderr=_tail(stderr, self._capture_chars),
            timed_out=timed_out,
            cancelled=cancelled,
            termination_confirmed=termination_confirmed,
        )


def _timeout_seconds(controls: OperationControls) -> float:
    limits: list[float] = []
    if controls.timeout_seconds is not None:
        limits.append(controls.timeout_seconds)
    if controls.deadline is not None:
        from datetime import UTC, datetime

        limits.append((controls.deadline - datetime.now(UTC)).total_seconds())
    return max(0.0, min(limits))


def _tail(data: bytes, max_chars: int) -> str:
    text = data.decode("utf-8", errors="replace")
    return text if len(text) <= max_chars else text[-max_chars:]
