from __future__ import annotations

import os
import shutil
from dataclasses import replace
from time import perf_counter

from tools.onec import MutationState, OperationControls

from ._cc1c_evidence import capture_failure_screenshot
from ._cc1c_execution import normalize_web_execution
from ._cc1c_lifecycle import (
    child_environment,
    harden_run_owned_web_runtime,
    publish,
    remaining_controls,
    remove_generated_web_test_artifacts,
    restore_run_owned_web_runtime,
    stop_apache,
    wait_for_browser_exit,
)
from ._cc1c_paths import require_child, require_real_directory, require_real_file
from ._cc1c_process import TreeProcessOutcome, WindowsOwnedTreeRunner, _timeout_seconds
from ._cc1c_protocol import _compile_scenario
from ._cc1c_source import Cc1cWebTestSettings, _port_available
from ._cc1c_terminal import process_terminal
from ._types import EnterpriseBackendResult, EnterpriseOutcome
from .scenario import AcceptanceEvidence, AcceptanceMutationMode, AcceptanceScenario

_SCREENSHOT_OUTCOMES = frozenset(
    {EnterpriseOutcome.ASSERTION_FAILED, EnterpriseOutcome.APPLICATION_ERROR}
)
_TRANSIENT_CHROMIUM_GPU_MARKERS = (
    "GPU process launch failed",
    "GPU process isn't usable",
)
_TRANSIENT_CHROMIUM_CONTEXT_CLOSED_MARKER = (
    "browser.newContext: Target page, context or browser has been closed"
)
_GPU_STARTUP_SIGNATURE = "gpu-process"
_CONTEXT_CLOSED_STARTUP_SIGNATURE = "context-closed"


class Cc1cWebTestBackend:
    """Pinned cc-1c-skills web publication/test backend for disposable TEST runs."""

    def __init__(
        self,
        settings: Cc1cWebTestSettings,
        *,
        runner: WindowsOwnedTreeRunner | None = None,
    ) -> None:
        self._settings = settings
        self._runner = runner or WindowsOwnedTreeRunner()
        self._used = False
        self._cleanup_confirmed = False
        self._publication_attempted = False
        self._web_test_attempted = False
        self._runtime_restore_required = False
        self._web_test_dir = settings.runtime_root / "web-test"
        self._web_publish = settings.runtime_root / "web-publish" / "web-publish.ps1"
        self._browser_root = settings.runtime_root / "playwright-browsers"
        self._node = settings.runtime_root / "node" / "node.exe"
        self._child_env = child_environment(self._browser_root)
        original_path = self._child_env.get("PATH", "")
        self._child_env["PATH"] = str(self._node.parent) + (
            os.pathsep + original_path if original_path else ""
        )

    def availability_reason(self) -> str | None:
        if self._used:
            return "Enterprise web-test backend is single-use and already executed"
        if os.name != "nt":
            return "Enterprise web-test requires the configured Windows runner"
        if shutil.which("powershell.exe") is None:
            return "Windows PowerShell is required for pinned web publication"
        try:
            require_real_file(self._settings.onec_bin / "wsap24.dll", "1C web server extension")
        except ValueError:
            return "1C Web server extension wsap24.dll is required for web publication"
        for path, label in (
            (self._node, "run-owned Node.js"),
            (self._web_publish, "pinned web-publish script"),
            (self._web_test_dir / "run.mjs", "pinned web-test entrypoint"),
            (self._web_test_dir / "package-lock.json", "pinned web-test lockfile"),
            (
                self._settings.runtime_root / "apache-seed" / "bin" / "httpd.exe",
                "run-owned Apache seed",
            ),
            (
                self._web_test_dir / "node_modules" / "playwright" / "package.json",
                "pinned Playwright dependency",
            ),
        ):
            try:
                require_child(path, self._settings.runtime_root, label)
                require_real_file(path, label)
            except ValueError:
                return f"Enterprise web-test resource is missing or unsafe: {label}"
        try:
            require_child(self._browser_root, self._settings.runtime_root, "browser_root")
            require_real_directory(self._browser_root, "browser_root")
        except ValueError:
            return "run-owned Playwright Chromium was not bootstrapped safely"
        return None

    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult:
        started = perf_counter()
        unavailable = self.availability_reason()
        if unavailable is not None:
            return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
        self._used = True
        if scenario.mutation_mode is not AcceptanceMutationMode.READ_ONLY:
            return EnterpriseBackendResult(
                EnterpriseOutcome.UNAVAILABLE,
                0.0,
                "MVP cc-1c web backend currently supports read-only acceptance scenarios only",
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return EnterpriseBackendResult(
                EnterpriseOutcome.CANCELLED,
                0.0,
                "Enterprise acceptance cancelled before publication",
            )
        if not _port_available(self._settings.port):
            return EnterpriseBackendResult(
                EnterpriseOutcome.PUBLICATION_ERROR,
                0.0,
                "Enterprise publication port is already occupied",
            )

        self._runtime_restore_required = True
        if not harden_run_owned_web_runtime(self._settings.runtime_root):
            return await self._finish(
                EnterpriseBackendResult(
                    outcome=EnterpriseOutcome.PROTOCOL_ERROR,
                    duration_seconds=max(0.0, perf_counter() - started),
                    summary=(
                        "Enterprise run-owned web runtime could not be hardened for CI isolation"
                    ),
                    mutation_state=MutationState.NOT_MUTATED,
                    execution_started=False,
                )
            )

        deadline = perf_counter() + _timeout_seconds(controls)
        self._publication_attempted = True
        publication = await publish(
            self._settings,
            self._runner,
            self._child_env,
            remaining_controls(controls, deadline),
        )
        if publication.cancelled:
            return await self._finish(
                process_terminal(
                    EnterpriseOutcome.CANCELLED,
                    started,
                    "Enterprise publication cancelled",
                    publication,
                )
            )
        if publication.timed_out:
            return await self._finish(
                process_terminal(
                    EnterpriseOutcome.TIMEOUT,
                    started,
                    "Enterprise publication timed out",
                    publication,
                )
            )
        if not publication.started or publication.exit_code != 0:
            return await self._finish(
                process_terminal(
                    EnterpriseOutcome.PUBLICATION_ERROR,
                    started,
                    "Enterprise web publication failed",
                    publication,
                )
            )

        web_url = f"http://127.0.0.1:{self._settings.port}/{self._settings.publication_name}"
        try:
            result, execution = await self._run_web_attempt(
                scenario,
                controls,
                started=started,
                deadline=deadline,
                web_url=web_url,
            )
            retry_signatures: tuple[str, ...] = ()
            while True:
                signature = _transient_chromium_startup_signature(result, execution)
                if signature is None or not _browser_startup_retry_allowed(
                    retry_signatures,
                    signature,
                ):
                    break
                retry_ready, terminal = await self._prepare_browser_retry(
                    controls,
                    started=started,
                    deadline=deadline,
                    result=result,
                )
                if not retry_ready:
                    if terminal is not None:
                        result = terminal
                    break
                retry_signatures = (*retry_signatures, signature)
                result, execution = await self._run_web_attempt(
                    scenario,
                    controls,
                    started=started,
                    deadline=deadline,
                    web_url=web_url,
                )
            if (
                AcceptanceEvidence.SCREENSHOT_ON_FAILURE in scenario.expected_evidence
                and result.outcome in _SCREENSHOT_OUTCOMES
            ):
                screenshot = capture_failure_screenshot(self._settings, scenario)
                if screenshot is not None:
                    result = replace(result, evidence=(*result.evidence, screenshot))
        except (OSError, ValueError):
            result = EnterpriseBackendResult(
                outcome=EnterpriseOutcome.PROTOCOL_ERROR,
                duration_seconds=max(0.0, perf_counter() - started),
                summary="Enterprise backend could not persist/normalize evidence",
                mutation_state=MutationState.NOT_MUTATED,
                execution_started=True,
            )
        return await self._finish(result)

    async def _run_web_attempt(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
        *,
        started: float,
        deadline: float,
        web_url: str,
    ) -> tuple[EnterpriseBackendResult, TreeProcessOutcome]:
        self._web_test_attempted = True
        execution = await self._runner.run(
            self._node,
            (
                str(self._web_test_dir / "run.mjs"),
                "run",
                web_url,
                "-",
                "--no-preserve-clipboard",
            ),
            remaining_controls(controls, deadline),
            cwd=self._web_test_dir,
            stdin=_compile_scenario(scenario).encode("utf-8"),
            env=self._child_env,
        )
        return (
            normalize_web_execution(self._settings, scenario, started, execution),
            execution,
        )

    async def _prepare_browser_retry(
        self,
        controls: OperationControls,
        *,
        started: float,
        deadline: float,
        result: EnterpriseBackendResult,
    ) -> tuple[bool, EnterpriseBackendResult | None]:
        terminal = _retry_terminal_result(controls, started=started, deadline=deadline)
        if terminal is not None:
            return False, terminal
        browser_clean = await wait_for_browser_exit(
            self._browser_root,
            self._runner,
            self._child_env,
        )
        if not browser_clean:
            return False, replace(result, cleanup_confirmed=False)
        if not remove_generated_web_test_artifacts(self._web_test_dir):
            return False, replace(result, cleanup_confirmed=False)
        terminal = _retry_terminal_result(controls, started=started, deadline=deadline)
        if terminal is not None:
            return False, terminal
        return True, None

    async def close(self) -> None:
        if self._cleanup_confirmed:
            return
        self._cleanup_confirmed = await self._cleanup()

    async def _finish(self, result: EnterpriseBackendResult) -> EnterpriseBackendResult:
        cleaned = await self._cleanup()
        self._cleanup_confirmed = cleaned and result.cleanup_confirmed
        return replace(result, cleanup_confirmed=self._cleanup_confirmed)

    async def _cleanup(self) -> bool:
        if self._web_test_attempted:
            browser_clean = await wait_for_browser_exit(
                self._browser_root,
                self._runner,
                self._child_env,
            )
        else:
            browser_clean = True

        if self._publication_attempted:
            apache_clean = await stop_apache(self._settings, self._runner, self._child_env)
        else:
            apache_clean = True

        artifact_clean = remove_generated_web_test_artifacts(self._web_test_dir)

        if self._runtime_restore_required:
            runtime_clean = restore_run_owned_web_runtime(
                self._settings.runtime_root,
                self._settings.cc_skills_root,
            )
            if runtime_clean:
                self._runtime_restore_required = False
        else:
            runtime_clean = True

        return apache_clean and browser_clean and artifact_clean and runtime_clean


def _transient_chromium_startup_signature(
    result: EnterpriseBackendResult,
    execution: TreeProcessOutcome,
) -> str | None:
    if not (
        result.outcome is EnterpriseOutcome.BROWSER_ERROR
        and result.mutation_state is MutationState.NOT_MUTATED
        and execution.started
        and not execution.timed_out
        and not execution.cancelled
        and execution.termination_confirmed
    ):
        return None
    if all(marker in execution.stderr for marker in _TRANSIENT_CHROMIUM_GPU_MARKERS):
        return _GPU_STARTUP_SIGNATURE
    if _TRANSIENT_CHROMIUM_CONTEXT_CLOSED_MARKER in execution.stderr:
        return _CONTEXT_CLOSED_STARTUP_SIGNATURE
    return None


def _browser_startup_retry_allowed(
    previous_signatures: tuple[str, ...],
    current_signature: str,
) -> bool:
    if not previous_signatures:
        return True
    return (
        previous_signatures == (_GPU_STARTUP_SIGNATURE,)
        and current_signature == _CONTEXT_CLOSED_STARTUP_SIGNATURE
    )


def _retry_terminal_result(
    controls: OperationControls,
    *,
    started: float,
    deadline: float,
) -> EnterpriseBackendResult | None:
    now = perf_counter()
    if controls.cancellation is not None and controls.cancellation.is_cancelled:
        return EnterpriseBackendResult(
            outcome=EnterpriseOutcome.CANCELLED,
            duration_seconds=max(0.0, now - started),
            summary="Enterprise browser startup retry cancelled",
            mutation_state=MutationState.NOT_MUTATED,
            execution_started=True,
        )
    if now >= deadline:
        return EnterpriseBackendResult(
            outcome=EnterpriseOutcome.TIMEOUT,
            duration_seconds=max(0.0, now - started),
            summary="Enterprise browser startup retry deadline exhausted",
            mutation_state=MutationState.NOT_MUTATED,
            execution_started=True,
        )
    return None
