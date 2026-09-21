from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent.form_executor import FormExecutor
from agent.state import TaskStatus
from agent.verifier import AcceptanceVerifier
from integrations.cc_1c_skills.bootstrap import materialize as materialize_cc_1c_skills
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.enterprise import (
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
    Cc1cWebTestBackend,
    EnterpriseAcceptanceAdapter,
)
from integrations.enterprise._cc1c_process import WindowsOwnedTreeRunner
from integrations.onec_cli import AsyncOwnedProcessRunner, OneCCliAdapter, OneCCliSettings
from integrations.onec_mcp import OneCMcpTools, materialize_onec_mcp
from integrations.workspace import FilesystemWorkspace
from tests.executor_test_support import NOW
from tests.integration.test_enterprise_real_1c import _prepare_runtime, _settings
from tests.integration.test_executor_onec_integration import (
    FIXTURE,
    ROOT,
    _mcp_settings,
    _require_windows_onec,
    _run_setup_phase,
)
from tests.test_form_executor import FORM, FORM_WS, REQUEST, TARGET, _state_and_plan
from tools.forms import FormTools
from tools.onec import (
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SourcePath,
)
from tools.onec import (
    TestObservation as OneCTestObservation,
)
from tools.onec import (
    TestScenarioId as OneCTestScenarioId,
)
from tools.workspace import Workspace

# Reuse the Enterprise integration settings helper, whose disposable marker identity is fixed.
_RUN_ID = "enterprise-real"
_SCENARIO_ID = OneCTestScenarioId("enterprise")
_VALUE_SCENARIO_ID = OneCTestScenarioId("enterprise-field-value")
_IMPOSSIBLE_CODE_VALUE = "ONEC_AI_IMPOSSIBLE_EXPECTED_VALUE"
_SET_CODE_VALUE = "93"


class _FormExecutorTools:
    def __init__(
        self,
        mcp: OneCMcpTools,
        cli: OneCCliAdapter,
        enterprise: EnterpriseAcceptanceAdapter,
    ) -> None:
        self._mcp = mcp
        self._cli = cli
        self._enterprise = enterprise
        self.update_database_calls = 0

    def capabilities(self) -> CapabilityManifest:
        mcp = self._mcp.capabilities()
        cli = self._cli.capabilities()
        enterprise = self._enterprise.capabilities()
        return CapabilityManifest(
            (
                mcp.require(CapabilityName.DUMP_OBJECTS),
                mcp.require(CapabilityName.LOAD_CHANGES),
                cli.require(CapabilityName.CHECK_CONFIGURATION),
                cli.require(CapabilityName.UPDATE_DATABASE),
                enterprise.require(CapabilityName.RUN_TEST),
            )
        )

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        return await self._mcp.dump_objects(targets, scope, controls)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        return await self._mcp.load_changes(paths, scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        return await self._cli.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls,
    ) -> OperationResult[None]:
        self.update_database_calls += 1
        return await self._cli.update_database(controls)

    async def run_test(
        self,
        scenario: OneCTestScenarioId,
        controls: OperationControls,
    ) -> OperationResult[OneCTestObservation]:
        return await self._enterprise.run_test(scenario, controls)


def _add_baseline_form(skills_root: Path, fixture_source: Path, run_root: Path) -> Path:
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        pytest.fail("PowerShell is required for the pinned form-add real-1C gate")
    script = skills_root / ".claude" / "skills" / "form-add" / "scripts" / "form-add.ps1"
    if not script.is_file():
        pytest.fail(f"pinned form-add script is missing: {script}")
    completed = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-ObjectPath",
            str(fixture_source / "Catalogs" / "GoldenItem.xml"),
            "-FormName",
            REQUEST.form_name,
            "-Synonym",
            "Golden item",
            "-Purpose",
            "Object",
            "-SetDefault",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    (run_root / "form-add.log").write_text(
        f"stdout:\n{completed.stdout}\n\nstderr:\n{completed.stderr}\n",
        encoding="utf-8",
    )
    if completed.returncode != 0:
        pytest.fail(
            f"pinned form-add failed with exit code {completed.returncode}: "
            f"{completed.stderr[-2000:]}"
        )
    generated = fixture_source / FORM.value
    if not generated.is_file():
        pytest.fail(f"form-add did not create {FORM.value}")
    return Path(powershell)


def _expose_catalog_command(fixture_source: Path) -> None:
    subsystem = fixture_source / "Subsystems" / "КрлфПС.xml"
    text = subsystem.read_text(encoding="utf-8")
    anchor = '\t\t\t\t<xr:Item xsi:type="xr:MDObjectRef">CommonModule.М</xr:Item>'
    catalog = '\t\t\t\t<xr:Item xsi:type="xr:MDObjectRef">Catalog.GoldenItem</xr:Item>'
    if catalog in text:
        return
    if anchor not in text:
        pytest.fail("runtime fixture subsystem anchor for Catalog.GoldenItem is missing")
    subsystem.write_text(text.replace(anchor, f"{anchor}\n{catalog}", 1), encoding="utf-8")


def _scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=_SCENARIO_ID,
        name="Managed form field and command-panel navigation are usable",
        preconditions=("semantic form edit loaded into the disposable TEST infobase",),
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep("section", AcceptanceStepKind.NAVIGATE_SECTION, "КРЛФ ПС"),
            AcceptanceStep(
                "command-present",
                AcceptanceStepKind.ASSERT_COMMAND_PRESENT,
                "Golden item",
            ),
            AcceptanceStep("command", AcceptanceStepKind.OPEN_COMMAND, "Golden item"),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, REQUEST.control_name),
            AcceptanceStep(
                "set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                REQUEST.control_name,
                _SET_CODE_VALUE,
            ),
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                REQUEST.control_name,
                _SET_CODE_VALUE,
            ),
        ),
        timeout_seconds=120.0,
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )


def _form_only_scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=_SCENARIO_ID,
        name="Managed form field is visible and usable",
        preconditions=("semantic form edit loaded into the disposable TEST infobase",),
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, REQUEST.control_name),
            AcceptanceStep(
                "set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                REQUEST.control_name,
                _SET_CODE_VALUE,
            ),
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                REQUEST.control_name,
                _SET_CODE_VALUE,
            ),
        ),
        timeout_seconds=120.0,
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )


def _value_observation_scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        scenario_id=_VALUE_SCENARIO_ID,
        name="Managed form field returns its real semantic value",
        preconditions=("semantic form edit loaded into the disposable TEST infobase",),
        steps=(
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                "Catalog.GoldenItem",
            ),
            AcceptanceStep("field", AcceptanceStepKind.ASSERT_FIELD_USABLE, REQUEST.control_name),
            AcceptanceStep(
                "value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                REQUEST.control_name,
                _IMPOSSIBLE_CODE_VALUE,
            ),
        ),
        timeout_seconds=120.0,
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_real_onec_managed_form_semantic_edit_and_enterprise_attestation(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    run_root = ROOT / ".tmp-integration" / f"form-plan-{uuid4().hex}"
    fixture_source = run_root / "fixture-source"
    skills_root = run_root / "cc-1c-skills"
    mcp_root = run_root / "onec-mcp"
    source_root = run_root / "workspace"
    source_state = run_root / "workspace-state"
    verify_root = run_root / "verify-workspace"
    infobase = run_root / "infobase"
    seed = run_root / "seed-infobase"
    cli_evidence = run_root / "cli-evidence"
    mcp_evidence = run_root / "mcp-evidence"
    verify_mcp_evidence = run_root / "verify-mcp-evidence"
    configured_diagnostics = os.environ.get("CI_RESULTS_DIR")
    diagnostics_parent = (
        Path(configured_diagnostics)
        if configured_diagnostics
        else tmp_path / "form-integration-results"
    )
    diagnostics = diagnostics_parent / f"form-{uuid4().hex}"
    enterprise_evidence = diagnostics / "enterprise-evidence"

    run_root.mkdir(parents=True, exist_ok=False)
    (run_root / ".onec-ai-disposable-test").write_text(_RUN_ID, encoding="utf-8")
    shutil.copytree(FIXTURE, fixture_source)
    _expose_catalog_command(fixture_source)
    source_root.mkdir()
    verify_root.mkdir()
    diagnostics.mkdir(parents=True)
    enterprise_evidence.mkdir()

    mcp: OneCMcpTools | None = None
    verifier_mcp: OneCMcpTools | None = None
    workspace: FilesystemWorkspace | None = None
    enterprise: EnterpriseAcceptanceAdapter | None = None
    value_enterprise: EnterpriseAcceptanceAdapter | None = None
    try:
        materialized_skills = materialize_cc_1c_skills(skills_root)
        powershell = _add_baseline_form(materialized_skills, fixture_source, run_root)

        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed};"],
            diagnostics,
            "00-create-infobase",
        )
        seed.rename(infobase)
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(fixture_source),
                "-Format",
                "Hierarchical",
            ],
            diagnostics,
            "10-load-fixture-with-form",
        )
        _run_setup_phase(
            executable,
            ["DESIGNER", "/F", str(infobase), "/UpdateDBCfg"],
            diagnostics,
            "11-update-baseline-db",
        )

        materialize_onec_mcp(mcp_root)
        mcp = OneCMcpTools(
            _mcp_settings(
                upstream=mcp_root,
                executable=executable,
                infobase=infobase,
                workspace=source_root,
                evidence=mcp_evidence,
            )
        )
        manifest = await mcp.probe_capabilities(OperationControls(timeout_seconds=60))
        manifest.require(CapabilityName.DUMP_OBJECTS)
        manifest.require(CapabilityName.LOAD_CHANGES)

        cli = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=infobase,
                evidence_root=cli_evidence,
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        await _prepare_runtime(WindowsOwnedTreeRunner(), run_root, diagnostics)
        scenario = _scenario()
        enterprise = EnterpriseAcceptanceAdapter(
            (scenario,),
            Cc1cWebTestBackend(
                _settings(
                    run_root=run_root,
                    infobase=infobase,
                    evidence_root=enterprise_evidence,
                    onec_bin=executable.parent,
                    apache_name="apache-form",
                    publication_name="fixtureform",
                )
            ),
            evidence_root=enterprise_evidence,
        )
        tools = _FormExecutorTools(mcp, cli, enterprise)
        workspace = FilesystemWorkspace(
            source_root,
            state_root=source_state,
            allowed_roots=(FORM_WS,),
        )
        form_tools = PinnedFormEditor(
            source_root,
            materialized_skills,
            AsyncOwnedProcessRunner(),
            powershell_executable=powershell,
        )
        state, plan = _state_and_plan()
        controls = OperationControls(timeout_seconds=120)
        execution = await FormExecutor(
            cast(FormTools, form_tools),
            cast(OneCTools, tools),
            cast(Workspace, workspace),
        ).execute(
            state,
            plan,
            attempt_id="real-form-attempt-1",
            now=NOW,
            controls=controls,
        )

        assert execution.decision.value == "succeeded", execution.reason
        assert execution.state.status is TaskStatus.VERIFYING
        assert tools.update_database_calls == 1
        assert len(execution.source_mutations) == 1
        assert execution.source_mutations[0].path == FORM
        assert any(
            item.source == "FormTools.attest_bound_input_field" for item in execution.state.evidence
        )

        report = await AcceptanceVerifier(cast(OneCTools, tools)).verify(
            execution.state,
            plan,
            now=NOW,
            controls=controls,
        )
        assert report.completed
        assert report.state.status is TaskStatus.COMPLETED
        assert all(item.outcome.value == "passed" for item in report.results)

        await enterprise.close()
        enterprise = None
        value_scenario = _value_observation_scenario()
        value_enterprise = EnterpriseAcceptanceAdapter(
            (value_scenario,),
            Cc1cWebTestBackend(
                _settings(
                    run_root=run_root,
                    infobase=infobase,
                    evidence_root=enterprise_evidence,
                    onec_bin=executable.parent,
                    apache_name="apache-form-value",
                    publication_name="fixtureformvalue",
                )
            ),
            evidence_root=enterprise_evidence,
        )
        value_result = await value_enterprise.run_test(value_scenario.scenario_id, controls)
        assert value_result.status is OperationStatus.UNKNOWN
        assert value_result.failure is not None
        assert value_result.failure.kind is FailureKind.UNKNOWN_STATE
        assert value_result.value is not None and not value_result.value.passed
        assert tuple(item.step_id for item in value_result.value.steps) == (
            "ready",
            "open",
            "field",
            "value",
        )
        value_step = value_result.value.steps[-1]
        assert not value_step.passed
        assert value_step.observed_value is not None
        assert value_step.observed_value != _IMPOSSIBLE_CODE_VALUE
        assert len(value_step.observed_value) <= 1024
        assert any(
            item.code == "enterprise.failed-step" and "step=value" in item.message
            for item in value_result.diagnostics
        )
        await value_enterprise.close()
        value_enterprise = None

        await mcp.close()
        mcp = None
        verifier_mcp = OneCMcpTools(
            _mcp_settings(
                upstream=mcp_root,
                executable=executable,
                infobase=infobase,
                workspace=verify_root,
                evidence=verify_mcp_evidence,
            )
        )
        verify_manifest = await verifier_mcp.probe_capabilities(
            OperationControls(timeout_seconds=60)
        )
        verify_manifest.require(CapabilityName.DUMP_OBJECTS)
        form_target = ConfigurationTarget(
            TARGET.object_type,
            TARGET.name,
            ("Form", REQUEST.form_name),
        )
        form_scope = OperationScope.partial((ResourceRef.from_target(form_target),))
        redump = await verifier_mcp.dump_objects(
            (form_target,),
            form_scope,
            OperationControls(timeout_seconds=60),
        )
        assert redump.succeeded
        assert redump.value is not None and FORM in redump.value
        final_form = verify_root / FORM.value
        final_bytes = final_form.read_bytes()
        assert REQUEST.control_name.encode("utf-8") in final_bytes
        assert REQUEST.data_path.encode("utf-8") in final_bytes

        (diagnostics / "form-real-1c-result.json").write_text(
            json.dumps(
                {
                    "target": TARGET.reference,
                    "form": REQUEST.form_name,
                    "control": REQUEST.control_name,
                    "binding": REQUEST.data_path,
                    "task_status": report.state.status.value,
                    "criteria": [item.outcome.value for item in report.results],
                    "database_update_called": tools.update_database_calls,
                    "fresh_redump_attested": True,
                    "enterprise_field_attested": True,
                    "enterprise_field_value_set": _SET_CODE_VALUE,
                    "enterprise_field_value_observed": True,
                    "enterprise_command_panel_attested": True,
                    "enterprise_open_command_invoked": True,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        if value_enterprise is not None:
            await value_enterprise.close()
        if enterprise is not None:
            await enterprise.close()
        if verifier_mcp is not None:
            await verifier_mcp.close()
        if mcp is not None:
            await mcp.close()
        if workspace is not None:
            workspace.cleanup()
        if run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)
