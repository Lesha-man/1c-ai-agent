from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from agent._planner_state import apply_plan
from agent.change_policy import MutationTarget
from agent.executor import ExecutionDecision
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
from integrations.cc_1c_skills.extension_metadata import PinnedExtensionMetadataMaterializer
from integrations.cc_1c_skills.metadata import PinnedMetadataEditor
from integrations.change_mode_tools import ChangeModeOneCTools
from integrations.extension_metadata_target import assess_extension_metadata_target
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from integrations.local_runtime_extension_mode import _extension_metadata_initial_dump_paths
from integrations.onec_cli import AsyncOwnedProcessRunner, resolve_onec_executable
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from integrations.runtime_tools import ProductOneCTools
from tests.executor_test_support import NOW
from tests.integration.test_executor_onec_integration import FIXTURE, ROOT, _run_setup_phase
from tests.realistic.extension_metadata_task import (
    METADATA_EXTENSION_ATTRIBUTE,
    METADATA_EXTENSION_TARGET,
    build_structural_metadata_extension_plan,
    structural_metadata_extension_task,
)
from tools.metadata import (
    AddAttributeRequest,
    AddTabularSectionAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataMutationRequest,
    MetadataOperationName,
    MetadataTools,
)
from tools.metadata_inspection import MetadataInspectionRequest, MetadataOwnership
from tools.onec import (
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    MutationEffect,
    OneCTools,
    OperationControls,
    OperationStatus,
    ResourceKind,
    ResourceRef,
)
from tools.workspace import Workspace

_EXTENSION_NAME = "Issue95MetadataExtension"
_CATALOG_TARGET = METADATA_EXTENSION_TARGET
_DOCUMENT_TARGET = ConfigurationTarget("Document", "ExtensionDocumentTarget")
_TABULAR_CATALOG_TARGET = ConfigurationTarget("Catalog", "ExtensionCatalogTarget")
_CATALOG_ATTRIBUTE = METADATA_EXTENSION_ATTRIBUTE
_DOCUMENT_ATTRIBUTE = MetadataAttributeDefinition(
    "Issue95DocumentField",
    MetadataAttributeType.boolean(),
)
_TABULAR_ATTRIBUTE = MetadataAttributeDefinition(
    "Discount",
    MetadataAttributeType.number(15, 2),
)
_OBJECT_FORM = "ObjectForm"


class _ManifestOnlyBaseTools:
    """Capability surface that extension mode replaces before any platform mutation."""

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                _capability(
                    CapabilityName.DUMP_OBJECTS,
                    MutationEffect.WORKSPACE,
                    partial=True,
                ),
                _capability(
                    CapabilityName.LOAD_CHANGES,
                    MutationEffect.INFOBASE,
                    partial=True,
                ),
                _capability(
                    CapabilityName.CHECK_CONFIGURATION,
                    MutationEffect.READ_ONLY,
                ),
                _capability(
                    CapabilityName.UPDATE_DATABASE,
                    MutationEffect.INFOBASE,
                ),
            )
        )


def _capability(
    name: CapabilityName,
    effect: MutationEffect,
    *,
    partial: bool = False,
) -> Capability:
    return Capability(
        name,
        True,
        effect,
        partial,
        effect is not MutationEffect.READ_ONLY,
        True,
    )


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _require_real_onec() -> Path:
    if os.name != "nt":
        pytest.fail("extension metadata real-1C gate requires the configured Windows runner")
    executable, reason = resolve_onec_executable(environ=os.environ)
    if executable is None:
        pytest.fail(reason or "configured real 1C executable is unavailable")
    return executable


def _require_powershell() -> Path:
    executable = shutil.which("powershell.exe") or shutil.which("powershell")
    if executable is None:
        pytest.fail("PowerShell is required for pinned cc-1c-skills acceptance")
    return Path(executable)


def _run_skill(
    powershell: Path,
    script: Path,
    arguments: tuple[str, ...],
    *,
    log: Path,
) -> None:
    if not script.is_file():
        pytest.fail(f"pinned cc-1c skill script is missing: {script}")
    completed = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *arguments,
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    log.write_text(
        f"stdout:\n{completed.stdout}\n\nstderr:\n{completed.stderr}\n",
        encoding="utf-8",
    )
    if completed.returncode != 0:
        pytest.fail(
            f"pinned cc-1c skill {script.name} failed with exit code "
            f"{completed.returncode}: {completed.stderr[-2000:]}"
        )


def _initialize_extension(
    skills_root: Path,
    powershell: Path,
    base_source: Path,
    extension_source: Path,
    run_root: Path,
) -> None:
    script = skills_root / ".claude" / "skills" / "cfe-init" / "scripts" / "cfe-init.ps1"
    _run_skill(
        powershell,
        script,
        (
            "-Name",
            _EXTENSION_NAME,
            "-ConfigPath",
            str(base_source),
            "-OutputDir",
            str(extension_source),
            "-Purpose",
            "Patch",
            "-NoRole",
        ),
        log=run_root / "cfe-init.log",
    )
    if not (extension_source / "Configuration.xml").is_file():
        pytest.fail("cfe-init did not create the task-owned extension source")


def _prepare_document_base(
    skills_root: Path,
    powershell: Path,
    base_source: Path,
    run_root: Path,
) -> None:
    spec = run_root / "document-target.json"
    spec.write_text(
        json.dumps(
            {
                "type": "Document",
                "name": _DOCUMENT_TARGET.name,
                "tabularSections": {
                    "Lines": ["Quantity: Number(15,3)"],
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    compile_script = (
        skills_root / ".claude" / "skills" / "meta-compile" / "scripts" / "meta-compile.ps1"
    )
    _run_skill(
        powershell,
        compile_script,
        (
            "-JsonPath",
            str(spec),
            "-OutputDir",
            str(base_source),
        ),
        log=run_root / "meta-compile-document.log",
    )
    target = base_source / "Documents" / f"{_DOCUMENT_TARGET.name}.xml"
    if not target.is_file():
        pytest.fail("meta-compile did not create the Document acceptance target")

    form_script = skills_root / ".claude" / "skills" / "form-add" / "scripts" / "form-add.ps1"
    _run_skill(
        powershell,
        form_script,
        (
            "-ObjectPath",
            str(target),
            "-FormName",
            _OBJECT_FORM,
            "-Purpose",
            "Object",
            "-SetDefault",
        ),
        log=run_root / "form-add-document.log",
    )


def _prepare_tabular_catalog_base(
    skills_root: Path,
    powershell: Path,
    base_source: Path,
    run_root: Path,
) -> None:
    spec = run_root / "catalog-tabular-target.json"
    spec.write_text(
        json.dumps(
            {
                "type": "Catalog",
                "name": _TABULAR_CATALOG_TARGET.name,
                "tabularSections": {
                    "Lines": ["Quantity: Number(15,3)"],
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    compile_script = (
        skills_root / ".claude" / "skills" / "meta-compile" / "scripts" / "meta-compile.ps1"
    )
    _run_skill(
        powershell,
        compile_script,
        (
            "-JsonPath",
            str(spec),
            "-OutputDir",
            str(base_source),
        ),
        log=run_root / "meta-compile-catalog-tabular.log",
    )
    target = base_source / "Catalogs" / f"{_TABULAR_CATALOG_TARGET.name}.xml"
    if not target.is_file():
        pytest.fail("meta-compile did not create the Catalog tabular acceptance target")

    form_script = skills_root / ".claude" / "skills" / "form-add" / "scripts" / "form-add.ps1"
    _run_skill(
        powershell,
        form_script,
        (
            "-ObjectPath",
            str(target),
            "-FormName",
            _OBJECT_FORM,
            "-Purpose",
            "Object",
            "-SetDefault",
        ),
        log=run_root / "form-add-catalog-tabular.log",
    )


def _borrow_tabular_catalog_with_all_children(
    skills_root: Path,
    powershell: Path,
    base_source: Path,
    extension_source: Path,
    run_root: Path,
) -> None:
    script = skills_root / ".claude" / "skills" / "cfe-borrow" / "scripts" / "cfe-borrow.ps1"
    _run_skill(
        powershell,
        script,
        (
            "-ExtensionPath",
            str(extension_source),
            "-ConfigPath",
            str(base_source),
            "-Object",
            f"{_TABULAR_CATALOG_TARGET.reference}.Form.{_OBJECT_FORM}",
            "-BorrowMainAttribute",
            "All",
        ),
        log=run_root / "cfe-borrow-catalog-tabular-all.log",
    )


def _request(case_name: str) -> tuple[MetadataOperationName, MetadataMutationRequest]:
    if case_name == "catalog-attribute":
        return (
            MetadataOperationName.ADD_ATTRIBUTE,
            AddAttributeRequest(_CATALOG_TARGET, _CATALOG_ATTRIBUTE),
        )
    if case_name == "document-attribute":
        return (
            MetadataOperationName.ADD_ATTRIBUTE,
            AddAttributeRequest(_DOCUMENT_TARGET, _DOCUMENT_ATTRIBUTE),
        )
    if case_name == "catalog-tabular-attribute":
        return (
            MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
            AddTabularSectionAttributeRequest(
                _TABULAR_CATALOG_TARGET,
                "Lines",
                _TABULAR_ATTRIBUTE,
            ),
        )
    raise AssertionError(f"unknown extension metadata acceptance case: {case_name}")


def _plan_and_state(
    operation: MetadataOperationName,
    request: MetadataMutationRequest,
    case_name: str,
) -> tuple[TaskState, Plan]:
    if case_name == "catalog-attribute":
        state, plan = build_structural_metadata_extension_plan(
            structural_metadata_extension_task(),
            now=NOW,
        )
        planned = plan.metadata_requests[0]
        assert planned.operation is operation
        assert planned.request == request
        return state, plan

    designer = AcceptanceCriterion(
        f"{case_name}-designer-clean",
        1,
        "The task-owned extension remains structurally valid in Designer.",
        VerificationKind.DESIGNER,
    )
    database = AcceptanceCriterion(
        f"{case_name}-database-updated",
        1,
        "The disposable TEST database contains the extension structural update.",
        VerificationKind.DATABASE,
    )
    plan = Plan(
        plan_id=f"plan-issue95-{case_name}",
        revision=1,
        task_id=f"task-issue95-{case_name}",
        task_goal=f"Apply typed extension metadata operation {operation.value}.",
        rationale="Exercise the repository-owned typed extension metadata route on real 1C.",
        change_class=PlanChangeClass.METADATA,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(
            PlannedResource(
                "target",
                PlannedResourceKind.CONFIGURATION_TARGET,
                request.target.reference,
                True,
                "Exact logical-base metadata target for the disposable acceptance fixture.",
                ("issue95-real-onec",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "dump",
                PlanStepKind.IMPLEMENTATION,
                "Resolve/materialize and dump the exact task-extension metadata target.",
                ("target",),
                (CapabilityName.DUMP_OBJECTS,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Load only the digest-bound structural metadata change into the task extension.",
                ("target",),
                (CapabilityName.LOAD_CHANGES,),
                ("dump",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.UPDATE_DATABASE,
        ),
        preconditions=(
            "A fresh disposable TEST infobase is loaded from the immutable base source.",
        ),
        risks=("Structural metadata requires an authoritative extension UpdateDBCfg.",),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer-check",
                VerificationKind.DESIGNER,
                "Run extension-scoped CheckConfig after the typed edit.",
                ("target",),
                (designer.criterion_id,),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "database-check",
                VerificationKind.DATABASE,
                "Require current-attempt extension UpdateDBCfg evidence.",
                ("target",),
                (database.criterion_id,),
                CapabilityName.UPDATE_DATABASE,
            ),
        ),
        acceptance_criteria=(designer, database),
        provenance_ids=(),
        metadata_requests=(MetadataPlanRequest(operation, request),),
    )
    state = TaskState.create(
        task_id=plan.task_id,
        goal=plan.task_goal,
        created_at=NOW,
    ).transition(TaskStatus.PLANNING, updated_at=NOW)
    return apply_plan(state, plan, now=NOW), plan


async def _load_extension_baseline(
    adapter: OneCExtensionAdapter,
    controls: OperationControls,
) -> None:
    loaded = await adapter.reload_source(controls)
    assert loaded.status is OperationStatus.SUCCEEDED
    checked = await adapter.check_configuration(controls)
    assert checked.status is OperationStatus.SUCCEEDED
    updated = await adapter.update_database(controls)
    assert updated.status is OperationStatus.SUCCEEDED
    assert updated.affected_resources == (
        ResourceRef(ResourceKind.CONFIGURATION, "infobase-configuration"),
    )


def _assert_effective_semantics(
    workspace: ExtensionScopedRuntimeWorkspace,
    request: MetadataMutationRequest,
) -> tuple[str, str]:
    inspection_workspace = workspace.metadata_mutation_workspace()
    base = inspection_workspace.inspect_metadata(
        MetadataInspectionRequest(request.target, MetadataOwnership.BASE)
    )
    extension = inspection_workspace.inspect_metadata(
        MetadataInspectionRequest(request.target, MetadataOwnership.EXTENSION)
    )

    if isinstance(request, AddAttributeRequest):
        assert all(
            item.name.casefold() != request.attribute.name.casefold() for item in base.attributes
        )
        member = next(
            item
            for item in extension.attributes
            if item.name.casefold() == request.attribute.name.casefold()
        )
    else:
        base_section = next(
            item
            for item in base.tabular_sections
            if item.name.casefold() == request.tabular_section.casefold()
        )
        assert all(
            item.name.casefold() != request.attribute.name.casefold()
            for item in base_section.attributes
        )
        extension_section = next(
            item
            for item in extension.tabular_sections
            if item.name.casefold() == request.tabular_section.casefold()
        )
        member = next(
            item
            for item in extension_section.attributes
            if item.name.casefold() == request.attribute.name.casefold()
        )

    assert member.type_summary is not None
    return base.provenance.source_sha256, extension.provenance.source_sha256


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.parametrize(
    "case_name",
    ("catalog-attribute", "document-attribute", "catalog-tabular-attribute"),
)
@pytest.mark.asyncio
async def test_real_onec_typed_extension_metadata_operations(
    case_name: str,
) -> None:
    executable = _require_real_onec()
    powershell = _require_powershell()
    operation, request = _request(case_name)
    run_root = ROOT / ".tmp-integration" / f"issue95-extension-metadata-{case_name}-{uuid4().hex}"
    base_source = run_root / "base-source"
    extension_source = run_root / "extension-source"
    infobase = run_root / "infobase"
    seed = run_root / "seed-infobase"
    extension_evidence = run_root / "extension-evidence"
    skills_root = run_root / "cc-1c-skills"
    diagnostics = Path(os.environ.get("CI_RESULTS_DIR", str(run_root / "diagnostics")))
    workspace: ExtensionScopedRuntimeWorkspace | None = None

    run_root.mkdir(parents=True, exist_ok=False)
    shutil.copytree(FIXTURE, base_source)
    materialized_skills = materialize_cc_1c_skills(skills_root)
    try:
        if case_name == "document-attribute":
            _prepare_document_base(
                materialized_skills,
                powershell,
                base_source,
                run_root,
            )
        elif case_name == "catalog-tabular-attribute":
            _prepare_tabular_catalog_base(
                materialized_skills,
                powershell,
                base_source,
                run_root,
            )
        base_before_extension_tooling = _tree_digest(base_source)
        _initialize_extension(
            materialized_skills,
            powershell,
            base_source,
            extension_source,
            run_root,
        )
        if case_name == "catalog-tabular-attribute":
            _borrow_tabular_catalog_with_all_children(
                materialized_skills,
                powershell,
                base_source,
                extension_source,
                run_root,
            )
        assert _tree_digest(base_source) == base_before_extension_tooling
        base_before_operation = _tree_digest(base_source)

        _run_setup_phase(
            executable,
            ["CREATEINFOBASE", f"File={seed};"],
            run_root,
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
                str(base_source),
                "-Format",
                "Hierarchical",
                "/DisableStartupDialogs",
            ],
            run_root,
            "10-load-base",
        )
        _run_setup_phase(
            executable,
            [
                "DESIGNER",
                "/F",
                str(infobase),
                "/UpdateDBCfg",
                "/DisableStartupDialogs",
            ],
            run_root,
            "11-update-base",
        )

        workspace = ExtensionScopedRuntimeWorkspace(
            base_source,
            extension_source,
            base_state_root=run_root / "base-state",
            extension_state_root=run_root / "extension-state",
        )
        baseline = workspace.create_task_baseline()
        workspace.bind_target(MutationTarget.EXTENSION)

        assessment = assess_extension_metadata_target(
            base_source,
            extension_source,
            operation,
            request.target,
        )
        assert assessment.supported, assessment.reason
        binding = assessment.binding
        assert binding is not None

        if case_name in {"catalog-attribute", "document-attribute"}:
            assert "will be materialized" in assessment.reason
        else:
            assert "already exists" in assessment.reason
            preseed = workspace.metadata_mutation_workspace().inspect_metadata(
                MetadataInspectionRequest(request.target, MetadataOwnership.EXTENSION)
            )
            section = next(
                item for item in preseed.tabular_sections if item.name.casefold() == "lines"
            )
            assert any(item.name.casefold() == "quantity" for item in section.attributes)

        controls = OperationControls(timeout_seconds=180.0)
        extension = OneCExtensionAdapter(
            OneCExtensionSettings(
                infobase,
                extension_source,
                _EXTENSION_NAME,
                extension_evidence,
                executable,
                disposable_test_infobase=True,
            )
        )
        await _load_extension_baseline(extension, controls)

        materializer = PinnedExtensionMetadataMaterializer(
            base_source,
            extension_source,
            materialized_skills,
            AsyncOwnedProcessRunner(),
            powershell_executable=powershell,
        )
        tools = ChangeModeOneCTools(
            cast(ProductOneCTools, _ManifestOnlyBaseTools()),
            extension,
            workspace,
            extension_metadata_materializer=materializer,
            extension_metadata_binding=lambda target: binding if target == request.target else None,
        )
        metadata_tools = PinnedMetadataEditor(
            extension_source,
            materialized_skills,
            AsyncOwnedProcessRunner(),
            powershell_executable=powershell,
        )
        state, plan = _plan_and_state(operation, request, case_name)
        execution = await MetadataPlanExecutor(
            cast(MetadataTools, metadata_tools),
            cast(OneCTools, tools),
            cast(Workspace, workspace.metadata_mutation_workspace()),
            initial_dump_additional_paths=_extension_metadata_initial_dump_paths,
        ).execute(
            state,
            plan,
            attempt_id=f"issue95-{case_name}-attempt-1",
            now=NOW,
            controls=controls,
        )

        assert execution.decision is ExecutionDecision.SUCCEEDED, execution.reason
        assert execution.state.status is TaskStatus.VERIFYING
        assert any(
            item.source
            in {
                "MetadataTools.attest_attribute",
                "MetadataTools.attest_tabular_section_attribute",
            }
            for item in execution.state.evidence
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

        base_sha, extension_sha = _assert_effective_semantics(workspace, request)
        assert _tree_digest(base_source) == base_before_operation
        _, scopes = workspace.diff_with_scope_summary(baseline)
        base_scope = scopes[MutationTarget.BASE_CONFIGURATION.value]
        extension_scope = scopes[MutationTarget.EXTENSION.value]
        assert isinstance(base_scope, dict) and base_scope["changed_files"] == 0
        assert isinstance(extension_scope, dict) and extension_scope["changed_files"] >= 1

        diagnostics.mkdir(parents=True, exist_ok=True)
        (diagnostics / f"issue95-extension-metadata-{case_name}.json").write_text(
            json.dumps(
                {
                    "case": case_name,
                    "operation": operation.value,
                    "target": request.target.reference,
                    "attribute": request.attribute.name,
                    "base_unchanged": True,
                    "base_source_sha256": base_sha,
                    "extension_source_sha256": extension_sha,
                    "task_status": report.state.status.value,
                    "criteria": [item.outcome.value for item in report.results],
                    "real_onec": True,
                    "skipped": False,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        if workspace is not None:
            workspace.cleanup()
        if run_root.exists():
            shutil.rmtree(run_root, ignore_errors=False)
