from __future__ import annotations

import json
import os
import shutil
import socket
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from integrations.enterprise import (
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    Cc1cWebTestBackend,
    Cc1cWebTestSettings,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise._cc1c_process import WindowsOwnedTreeRunner
from integrations.onec_cli import resolve_onec_executable
from tools.onec import (
    EvidenceKind,
    FailureKind,
    OperationControls,
    OperationResult,
    OperationStatus,
)
from tools.onec import (
    TestObservation as OneCTestObservation,
)
from tools.onec import (
    TestScenarioId as OneCTestScenarioId,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
PREPARE_RUNTIME = ROOT / "scripts" / "ci" / "prepare-enterprise-web-test.ps1"
_RUN_ID = "enterprise-real"
_ENV_ALLOWLIST = frozenset(
    {
        "APPDATA",
        "COMSPEC",
        "HOME",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "WINDIR",
    }
)


def _require_windows_onec() -> Path:
    if os.name != "nt":
        pytest.skip("Enterprise acceptance integration requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.skip(reason or "1C platform is not configured")
    return executable


def _read_native_result(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").strip()
    return data.decode("utf-8-sig").strip()


async def _run_setup_phase(
    runner: WindowsOwnedTreeRunner,
    executable: Path,
    arguments: tuple[str, ...],
    diagnostics: Path,
    phase: str,
) -> None:
    log_path = diagnostics / f"{phase}.log"
    result_path = diagnostics / f"{phase}.result"
    outcome = await runner.run(
        executable,
        arguments + ("/Out", str(log_path), "/DumpResult", str(result_path)),
        OperationControls(timeout_seconds=180.0),
        cwd=ROOT,
    )
    native = _read_native_result(result_path) if result_path.is_file() else "<missing>"
    if (
        not outcome.started
        or outcome.timed_out
        or outcome.cancelled
        or not outcome.termination_confirmed
        or outcome.exit_code != 0
        or native != "0"
    ):
        log_tail = ""
        if log_path.is_file():
            log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-8000:]
        pytest.fail(
            f"{phase} failed: process={outcome.exit_code}; native={native}\n"
            f"stdout:\n{outcome.stdout}\n"
            f"stderr:\n{outcome.stderr}\n"
            f"/Out tail:\n{log_tail}"
        )


def _bootstrap_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() in _ENV_ALLOWLIST}


async def _prepare_runtime(
    runner: WindowsOwnedTreeRunner,
    run_root: Path,
    diagnostics: Path,
) -> None:
    powershell = Path(shutil.which("powershell.exe") or "powershell.exe")
    outcome = await runner.run(
        powershell,
        ("-NoProfile", "-File", str(PREPARE_RUNTIME), "-RunRoot", str(run_root)),
        OperationControls(timeout_seconds=600.0),
        cwd=ROOT,
        env=_bootstrap_environment(),
    )
    (diagnostics / "20-enterprise-runtime.txt").write_text(
        f"exit_code={outcome.exit_code}\nstdout:\n{outcome.stdout}\nstderr:\n{outcome.stderr}\n",
        encoding="utf-8",
    )
    if (
        not outcome.started
        or outcome.timed_out
        or outcome.cancelled
        or not outcome.termination_confirmed
        or outcome.exit_code != 0
    ):
        pytest.fail("Enterprise runtime bootstrap failed; see retained diagnostics")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _scenario(scenario_id: str, section: str) -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=OneCTestScenarioId(scenario_id),
        name="Disposable fixture command interface",
        preconditions=("fresh fixture loaded and database configuration updated",),
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "section",
                AcceptanceStepKind.ASSERT_SECTION_PRESENT,
                target=section,
            ),
        ),
        timeout_seconds=120.0,
    )


def _settings(
    *,
    run_root: Path,
    infobase: Path,
    evidence_root: Path,
    onec_bin: Path,
    apache_name: str,
    publication_name: str,
) -> Cc1cWebTestSettings:
    return Cc1cWebTestSettings(
        run_id=_RUN_ID,
        run_root=run_root,
        infobase_path=infobase,
        evidence_root=evidence_root,
        cc_skills_root=run_root / "cc-1c-skills",
        runtime_root=run_root / "enterprise-runtime",
        onec_bin=onec_bin,
        apache_root=run_root / apache_name,
        publication_name=publication_name,
        port=_free_port(),
    )


def _structured_payload(result: OperationResult[OneCTestObservation]) -> dict[str, Any]:
    refs = [item for item in result.evidence if item.kind is EvidenceKind.TEST_RESULT]
    assert len(refs) == 1
    return cast(
        dict[str, Any],
        json.loads(Path(refs[0].location).read_text(encoding="utf-8")),
    )


async def _run_scenario(
    scenario: AcceptanceScenario,
    settings: Cc1cWebTestSettings,
    evidence_root: Path,
) -> OperationResult[OneCTestObservation]:
    adapter = EnterpriseAcceptanceAdapter(
        (scenario,),
        Cc1cWebTestBackend(settings),
        evidence_root=evidence_root,
    )
    try:
        return await adapter.run_test(
            scenario.scenario_id,
            OperationControls(timeout_seconds=120.0),
        )
    finally:
        await adapter.close()


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_enterprise_acceptance_pass_and_controlled_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = _require_windows_onec()
    runner = WindowsOwnedTreeRunner()
    run_root = tmp_path / "enterprise-run"
    seed_infobase = run_root / "seed"
    infobase = run_root / "fixture"
    run_root.mkdir()
    (run_root / ".onec-ai-disposable-test").write_text(_RUN_ID, encoding="utf-8")

    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "enterprise-integration-results"
    )
    diagnostics = diagnostics_parent / f"enterprise-{uuid4().hex}"
    evidence_root = diagnostics / "evidence"
    evidence_root.mkdir(parents=True)

    try:
        await _run_setup_phase(
            runner,
            executable,
            ("CREATEINFOBASE", f"File={seed_infobase};"),
            diagnostics,
            "00-create-infobase",
        )
        assert (seed_infobase / "1Cv8.1CD").is_file()
        seed_infobase.rename(infobase)

        await _run_setup_phase(
            runner,
            executable,
            (
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(FIXTURE),
                "-Format",
                "Hierarchical",
                "/DisableStartupDialogs",
            ),
            diagnostics,
            "10-load-fixture",
        )
        await _run_setup_phase(
            runner,
            executable,
            (
                "DESIGNER",
                "/F",
                str(infobase),
                "/UpdateDBCfg",
                "/DisableStartupDialogs",
            ),
            diagnostics,
            "11-update-db",
        )
        await _prepare_runtime(runner, run_root, diagnostics)

        node_root = run_root / "enterprise-runtime" / "node"
        monkeypatch.setenv("PATH", f"{node_root}{os.pathsep}{os.environ.get('PATH', '')}")

        passing = _scenario("fixture.enterprise.pass", "КРЛФ ПС")
        pass_result = await _run_scenario(
            passing,
            _settings(
                run_root=run_root,
                infobase=infobase,
                evidence_root=evidence_root,
                onec_bin=executable.parent,
                apache_name="apache-pass",
                publication_name="fixturepass",
            ),
            evidence_root,
        )
        assert pass_result.status is OperationStatus.SUCCEEDED
        assert pass_result.value is not None and pass_result.value.passed
        assert not any(
            item.code == "enterprise.cleanup-unconfirmed" for item in pass_result.diagnostics
        )
        pass_payload = _structured_payload(pass_result)
        assert pass_payload["outcome"] == "passed"
        assert [step["step_id"] for step in pass_payload["steps"]] == ["ready", "section"]
        assert all(step["passed"] for step in pass_payload["steps"])

        failing = _scenario("fixture.enterprise.fail", "ONEC_AI_MISSING_SECTION")
        fail_result = await _run_scenario(
            failing,
            _settings(
                run_root=run_root,
                infobase=infobase,
                evidence_root=evidence_root,
                onec_bin=executable.parent,
                apache_name="apache-fail",
                publication_name="fixturefail",
            ),
            evidence_root,
        )
        assert fail_result.status is OperationStatus.FAILED
        assert fail_result.failure is not None
        assert fail_result.failure.kind is FailureKind.ACCEPTANCE_TEST
        assert not any(
            item.code == "enterprise.cleanup-unconfirmed" for item in fail_result.diagnostics
        )
        fail_payload = _structured_payload(fail_result)
        assert fail_payload["outcome"] == "assertion-failed"
        assert fail_payload["steps"][-1]["step_id"] == "section"
        assert fail_payload["steps"][-1]["passed"] is False
    finally:
        shutil.rmtree(run_root, ignore_errors=False)
