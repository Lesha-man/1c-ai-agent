from __future__ import annotations

import asyncio
import os
import shutil
import socket
import stat
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from tools.onec import Diagnostic, OperationControls

from ._cc1c_lifecycle import child_environment
from ._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner
from ._cc1c_source import Cc1cWebTestSettings
from ._types import EnterpriseBackendResult, EnterpriseOutcome
from .cc1c_web import Cc1cWebTestBackend
from .scenario import AcceptanceScenario

_DISPOSABLE_TEST_MARKER = "onec-ai-disposable-test-v1"
_BOOTSTRAP_MARKER_NAME = ".onec-ai-enterprise-bootstrap"
_BOOTSTRAP_MARKER_VALUE = "onec-ai-enterprise-bootstrap-v1"
_BOOTSTRAP_OWNED_NAMES = (
    "cc-1c-skills",
    "enterprise-runtime",
    "node-v22.18.0-win-x64.zip",
    "node-extract",
    "httpd-2.4.68-260617-Win64-VS18.zip",
    "apache-extract",
)
_BOOTSTRAP_FAILURE_MARKERS = (
    ("Pinned cc-1c-skills materialization failed", "cc-skills-materialization"),
    ("Repository pinned HTTPS download failed", "pinned-download"),
    ("Pinned download checksum mismatch", "pinned-download-checksum"),
    ("npm ci failed", "npm-ci"),
    ("Playwright Chromium bootstrap failed", "playwright-install"),
    ("Pinned Playwright install did not produce", "playwright-version"),
    ("Pinned Node archive has an unexpected layout", "node-layout"),
    ("Pinned Apache archive has an unexpected layout", "apache-layout"),
    ("Pinned Apache bootstrap did not produce", "apache-layout"),
    ("Pinned Playwright bootstrap did not produce", "playwright-layout"),
)
_WINDOWS_REPARSE_POINT = 0x400


class LocalCc1cWebTestBackend:
    """Lazy reusable wrapper that creates one pinned cc-1c backend per TEST verification."""

    def __init__(
        self,
        *,
        run_root: Path,
        infobase_path: Path,
        evidence_root: Path,
        python_executable: Path,
        onec_bin: Path,
        prepare_script: Path,
        runner: WindowsOwnedTreeRunner | None = None,
    ) -> None:
        self._run_root = Path(os.path.abspath(run_root))
        self._infobase = Path(os.path.abspath(infobase_path))
        self._evidence_root = Path(os.path.abspath(evidence_root))
        self._python = Path(os.path.abspath(python_executable))
        self._onec_bin = Path(os.path.abspath(onec_bin))
        self._prepare_script = Path(os.path.abspath(prepare_script))
        self._runner = runner or WindowsOwnedTreeRunner()
        self._lock = asyncio.Lock()
        self._closed = False
        self._sequence = 0

    def availability_reason(self) -> str | None:
        if self._closed:
            return "local Enterprise acceptance backend is closed"
        if os.name != "nt":
            return "Enterprise web-test requires the configured Windows runner"
        if shutil.which("powershell.exe") is None:
            return "Windows PowerShell is required for pinned Enterprise web-test bootstrap"
        if not self._python.is_file():
            return "configured Python executable is unavailable for Enterprise bootstrap"
        if not (self._onec_bin / "1cv8.exe").is_file():
            return "configured 1C platform executable is unavailable"
        if not (self._onec_bin / "wsap24.dll").is_file():
            return "1C Web server extension wsap24.dll is required for Enterprise verification"
        if not self._prepare_script.is_file():
            return "repository Enterprise web-test bootstrap script is unavailable"
        return None

    async def prepare_runtime(
        self,
        controls: OperationControls,
    ) -> EnterpriseBackendResult | None:
        """Prepare pinned run-owned web-test dependencies under the caller operation budget."""

        if not isinstance(controls, OperationControls):
            raise TypeError("Enterprise runtime preparation controls must be OperationControls")
        started = perf_counter()
        unavailable = self.availability_reason()
        if unavailable is not None:
            return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return EnterpriseBackendResult(
                EnterpriseOutcome.CANCELLED,
                0.0,
                "Enterprise runtime preparation cancelled before execution",
            )
        async with self._lock:
            unavailable = self.availability_reason()
            if unavailable is not None:
                return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
            return await self._ensure_prepared(controls, started)

    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult:
        started = perf_counter()
        unavailable = self.availability_reason()
        if unavailable is not None:
            return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
        async with self._lock:
            unavailable = self.availability_reason()
            if unavailable is not None:
                return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
            prepared = await self._ensure_prepared(controls, started)
            if prepared is not None:
                return prepared
            remaining_controls = _remaining_controls(controls, perf_counter() - started)
            if remaining_controls is None:
                return EnterpriseBackendResult(
                    EnterpriseOutcome.TIMEOUT,
                    max(0.0, perf_counter() - started),
                    "Enterprise runtime bootstrap exhausted the operation time bound",
                )
            try:
                settings = self._settings()
                backend = Cc1cWebTestBackend(settings, runner=self._runner)
            except (OSError, UnicodeError, ValueError):
                _invalidate_bootstrap_marker(self._run_root)
                return EnterpriseBackendResult(
                    EnterpriseOutcome.BROWSER_ERROR,
                    max(0.0, perf_counter() - started),
                    "local Enterprise runtime could not be safely attested",
                    diagnostics=(
                        Diagnostic.bounded(
                            "enterprise.local-runtime-invalid",
                            "prepared Enterprise runtime failed local safety validation; "
                            "the next run will rebuild owned bootstrap state",
                        ),
                    ),
                )
            try:
                result = await backend.run(scenario, remaining_controls)
                return EnterpriseBackendResult(
                    result.outcome,
                    max(0.0, perf_counter() - started),
                    result.summary,
                    steps=result.steps,
                    evidence=result.evidence,
                    mutation_state=result.mutation_state,
                    execution_started=result.execution_started,
                    cleanup_confirmed=result.cleanup_confirmed,
                    diagnostics=result.diagnostics,
                )
            finally:
                await backend.close()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True

    async def _ensure_prepared(
        self,
        controls: OperationControls,
        started: float,
    ) -> EnterpriseBackendResult | None:
        if not self._run_root.is_dir() or not (self._infobase / "1Cv8.1CD").is_file():
            return EnterpriseBackendResult(
                EnterpriseOutcome.UNAVAILABLE,
                max(0.0, perf_counter() - started),
                "disposable TEST infobase is not ready for Enterprise verification",
            )
        marker = self._run_root / ".onec-ai-disposable-test"
        try:
            if marker.read_text(encoding="utf-8").strip() != _DISPOSABLE_TEST_MARKER:
                return EnterpriseBackendResult(
                    EnterpriseOutcome.UNAVAILABLE,
                    max(0.0, perf_counter() - started),
                    "Enterprise verification requires the owned disposable TEST marker",
                )
        except (OSError, UnicodeError):
            return EnterpriseBackendResult(
                EnterpriseOutcome.UNAVAILABLE,
                max(0.0, perf_counter() - started),
                "Enterprise verification cannot attest the disposable TEST marker",
            )
        if _bootstrap_complete(self._run_root):
            return None
        try:
            _reset_incomplete_bootstrap(self._run_root)
        except OSError:
            return EnterpriseBackendResult(
                EnterpriseOutcome.BROWSER_ERROR,
                max(0.0, perf_counter() - started),
                "incomplete owned Enterprise bootstrap could not be cleaned safely",
                diagnostics=(
                    Diagnostic.bounded(
                        "enterprise.bootstrap-cleanup-failed",
                        "run-owned partial bootstrap state was retained for safe diagnosis",
                    ),
                ),
            )
        try:
            self._evidence_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return EnterpriseBackendResult(
                EnterpriseOutcome.BROWSER_ERROR,
                max(0.0, perf_counter() - started),
                "Enterprise evidence directory could not be prepared safely",
            )
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            return EnterpriseBackendResult(
                EnterpriseOutcome.UNAVAILABLE,
                max(0.0, perf_counter() - started),
                "Windows PowerShell is unavailable for Enterprise bootstrap",
            )
        runtime_root = self._run_root / "enterprise-runtime"
        browser_root = runtime_root / "playwright-browsers"
        environment = child_environment(browser_root)
        original_path = environment.get("PATH", "")
        environment["PATH"] = str(self._python.parent) + (
            os.pathsep + original_path if original_path else ""
        )
        outcome = await self._runner.run(
            Path(powershell),
            (
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self._prepare_script),
                "-RunRoot",
                str(self._run_root),
            ),
            controls,
            cwd=self._prepare_script.parents[2],
            env=environment,
        )
        duration = max(0.0, perf_counter() - started)
        diagnostic = tuple(
            item
            for item in (
                Diagnostic.bounded("enterprise.bootstrap.stdout", outcome.stdout.strip())
                if outcome.stdout.strip()
                else None,
                Diagnostic.bounded("enterprise.bootstrap.stderr", outcome.stderr.strip())
                if outcome.stderr.strip()
                else None,
            )
            if item is not None
        )
        if outcome.cancelled:
            _print_bootstrap_failure(outcome)
            return EnterpriseBackendResult(
                EnterpriseOutcome.CANCELLED,
                duration,
                "Enterprise runtime bootstrap was cancelled",
                diagnostics=diagnostic,
            )
        if outcome.timed_out or not outcome.termination_confirmed:
            _print_bootstrap_failure(outcome)
            return EnterpriseBackendResult(
                EnterpriseOutcome.TIMEOUT,
                duration,
                "Enterprise runtime bootstrap did not terminate cleanly",
                diagnostics=diagnostic,
            )
        if not outcome.started or outcome.exit_code != 0:
            _print_bootstrap_failure(outcome)
            return EnterpriseBackendResult(
                EnterpriseOutcome.BROWSER_ERROR,
                duration,
                "Enterprise runtime bootstrap failed",
                diagnostics=diagnostic,
            )
        if not _bootstrap_resources_present(self._run_root):
            return EnterpriseBackendResult(
                EnterpriseOutcome.BROWSER_ERROR,
                duration,
                "Enterprise runtime bootstrap did not produce required owned resources",
                diagnostics=diagnostic,
            )
        try:
            _write_bootstrap_marker(self._run_root)
        except OSError:
            return EnterpriseBackendResult(
                EnterpriseOutcome.BROWSER_ERROR,
                duration,
                "Enterprise runtime bootstrap completed but readiness could not be persisted",
                diagnostics=diagnostic,
            )
        return None

    def _settings(self) -> Cc1cWebTestSettings:
        self._sequence += 1
        suffix = str(self._sequence)
        return Cc1cWebTestSettings(
            run_id="product-enterprise",
            run_root=self._run_root,
            infobase_path=self._infobase,
            evidence_root=self._evidence_root,
            cc_skills_root=self._run_root / "cc-1c-skills",
            runtime_root=self._run_root / "enterprise-runtime",
            onec_bin=self._onec_bin,
            apache_root=self._run_root / f"apache-product-{suffix}",
            publication_name=f"onecai{suffix}",
            port=_free_loopback_port(),
            run_marker_value=_DISPOSABLE_TEST_MARKER,
        )


def _bootstrap_failure_classes(outcome: TreeProcessOutcome) -> tuple[str, ...]:
    text = f"{outcome.stdout}\n{outcome.stderr}".casefold()
    classes = [label for marker, label in _BOOTSTRAP_FAILURE_MARKERS if marker.casefold() in text]
    if outcome.cancelled:
        classes.append("cancelled")
    if outcome.timed_out:
        classes.append("timeout")
    if not outcome.started:
        classes.append("not-started")
    if not outcome.termination_confirmed:
        classes.append("termination-unconfirmed")
    if outcome.exit_code not in (None, 0) and not classes:
        classes.append("process-exit")
    return tuple(dict.fromkeys(classes))


def _print_bootstrap_failure(outcome: TreeProcessOutcome) -> None:
    classes = _bootstrap_failure_classes(outcome)
    print(
        "Enterprise runtime bootstrap failure: "
        f"classes={','.join(classes) if classes else 'unknown'} "
        f"started={str(outcome.started).lower()} "
        f"exit_code={outcome.exit_code if outcome.exit_code is not None else 'unavailable'} "
        f"timed_out={str(outcome.timed_out).lower()} "
        f"cancelled={str(outcome.cancelled).lower()} "
        f"termination_confirmed={str(outcome.termination_confirmed).lower()}",
        flush=True,
    )


def _bootstrap_complete(run_root: Path) -> bool:
    marker = run_root / _BOOTSTRAP_MARKER_NAME
    try:
        if marker.read_text(encoding="utf-8").strip() != _BOOTSTRAP_MARKER_VALUE:
            return False
    except (OSError, UnicodeError):
        return False
    return _bootstrap_resources_present(run_root)


def _bootstrap_resources_present(run_root: Path) -> bool:
    runtime_root = run_root / "enterprise-runtime"
    return (
        (run_root / "cc-1c-skills").is_dir()
        and (runtime_root / "web-test").is_dir()
        and (runtime_root / "web-publish").is_dir()
        and (runtime_root / "node" / "node.exe").is_file()
        and (runtime_root / "playwright-browsers").is_dir()
        and (runtime_root / "apache-seed" / "bin" / "httpd.exe").is_file()
    )


def _reset_incomplete_bootstrap(run_root: Path) -> None:
    _invalidate_bootstrap_marker(run_root)
    for name in _BOOTSTRAP_OWNED_NAMES:
        path = run_root / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
        ):
            raise OSError(f"owned bootstrap path is a link or reparse point: {name}")
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()


def _write_bootstrap_marker(run_root: Path) -> None:
    marker = run_root / _BOOTSTRAP_MARKER_NAME
    temporary = run_root / f"{_BOOTSTRAP_MARKER_NAME}.{uuid4().hex}.tmp"
    try:
        temporary.write_text(_BOOTSTRAP_MARKER_VALUE + "\n", encoding="utf-8")
        os.replace(temporary, marker)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _invalidate_bootstrap_marker(run_root: Path) -> None:
    marker = run_root / _BOOTSTRAP_MARKER_NAME
    try:
        marker.unlink()
    except FileNotFoundError:
        pass


def _remaining_controls(
    controls: OperationControls,
    elapsed_seconds: float,
) -> OperationControls | None:
    if controls.timeout_seconds is None:
        return controls
    remaining = controls.timeout_seconds - max(0.0, elapsed_seconds)
    if remaining <= 0:
        return None
    return OperationControls(
        timeout_seconds=remaining,
        deadline=controls.deadline,
        cancellation=controls.cancellation,
    )


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    if port < 1024:
        raise ValueError("operating system selected an invalid Enterprise publication port")
    return port


__all__ = ["LocalCc1cWebTestBackend"]
