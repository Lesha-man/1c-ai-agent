from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Protocol
from uuid import uuid4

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
    stdout_truncated: bool = False
    stderr_truncated: bool = False

    def __post_init__(self) -> None:
        if not self.termination_confirmed and not (self.timed_out or self.cancelled):
            raise ValueError("unconfirmed process termination requires timeout or cancellation")


class ProcessRunner(Protocol):
    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome: ...


@dataclass(frozen=True, slots=True)
class _OwnedLaunch:
    executable: Path
    arguments: tuple[str, ...]
    job_name: str | None = None
    ready_path: Path | None = None
    go_path: Path | None = None


class AsyncOwnedProcessRunner:
    """Run one owned process tree without shell parsing or global process management."""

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

        launch = _owned_launch(request)
        try:
            if os.name == "nt":
                process = await asyncio.create_subprocess_exec(
                    str(launch.executable),
                    *launch.arguments,
                    cwd=str(request.cwd) if request.cwd is not None else None,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            else:
                process = await asyncio.create_subprocess_exec(
                    str(launch.executable),
                    *launch.arguments,
                    cwd=str(request.cwd) if request.cwd is not None else None,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
        except (OSError, ValueError) as exc:
            _remove_markers(launch)
            raise ProcessStartupError(str(exc)) from exc

        completion = asyncio.create_task(self._collect(process))
        target_started = launch.ready_path is None
        try:
            if launch.ready_path is not None:
                early = await self._start_windows_target(
                    process,
                    launch,
                    controls,
                    started_at,
                    limit_seconds,
                )
                if early is not None:
                    (
                        stdout,
                        stderr,
                        stdout_truncated,
                        stderr_truncated,
                        terminated,
                    ) = await self._stop_owned(
                        process,
                        completion,
                        launch,
                        target_started=False,
                    )
                    if early == "startup-failed":
                        detail = (
                            stderr.strip()
                            or stdout.strip()
                            or "owned Windows process wrapper failed before target start"
                        )
                        raise ProcessStartupError(detail)
                    return self._outcome(
                        started_at,
                        process.returncode,
                        stdout,
                        stderr,
                        started=False,
                        timed_out=early == "timeout",
                        cancelled=early == "cancelled",
                        termination_confirmed=terminated,
                        stdout_truncated=stdout_truncated,
                        stderr_truncated=stderr_truncated,
                    )
                target_started = True

            while not completion.done():
                if controls.cancellation is not None and controls.cancellation.is_cancelled:
                    (
                        stdout,
                        stderr,
                        stdout_truncated,
                        stderr_truncated,
                        terminated,
                    ) = await self._stop_owned(
                        process,
                        completion,
                        launch,
                        target_started=target_started,
                    )
                    return self._outcome(
                        started_at,
                        process.returncode,
                        stdout,
                        stderr,
                        started=target_started,
                        cancelled=True,
                        termination_confirmed=terminated,
                        stdout_truncated=stdout_truncated,
                        stderr_truncated=stderr_truncated,
                    )

                remaining = limit_seconds - (perf_counter() - started_at)
                if remaining <= 0:
                    (
                        stdout,
                        stderr,
                        stdout_truncated,
                        stderr_truncated,
                        terminated,
                    ) = await self._stop_owned(
                        process,
                        completion,
                        launch,
                        target_started=target_started,
                    )
                    return self._outcome(
                        started_at,
                        process.returncode,
                        stdout,
                        stderr,
                        started=target_started,
                        timed_out=True,
                        termination_confirmed=terminated,
                        stdout_truncated=stdout_truncated,
                        stderr_truncated=stderr_truncated,
                    )
                await asyncio.wait(
                    {completion},
                    timeout=min(self._poll_interval_seconds, remaining),
                )

            exit_code, stdout, stderr, stdout_truncated, stderr_truncated = await completion
            return self._outcome(
                started_at,
                exit_code,
                stdout,
                stderr,
                started=target_started,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
            )
        except asyncio.CancelledError:
            (
                stdout,
                stderr,
                stdout_truncated,
                stderr_truncated,
                terminated,
            ) = await self._stop_owned_after_task_cancel(
                process,
                completion,
                launch,
                target_started=target_started,
            )
            return self._outcome(
                started_at,
                process.returncode,
                stdout,
                stderr,
                started=target_started,
                cancelled=True,
                termination_confirmed=terminated,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
            )
        finally:
            _remove_markers(launch)

    async def _collect(
        self,
        process: asyncio.subprocess.Process,
    ) -> tuple[int, str, str, bool, bool]:
        assert process.stdout is not None and process.stderr is not None
        stdout_task = asyncio.create_task(_capture_tail(process.stdout, self._capture_limit_chars))
        stderr_task = asyncio.create_task(_capture_tail(process.stderr, self._capture_limit_chars))
        try:
            exit_code = await process.wait()
            (stdout, stdout_truncated), (stderr, stderr_truncated) = await asyncio.gather(
                stdout_task,
                stderr_task,
            )
            if os.name != "nt":
                await _wait_posix_group_empty(process.pid, self._poll_interval_seconds)
            return exit_code, stdout, stderr, stdout_truncated, stderr_truncated
        except asyncio.CancelledError:
            stdout_task.cancel()
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stdout_task
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
            raise

    async def _start_windows_target(
        self,
        process: asyncio.subprocess.Process,
        launch: _OwnedLaunch,
        controls: OperationControls,
        started_at: float,
        limit_seconds: float,
    ) -> str | None:
        assert launch.ready_path is not None and launch.go_path is not None
        startup_limit = min(limit_seconds, 10.0)
        while not launch.ready_path.is_file():
            if process.returncode is not None:
                return "startup-failed"
            if controls.cancellation is not None and controls.cancellation.is_cancelled:
                return "cancelled"
            elapsed = perf_counter() - started_at
            if elapsed >= limit_seconds:
                return "timeout"
            if elapsed >= startup_limit:
                return "startup-failed"
            await asyncio.sleep(min(self._poll_interval_seconds, startup_limit - elapsed))

        if process.returncode is not None:
            return "startup-failed"
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return "cancelled"
        elapsed = perf_counter() - started_at
        if elapsed >= limit_seconds:
            return "timeout"
        try:
            descriptor = os.open(
                launch.go_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            os.close(descriptor)
        except OSError:
            return "startup-failed"
        return None

    async def _stop_owned_after_task_cancel(
        self,
        process: asyncio.subprocess.Process,
        completion: asyncio.Task[tuple[int, str, str, bool, bool]],
        launch: _OwnedLaunch,
        *,
        target_started: bool,
    ) -> tuple[str, str, bool, bool, bool]:
        cleanup = asyncio.create_task(
            self._stop_owned(
                process,
                completion,
                launch,
                target_started=target_started,
            )
        )
        while True:
            try:
                return await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                if cleanup.done():
                    return cleanup.result()

    async def _stop_owned(
        self,
        process: asyncio.subprocess.Process,
        completion: asyncio.Task[tuple[int, str, str, bool, bool]],
        launch: _OwnedLaunch,
        *,
        target_started: bool,
    ) -> tuple[str, str, bool, bool, bool]:
        if target_started:
            terminated = await self._terminate_owned_tree(process, launch)
        else:
            terminated = _kill_direct_process(process)

        try:
            _, stdout, stderr, stdout_truncated, stderr_truncated = await asyncio.wait_for(
                asyncio.shield(completion),
                timeout=self._termination_grace_seconds,
            )
            return (
                stdout,
                stderr,
                stdout_truncated,
                stderr_truncated,
                terminated and process.returncode is not None,
            )
        except TimeoutError:
            if process.returncode is None:
                _kill_direct_process(process)
            completion.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await completion
            return "", "", False, False, False

    async def _terminate_owned_tree(
        self,
        process: asyncio.subprocess.Process,
        launch: _OwnedLaunch,
    ) -> bool:
        if launch.job_name is not None:
            from ._windows_job import terminate_named_job

            try:
                confirmed = await asyncio.to_thread(
                    terminate_named_job,
                    launch.job_name,
                    self._termination_grace_seconds,
                )
            except OSError:
                confirmed = False
            if not confirmed and process.returncode is None:
                _kill_direct_process(process)
            return confirmed

        if os.name != "nt":
            confirmed = await asyncio.to_thread(
                _terminate_posix_group,
                process.pid,
                self._termination_grace_seconds,
            )
            if not confirmed and process.returncode is None:
                _kill_direct_process(process)
            return confirmed

        return _kill_direct_process(process)

    @staticmethod
    def _outcome(
        started_at: float,
        exit_code: int | None,
        stdout: str,
        stderr: str,
        *,
        started: bool,
        timed_out: bool = False,
        cancelled: bool = False,
        termination_confirmed: bool = True,
        stdout_truncated: bool = False,
        stderr_truncated: bool = False,
    ) -> ProcessOutcome:
        return ProcessOutcome(
            started=started,
            exit_code=exit_code,
            duration_seconds=max(0.0, perf_counter() - started_at),
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            cancelled=cancelled,
            termination_confirmed=termination_confirmed,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )


def _owned_launch(request: ProcessRequest) -> _OwnedLaunch:
    if os.name != "nt":
        return _OwnedLaunch(request.executable, request.arguments)
    token = uuid4().hex
    job_name = f"onec-ai-cli-{token}"
    temp_root = Path(tempfile.gettempdir())
    ready = temp_root / f"{job_name}.ready"
    go = temp_root / f"{job_name}.go"
    wrapper = Path(__file__).with_name("_windows_job.py")
    return _OwnedLaunch(
        Path(sys.executable),
        (str(wrapper), job_name, str(ready), str(go), str(request.executable), *request.arguments),
        job_name,
        ready,
        go,
    )


def _remove_markers(launch: _OwnedLaunch) -> None:
    for path in (launch.ready_path, launch.go_path):
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


def _kill_direct_process(process: asyncio.subprocess.Process) -> bool:
    if process.returncode is not None:
        return True
    try:
        process.kill()
    except ProcessLookupError:
        return process.returncode is not None
    except OSError:
        return False
    return True


async def _wait_posix_group_empty(pgid: int, poll_seconds: float) -> None:
    while True:
        try:
            os.kill(-pgid, 0)
        except ProcessLookupError:
            return
        except OSError:
            # Fail closed: leave completion pending so the outer semantic deadline
            # drives owned-tree termination rather than claiming a clean exit.
            pass
        await asyncio.sleep(poll_seconds)


def _terminate_posix_group(pgid: int, timeout_seconds: float) -> bool:
    try:
        os.kill(-pgid, 9)
    except ProcessLookupError:
        return True
    except OSError:
        return False

    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            os.kill(-pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


async def _capture_tail(stream: asyncio.StreamReader, max_chars: int) -> tuple[str, bool]:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    tail = ""
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        text = decoder.decode(chunk)
        if text:
            combined = tail + text
            if len(combined) > max_chars:
                truncated = True
            tail = combined[-max_chars:]
    final = decoder.decode(b"", final=True)
    if final:
        combined = tail + final
        if len(combined) > max_chars:
            truncated = True
        tail = combined[-max_chars:]
    return tail, truncated


def _effective_limit_seconds(controls: OperationControls) -> float:
    limits: list[float] = []
    if controls.timeout_seconds is not None:
        limits.append(controls.timeout_seconds)
    if controls.deadline is not None:
        limits.append((controls.deadline - datetime.now(UTC)).total_seconds())
    return min(limits) if limits else float("inf")
