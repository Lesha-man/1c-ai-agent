from __future__ import annotations

import os
import shutil
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from tools.onec import MutationState, OperationControls

from ._cc1c_execution import normalize_web_execution
from ._cc1c_lifecycle import (
    append_enterprise_phase,
    child_environment,
    harden_run_owned_web_runtime,
    publish,
    remaining_controls,
    remove_generated_web_test_artifacts,
    stop_apache,
    stop_browser_children,
)
from ._cc1c_process import WindowsOwnedTreeRunner, _timeout_seconds
from ._cc1c_protocol import _compile_scenario
from ._cc1c_source import Cc1cWebTestSettings, _port_available
from ._cc1c_terminal import process_terminal
from ._types import EnterpriseBackendResult, EnterpriseOutcome
from .scenario import AcceptanceMutationMode, AcceptanceScenario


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
        self._web_test_dir = settings.runtime_root / "web-test"
        self._web_publish = settings.runtime_root / "web-publish" / "web-publish.ps1"
        self._browser_root = settings.runtime_root / "playwright-browsers"
        self._child_env = child_environment(self._browser_root)
        self._phase_log = settings.evidence_root.parent / "enterprise-phases.log"

    def availability_reason(self) -> str | None:
        if self._used:
            return "Enterprise web-test backend is single-use and already executed"
        if os.name != "nt":
            return "Enterprise web-test requires the configured Windows runner"
        if shutil.which("node.exe") is None and shutil.which("node") is None:
            return "Node.js 18+ is required for pinned web-test"
        if shutil.which("powershell.exe") is None:
            return "Windows PowerShell is required for pinned web publication"
        if not (self._settings.onec_bin / "wsap24.dll").is_file():
            return "1C Web server extension wsap24.dll is required for web publication"
        for path in (
            self._web_publish,
            self._web_test_dir / "run.mjs",
            self._web_test_dir / "package-lock.json",
            self._settings.runtime_root / "apache-seed" / "bin" / "httpd.exe",
        ):
            if not path.is_file():
                return f"pinned cc-1c web-test resource is missing: {path.name}"
        if not (self._web_test_dir / "node_modules" / "playwright" / "package.json").is_file():
            return "pinned web-test npm dependencies were not bootstrapped"
        if not self._browser_root.is_dir():
            return "run-owned Playwright Chromium was not bootstrapped"
        return None

    async def run(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls,
    ) -> EnterpriseBackendResult:
        started = perf_counter()
        append_enterprise_phase(self._phase_log, f"backend:start:{scenario.scenario_id}")
        unavailable = self.availability_reason()
        if unavailable is not None:
            append_enterprise_phase(self._phase_log, "backend:unavailable")
            return EnterpriseBackendResult(EnterpriseOutcome.UNAVAILABLE, 0.0, unavailable)
        self._used = True
        append_enterprise_phase(self._phase_log, "backend:runtime-harden:start")
        if not harden_run_owned_web_runtime(self._settings.runtime_root):
            append_enterprise_phase(self._phase_log, "backend:runtime-harden:failed")
            return EnterpriseBackendResult(
                outcome=EnterpriseOutcome.PROTOCOL_ERROR,
                duration_seconds=max(0.0, perf_counter() - started),
                summary="Enterprise run-owned web runtime could not be hardened for CI isolation",
                mutation_state=MutationState.NOT_MUTATED,
                execution_started=False,
            )
        append_enterprise_phase(self._phase_log, "backend:runtime-harden:passed")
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

        deadline = perf_counter() + _timeout_seconds(controls)
        self._publication_attempted = True
        append_enterprise_phase(self._phase_log, "backend:publication:start")
        publication = await publish(
            self._settings,
            self._runner,
            self._child_env,
            remaining_controls(controls, deadline),
        )
        append_enterprise_phase(
            self._phase_log,
            f"backend:publication:return:exit={publication.exit_code}:timeout={publication.timed_out}",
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

        node = Path(shutil.which("node.exe") or shutil.which("node") or "node")
        web_url = f"http://127.0.0.1:{self._settings.port}/{self._settings.publication_name}"
        try:
            self._web_test_attempted = True
            append_enterprise_phase(self._phase_log, "backend:web-test-process:start")
            execution = await self._runner.run(
                node,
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
            append_enterprise_phase(
                self._phase_log,
                f"backend:web-test-process:return:exit={execution.exit_code}:timeout={execution.timed_out}",
            )
            result = normalize_web_execution(self._settings, scenario, started, execution)
        except (OSError, ValueError):
            append_enterprise_phase(self._phase_log, "backend:web-test-process:exception")
            result = EnterpriseBackendResult(
                outcome=EnterpriseOutcome.PROTOCOL_ERROR,
                duration_seconds=max(0.0, perf_counter() - started),
                summary="Enterprise backend could not persist/normalize evidence",
                mutation_state=MutationState.NOT_MUTATED,
                execution_started=True,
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
        append_enterprise_phase(self._phase_log, "backend:cleanup:start")

        if self._web_test_attempted:
            append_enterprise_phase(self._phase_log, "backend:cleanup:browser:start")
            browser_clean = await stop_browser_children(
                self._browser_root,
                self._runner,
                self._child_env,
            )
            append_enterprise_phase(
                self._phase_log,
                f"backend:cleanup:browser:return:clean={browser_clean}",
            )
        else:
            browser_clean = True
            append_enterprise_phase(self._phase_log, "backend:cleanup:browser:skipped:not-started")

        if self._publication_attempted:
            append_enterprise_phase(self._phase_log, "backend:cleanup:apache:start")
            apache_clean = await stop_apache(self._settings, self._runner, self._child_env)
            append_enterprise_phase(
                self._phase_log,
                f"backend:cleanup:apache:return:clean={apache_clean}",
            )
        else:
            apache_clean = True
            append_enterprise_phase(self._phase_log, "backend:cleanup:apache:skipped:not-started")

        append_enterprise_phase(self._phase_log, "backend:cleanup:artifact:start")
        artifact_clean = remove_generated_web_test_artifacts(self._web_test_dir)
        append_enterprise_phase(
            self._phase_log,
            f"backend:cleanup:artifact:return:clean={artifact_clean}",
        )

        cleaned = apache_clean and browser_clean and artifact_clean
        append_enterprise_phase(self._phase_log, f"backend:cleanup:return:clean={cleaned}")
        return cleaned
