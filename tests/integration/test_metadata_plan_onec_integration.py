from __future__ import annotations

import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent._planner_state import apply_plan
from agent.metadata_plan_executor import MetadataPlanExecutor
from agent.planner import (
    ExpectedMutationClass,
    MetadataPlanRequest,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from agent.verifier import AcceptanceVerifier
from integrations.cc_1c_skills.bootstrap import materialize as materialize_cc_1c_skills
from integrations.cc_1c_skills.metadata import PinnedMetadataEditor
from integrations.onec_cli import AsyncOwnedProcessRunner, OneCCliAdapter, OneCCliSettings
from integrations.onec_mcp import OneCMcpTools, materialize_onec_mcp
from integrations.workspace import FilesystemWorkspace
from tests.integration.test_executor_onec_integration import (
    FIXTURE,
    ROOT,
    _mcp_settings,
    _require_windows_onec,
    _run_setup_phase,
)
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataOperationName,
    MetadataTools,
)
from tools.onec import (
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    ResourceRef,
    SourcePath,
)
from tools.workspace import Workspace, WorkspacePath

TARGET = ConfigurationTarget("Catalog", "MetadataTarget")
SOURCE = SourcePath("Catalogs/MetadataTarget.xml")
ATTRIBUTE = MetadataAttributeDefinition("NewField", MetadataAttributeType.string(50))
REQUEST = AddAttributeRequest(TARGET, ATTRIBUTE)
NOW = "2026-08-15T00:00:00Z"


class _MetadataExecutorTools:
    def __init__(self, mcp: OneCMcpTools, cli: OneCCliAdapter) -> None:
        self._mcp = mcp
        self._cli = cli

    def capabilities(self) -> CapabilityManifest:
        mcp = self._mcp.capabilities()
        cli = self._cli.capabilities()
        return CapabilityManifest(
            (
                mcp.require(CapabilityName.DUMP_OBJECTS),
                mcp.require(CapabilityName.LOAD_CHANGES),
                cli.require(CapabilityName.CHECK_CONFIGURATION),
                cli.require(CapabilityName.UPDATE_DATABASE),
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
        return await self._cli.update_database(controls)


def _plan_and_state() -> tuple[Plan, TaskState]:
    designer = AcceptanceCriterion(
        "designer-clean",
        1,
        "The resulting metadata configuration is structurally valid in Designer.",
        VerificationKind.DESIGNER,
    )
    database = AcceptanceCriterion(
        "database-updated",
        1,
        "The database configuration contains the structural metadata change.",
        VerificationKind.DATABASE,
    )
    plan = Plan(
        plan_id="plan-real-metadata-29",
        revision=1,
        task_id="task-real-metadata-29",
        task_goal="Add a String(50) NewField attribute to the existing MetadataTarget catalog.",
        rationale="Use one typed pinned metadata edit on the exact disposable catalog target.",
        change_class=PlanChangeClass.METADATA,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(
            PlannedResource(
                "target",
                PlannedResourceKind.CONFIGURATION_TARGET,
                TARGET.reference,
                True,
                "The disposable fixture contains this exact generated catalog.",
                ("fixture-target",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "author",
                PlanStepKind.IMPLEMENTATION,
                "Dump and author the exact existing catalog metadata.",
                ("target",),
                (CapabilityName.DUMP_OBJECTS,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Partially load only the attested catalog metadata source.",
                ("target",),
                (CapabilityName.LOAD_CHANGES,),
                ("author",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.UPDATE_DATABASE,
        ),
        preconditions=("The generated catalog is loaded into the disposable infobase.",),
        risks=("Structural metadata requires an authoritative database configuration update.",),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer-check",
                VerificationKind.DESIGNER,
                "Run an independent Designer configuration check.",
                ("target",),
                ("designer-clean",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "database-check",
                VerificationKind.DATABASE,
                "Use current-attempt UpdateDBCfg evidence.",
                ("target",),
                ("database-updated",),
                CapabilityName.UPDATE_DATABASE,
            ),
        ),
        acceptance_criteria=(designer, database),
        provenance_ids=(),
        metadata_requests=(MetadataPlanRequest(MetadataOperationName.ADD_ATTRIBUTE, REQUEST),),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    return plan, apply_plan(state, plan, now=NOW)


def _compile_catalog(skills_root: Path, fixture_source: Path, run_root: Path) -> Path:
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        pytest.fail("PowerShell is required for the pinned cc-1c-skills real-1C gate")
    spec = run_root / "metadata-target.json"
    spec.write_text(
        json.dumps({"type": "Catalog", "name": TARGET.name}, ensure_ascii=False),
        encoding="utf-8",
    )
    script = skills_root / ".claude" / "skills" / "meta-compile" / "scripts" / "meta-compile.ps1"
    if not script.is_file():
        pytest.fail(f"pinned meta-compile script is missing: {script}")
    completed = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-JsonPath",
            str(spec),
            "-OutputDir",
            str(fixture_source),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    (run_root / "meta-compile.log").write_text(
        f"stdout:\n{completed.stdout}\n\nstderr:\n{completed.stderr}\n",
        encoding="utf-8",
    )
    if completed.returncode != 0:
        pytest.fail(
            f"pinned meta-compile failed with exit code {completed.returncode}: "
            f"{completed.stderr[-2000:]}"
        )
    generated = fixture_source / SOURCE.value
    if not generated.is_file():
        pytest.fail(f"meta-compile did not create {SOURCE.value}")
    configuration = (fixture_source / "Configuration.xml").read_text(encoding="utf-8")
    if TARGET.name not in configuration:
        pytest.fail("meta-compile did not register the generated catalog in Configuration.xml")
    return Path(powershell)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _assert_string_attribute(path: Path) -> None:
    root = ET.parse(path).getroot()
    matching: list[ET.Element] = []
    for element in root.iter():
        if _local_name(element.tag) != "Attribute":
            continue
        properties = next(
            (child for child in element if _local_name(child.tag) == "Properties"),
            None,
        )
        if properties is None:
            continue
        name = next(
            (
                (child.text or "").strip()
                for child in properties
                if _local_name(child.tag) == "Name"
            ),
            "",
        )
        if name == ATTRIBUTE.name:
            matching.append(properties)
    assert len(matching) == 1
    properties = matching[0]
    type_node = next(
        (child for child in properties if _local_name(child.tag) == "Type"),
        None,
    )
    assert type_node is not None
    type_values = {
        (node.text or "").strip()
        for node in type_node.iter()
        if node is not type_node and _local_name(node.tag) == "Type"
    }
    lengths = {
        (node.text or "").strip() for node in type_node.iter() if _local_name(node.tag) == "Length"
    }
    assert "xs:string" in type_values
    assert "50" in lengths


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_real_onec_typed_metadata_plan_roundtrip() -> None:
    executable = _require_windows_onec()
    run_root = ROOT / ".tmp-integration" / f"metadata-plan-{uuid4().hex}"
    fixture_source = run_root / "fixture-source"
    skills_root = run_root / "cc-1c-skills"
    mcp_root = run_root / "onec-mcp"
    source_root = run_root / "workspace"
    source_state = run_root / "workspace-state"
    verify_root = run_root / "verify-workspace"
    infobase = run_root / "infobase"
    seed = run_root / "seed-infobase"
    evidence_root = run_root / "cli-evidence"
    mcp_evidence = run_root / "mcp-evidence"
    verify_mcp_evidence = run_root / "verify-mcp-evidence"
    diagnostics = Path(os.environ.get("CI_RESULTS_DIR", str(run_root / "diagnostics")))
    run_root.mkdir(parents=True, exist_ok=False)
    shutil.copytree(FIXTURE, fixture_source)
    source_root.mkdir()
    verify_root.mkdir()
    mcp: OneCMcpTools | None = None
    verifier_mcp: OneCMcpTools | None = None
    workspace: FilesystemWorkspace | None = None
    try:
        materialized_skills = materialize_cc_1c_skills(skills_root)
        powershell = _compile_catalog(materialized_skills, fixture_source, run_root)
        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed};"],
            run_root,
            "create-infobase",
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
            run_root,
            "load-fixture",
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
                evidence_root=evidence_root,
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        tools = _MetadataExecutorTools(mcp, cli)
        workspace = FilesystemWorkspace(
            source_root,
            state_root=source_state,
            allowed_roots=(WorkspacePath(SOURCE.value),),
        )
        metadata_tools = PinnedMetadataEditor(
            source_root,
            materialized_skills,
            AsyncOwnedProcessRunner(),
            powershell_executable=powershell,
        )
        plan, state = _plan_and_state()
        controls = OperationControls(timeout_seconds=120)
        execution = await MetadataPlanExecutor(
            cast(MetadataTools, metadata_tools),
            cast(OneCTools, tools),
            cast(Workspace, workspace),
        ).execute(
            state,
            plan,
            attempt_id="real-metadata-attempt-1",
            now=NOW,
            controls=controls,
        )
        assert execution.decision.value == "succeeded", execution.reason
        assert execution.state.status is TaskStatus.VERIFYING
        assert any(
            item.source == "MetadataTools.attest_attribute" for item in execution.state.evidence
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
        scope = OperationScope.partial((ResourceRef.from_target(TARGET),))
        redump = await verifier_mcp.dump_objects(
            (TARGET,),
            scope,
            OperationControls(timeout_seconds=60),
        )
        assert redump.succeeded
        assert redump.value is not None and SOURCE in redump.value
        _assert_string_attribute(verify_root / SOURCE.value)

        diagnostics.mkdir(parents=True, exist_ok=True)
        (diagnostics / "metadata-real-1c-result.json").write_text(
            json.dumps(
                {
                    "target": TARGET.reference,
                    "attribute": ATTRIBUTE.name,
                    "type": "String(50)",
                    "task_status": report.state.status.value,
                    "criteria": [item.outcome.value for item in report.results],
                    "production_fresh_redump_attested": True,
                    "independent_fresh_redump": True,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        if verifier_mcp is not None:
            await verifier_mcp.close()
        if mcp is not None:
            await mcp.close()
        if workspace is not None:
            workspace.cleanup()
        if run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)
