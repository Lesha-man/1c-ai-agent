from __future__ import annotations

import os
import shutil
from dataclasses import replace
from time import perf_counter

from tools.onec import MutationState, OperationControls

from ._cc1c_browser_mode import select_run_owned_full_chromium_headless
from ._cc1c_evidence import capture_failure_screenshot
from ._cc1c_execution import normalize_web_execution
from ._cc1c_lifecycle import (
    child_environment,
    harden_run_owned_web_runtime,
    publish,
    remaining_controls,
    remove_generated_web_test_artifacts,
    stop_apache,
    wait_for_browser_exit,
)
from ._cc1c_paths import require_child, require_real_directory, require_real_file
from ._cc1c_process import WindowsOwnedTreeRunner, _timeout_seconds
from ._cc1c_protocol import _compile_scenario
from ._cc1c_runtime_restore import restore_pinned_runtime_state
from ._cc1c_source import Cc1cWebTestSettings, _port_available
from ._cc1c_terminal import process_terminal
from ._types import EnterpriseBackendResult, EnterpriseOutcome
from .scenario import AcceptanceEvidence, AcceptanceMutationMode, AcceptanceScenario

_SCREENSHOT_OUTCOMES = frozenset(
    {EnterpriseOutcome.ASSERTION_FAILED, EnterpriseOutcome.APPLICATION_ERROR}
)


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
        if not harden_run_owned_web_runtime(
            self._settings.runtime_root
        ) or not select_run_owned_full_chromium_headless(self._settings.runtime_root):
            return await self._finish(
                EnterpriseBackendResult(
                    outcome=EnterpriseOutcome.PROTOCOL_ERROR,
                    duration_seconds=max(0.0, perf_counter() - started),
                    summary="Enterprise run-owned web runtime could not be hardened for CI isolation",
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
        execution_started = False
        try:
            compiled_scenario = _compile_scenario(scenario).encode("utf-8")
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
                stdin=compiled_scenario,
                env=self._child_env,
            )
            execution_started = execution.started
            result = normalize_web_execution(self._settings, scenario, started, execution)
            if (
                AcceptanceEvidence.SCREENSHOT_ON_FAILURE in scenario.expected_evidence
                and result.outcome in _SCREENSHOT_OUTCOMES
            ):
                screenshot = capture_failure_screenshot(self._settings, scenario)
                if screenshot is not None:
                    result = replace(result, evidence=(*result.evidence, screenshot))
        except (OSError, ValueError):
            result = _normalization_error_result(
                scenario,
                started,
                execution_started=execution_started,
            )
        return await self._finish(result)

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
            runtime_clean = restore_pinned_runtime_state(
                self._settings.runtime_root,
                self._settings.cc_skills_root,
            )
            if runtime_clean:
                self._runtime_restore_required = False
        else:
            runtime_clean = True

        return apache_clean and browser_clean and artifact_clean and runtime_clean


def _normalization_error_result(
    scenario: AcceptanceScenario,
    started: float,
    *,
    execution_started: bool,
) -> EnterpriseBackendResult:
    mutation_state = (
        MutationState.UNKNOWN
        if execution_started and scenario.mutation_mode is AcceptanceMutationMode.MAY_COMMIT
        else MutationState.NOT_MUTATED
    )
    return EnterpriseBackendResult(
        outcome=EnterpriseOutcome.PROTOCOL_ERROR,
        duration_seconds=max(0.0, perf_counter() - started),
        summary="Enterprise backend could not persist/normalize evidence",
        mutation_state=mutation_state,
        execution_started=execution_started,
    )
