from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from tools.onec import OperationControls

_MAX_CAPTURE_CHARS = 8192
_MAX_PROTOCOL_CAPTURE_CHARS = 1024 * 1024


@dataclass(frozen=True, slots=True)
class TreeProcessOutcome:
    started: bool
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    termination_confirmed: bool = True
    stdout_complete: str | None = None
    stdout_complete_truncated: bool = False


@dataclass(frozen=True, slots=True)
class _OwnedLaunch:
    executable: Path
    arguments: tuple[str, ...]
    job_name: str | None = None
    ready_path: Path | None = None
    go_path: Path | None = None


class WindowsOwnedTreeRunner:
    """Run an exact child; on Windows interruptions terminate its owned Job Object."""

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

        launch = _owned_launch(executable, arguments)
        started = perf_counter()
        try:
            process = await asyncio.create_subprocess_exec(
                str(launch.executable),
                *launch.arguments,
                cwd=str(cwd) if cwd is not None else None,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=dict(env) if env is not None else None,
            )
        except (OSError, ValueError) as exc:
            _remove_markers(launch)
            return TreeProcessOutcome(started=False, exit_code=None, stderr=str(exc))

        communicate: asyncio.Task[tuple[bytes, bytes]] | None = None
        try:
            if launch.ready_path is not None:
                early = await self._start_windows_target(process, launch, controls, started, limit)
                if early is not None:
                    stdout, stderr = await process.communicate()
                    return self._outcome(
                        process.returncode,
                        stdout,
                        stderr,
                        timed_out=early == "timeout",
                        cancelled=early == "cancelled",
                        termination_confirmed=process.returncode is not None,
                    )

            communicate = asyncio.create_task(process.communicate(stdin))
            while not communicate.done():
                if controls.cancellation is not None and controls.cancellation.is_cancelled:
                    return await self._interrupted(process, communicate, launch, cancelled=True)
                if perf_counter() - started >= limit:
                    return await self._interrupted(process, communicate, launch, timed_out=True)
                await asyncio.wait({communicate}, timeout=self._poll_seconds)
            stdout, stderr = await communicate
            return self._outcome(process.returncode, stdout, stderr)
        except asyncio.CancelledError:
            return await self._cancelled(process, communicate, launch)
        finally:
            _remove_markers(launch)

    async def _start_windows_target(
        self,
        process: asyncio.subprocess.Process,
        launch: _OwnedLaunch,
        controls: OperationControls,
        started: float,
        limit: float,
    ) -> str | None:
        assert launch.ready_path is not None and launch.go_path is not None
        while not launch.ready_path.is_file():
            if process.returncode is not None:
                return "startup-failed"
            if controls.cancellation is not None and controls.cancellation.is_cancelled:
                process.kill()
                return "cancelled"
            elapsed = perf_counter() - started
            if elapsed >= limit:
                process.kill()
                return "timeout"
            if elapsed >= min(limit, 10.0):
                process.kill()
                return "startup-failed"
            try:
                await asyncio.wait_for(process.wait(), timeout=self._poll_seconds)
            except TimeoutError:
                pass
        try:
            descriptor = os.open(
                launch.go_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            os.close(descriptor)
        except OSError:
            process.kill()
            return "startup-failed"
        return None

    async def _cancelled(
        self,
        process: asyncio.subprocess.Process,
        communicate: asyncio.Task[tuple[bytes, bytes]] | None,
        launch: _OwnedLaunch,
    ) -> TreeProcessOutcome:
        if communicate is None:
            communicate = asyncio.create_task(process.communicate())
            target_may_exist = launch.go_path is not None and launch.go_path.is_file()
            if not target_may_exist:
                if process.returncode is None:
                    try:
                        process.kill()
                    except (ProcessLookupError, OSError):
                        pass
                stdout, stderr = await communicate
                return self._outcome(
                    process.returncode,
                    stdout,
                    stderr,
                    cancelled=True,
                    termination_confirmed=process.returncode is not None,
                )
        cleanup = asyncio.create_task(self._stop_owned(process, communicate, launch))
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

    async def _interrupted(
        self,
        process: asyncio.subprocess.Process,
        communicate: asyncio.Task[tuple[bytes, bytes]],
        launch: _OwnedLaunch,
        *,
        timed_out: bool = False,
        cancelled: bool = False,
    ) -> TreeProcessOutcome:
        stdout, stderr, confirmed = await self._stop_owned(process, communicate, launch)
        return self._outcome(
            process.returncode,
            stdout,
            stderr,
            timed_out=timed_out,
            cancelled=cancelled,
            termination_confirmed=confirmed,
        )

    async def _stop_owned(
        self,
        process: asyncio.subprocess.Process,
        communicate: asyncio.Task[tuple[bytes, bytes]],
        launch: _OwnedLaunch,
    ) -> tuple[bytes, bytes, bool]:
        confirmed = True
        if launch.job_name is not None:
            from ._windows_job import terminate_named_job

            try:
                confirmed = await asyncio.to_thread(terminate_named_job, launch.job_name, 10.0)
            except OSError:
                confirmed = False
            if not confirmed and process.returncode is None:
                try:
                    process.kill()
                except (ProcessLookupError, OSError):
                    pass
        elif process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            except OSError:
                confirmed = False
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.shield(communicate), timeout=10.0)
            return stdout, stderr, confirmed and process.returncode is not None
        except TimeoutError:
            communicate.cancel()
            try:
                await communicate
            except asyncio.CancelledError:
                pass
            return b"", b"", False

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
        stdout_text = stdout.decode("utf-8", errors="replace")
        stderr_text = stderr.decode("utf-8", errors="replace")
        stdout_complete_truncated = len(stdout_text) > _MAX_PROTOCOL_CAPTURE_CHARS
        stdout_complete = stdout_text[:_MAX_PROTOCOL_CAPTURE_CHARS]
        return TreeProcessOutcome(
            started=True,
            exit_code=exit_code,
            stdout=_tail_text(stdout_text, self._capture_chars),
            stderr=_tail_text(stderr_text, self._capture_chars),
            timed_out=timed_out,
            cancelled=cancelled,
            termination_confirmed=termination_confirmed,
            stdout_complete=stdout_complete,
            stdout_complete_truncated=stdout_complete_truncated,
        )


def _owned_launch(executable: Path, arguments: tuple[str, ...]) -> _OwnedLaunch:
    if os.name != "nt":
        return _OwnedLaunch(executable, arguments)
    token = uuid4().hex
    job_name = f"onec-ai-enterprise-{token}"
    temp_root = Path(tempfile.gettempdir())
    ready = temp_root / f"{job_name}.ready"
    go = temp_root / f"{job_name}.go"
    wrapper = Path(__file__).with_name("_windows_job.py")
    return _OwnedLaunch(
        Path(sys.executable),
        (str(wrapper), job_name, str(ready), str(go), str(executable), *arguments),
        job_name,
        ready,
        go,
    )


def _remove_markers(launch: _OwnedLaunch) -> None:
    for path in (launch.ready_path, launch.go_path):
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _timeout_seconds(controls: OperationControls) -> float:
    limits: list[float] = []
    if controls.timeout_seconds is not None:
        limits.append(controls.timeout_seconds)
    if controls.deadline is not None:
        from datetime import UTC, datetime

        limits.append((controls.deadline - datetime.now(UTC)).total_seconds())
    return max(0.0, min(limits))


def _tail_text(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[-max_chars:]
