from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import ChangeMode, MutationTarget
from agent.planner import Plan
from agent.state import TaskState
from integrations.cc_1c_skills.bootstrap import materialize as materialize_cc_1c_skills
from integrations.cc_1c_skills.extension_forms import PinnedExtensionFormMaterializer
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.change_mode import ChangeTargetStore, PolicyAwareInitialAuthor
from integrations.enterprise._cc1c_process import WindowsOwnedTreeRunner
from integrations.extension_form_target import assess_extension_form_target
from integrations.extension_module_policy import ExtensionModuleClass
from integrations.extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from integrations.onec_cli.process import AsyncOwnedProcessRunner
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tests.integration.test_enterprise_real_1c import (
    _prepare_runtime,
    _require_windows_onec,
    _run_scenario,
    _run_setup_phase,
    _settings,
    _structured_payload,
)
from tests.integration.test_form_onec_integration import (
    _add_baseline_form,
    _form_only_scenario,
)
from tests.realistic.extension_form_task import (
    GROUP_REQUEST as STRUCTURAL_GROUP_REQUEST,
)
from tests.realistic.extension_form_task import (
    ROOT_REQUEST as STRUCTURAL_ROOT_REQUEST,
)
from tests.realistic.extension_form_task import (
    extension_form_task,
    validate_extension_form_task,
)
from tests.realistic.extension_module_task import (
    FORM_EXTENSION_BEFORE,
    FORM_EXTENSION_SOURCE,
    build_form_module_extension_plan,
    form_module_extension_task,
)
from tests.test_form_executor import REQUEST
from tools.acceptance import (
    AcceptanceMutationMode,
    AcceptanceScenario,
    AcceptanceStep,
    AcceptanceStepKind,
)
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import (
    FailureKind,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    TestObservation,
    TestScenarioId,
)
from tools.workspace import WorkspacePath, WorkspaceSnapshot

ROOT = Path(__file__).resolve().parents[2]
BASE_FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"
EXTENSION_FIXTURE = ROOT / "fixtures" / "onec" / "TestExtension"
EXTENSION_NAME = "OneCAITestExtension"
_FORM_EVENT_HANDLER = "OneCAI_ПриОткрытии"
_GROUP_REQUEST = STRUCTURAL_GROUP_REQUEST
_NOW = "2026-09-08T00:00:00Z"


class _NoopAuthor:
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        del state, plan, controls
        return InitialAuthoringResult(InitialAuthoringDecision.SUCCEEDED, (), "pre-model task")


class _CheckpointStore:
    def __init__(self) -> None:
        self.snapshots: list[WorkspaceSnapshot] = []

    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> object:
        assert updated_at == state.updated_at
        self.snapshots.append(checkpoint)
        return object()


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _run_skill(
    powershell: Path,
    script: Path,
    arguments: tuple[str, ...],
    *,
    cwd: Path,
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
        cwd=cwd,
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


def _initial_extension_module() -> str:
    return f"""&НаКлиенте
Процедура {_FORM_EVENT_HANDLER}(Отказ)
\t{FORM_EXTENSION_BEFORE}
КонецПроцедуры
"""


async def _load_extension(
    executable: Path,
    infobase: Path,
    extension_source: Path,
    evidence: Path,
    controls: OperationControls,
) -> None:
    adapter = OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase,
            extension_source,
            EXTENSION_NAME,
            evidence,
            executable,
            disposable_test_infobase=True,
        )
    )
    loaded = await adapter.load_changes(
        (FORM_EXTENSION_SOURCE,),
        OperationScope.full(),
        controls,
    )
    assert loaded.status is OperationStatus.SUCCEEDED
    checked = await adapter.check_configuration(controls)
    assert checked.status is OperationStatus.SUCCEEDED
    updated = await adapter.update_database(controls)
    assert updated.status is OperationStatus.SUCCEEDED


async def _browser_case(
    executable: Path,
    base_source: Path,
    extension_source: Path,
    tmp_path: Path,
    name: str,
    *,
    scenario: AcceptanceScenario | None = None,
) -> tuple[OperationResult[TestObservation], dict[str, Any]]:
    runner = WindowsOwnedTreeRunner()
    run_root = tmp_path / f"{name}-run"
    seed = run_root / "seed"
    infobase = run_root / "infobase"
    diagnostics = tmp_path / "diagnostics" / name
    enterprise_evidence = diagnostics / "enterprise"
    extension_evidence = diagnostics / "extension"
    run_root.mkdir()
    diagnostics.mkdir(parents=True)
    enterprise_evidence.mkdir()
    (run_root / ".onec-ai-disposable-test").write_text("enterprise-real", encoding="utf-8")
    controls = OperationControls(timeout_seconds=180.0)
    try:
        await _run_setup_phase(
            runner,
            executable,
            ("CREATEINFOBASE", f"File={seed};"),
            diagnostics,
            "00-create-infobase",
        )
        seed.rename(infobase)
        await _run_setup_phase(
            runner,
            executable,
            (
                "DESIGNER",
                "/F",
                str(infobase),
                "/LoadConfigFromFiles",
                str(base_source),
                "-Format",
                "Hierarchical",
                "/DisableStartupDialogs",
            ),
            diagnostics,
            "10-load-base",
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
            "11-update-base",
        )
        await _load_extension(
            executable,
            infobase,
            extension_source,
            extension_evidence,
            controls,
        )
        await _prepare_runtime(runner, run_root, diagnostics)
        active_scenario = _form_only_scenario() if scenario is None else scenario
        result = await _run_scenario(
            active_scenario,
            _settings(
                run_root=run_root,
                infobase=infobase,
                evidence_root=enterprise_evidence,
                onec_bin=executable.parent,
                apache_name=f"apache-{name}",
                publication_name=f"form{name}",
            ),
            enterprise_evidence,
        )
        return result, _structured_payload(result)
    finally:
        shutil.rmtree(run_root, ignore_errors=False)


def _structural_form_scenario() -> AcceptanceScenario:
    return AcceptanceScenario(
        TestScenarioId("enterprise-extension-form-structural"),
        "Task-extension form structural controls are visible, bound, and usable",
        (
            AcceptanceStep("ready", AcceptanceStepKind.WEB_CLIENT_READY),
            AcceptanceStep(
                "open",
                AcceptanceStepKind.OPEN_OBJECT_CREATE_FORM,
                REQUEST.target.reference,
            ),
            AcceptanceStep(
                "root-field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                REQUEST.control_name,
            ),
            AcceptanceStep(
                "root-set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                REQUEST.control_name,
                "93",
            ),
            AcceptanceStep(
                "root-value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                REQUEST.control_name,
                "93",
            ),
            AcceptanceStep(
                "group-field",
                AcceptanceStepKind.ASSERT_FIELD_USABLE,
                _GROUP_REQUEST.control_name,
            ),
            AcceptanceStep(
                "group-set",
                AcceptanceStepKind.SET_FIELD_VALUE,
                _GROUP_REQUEST.control_name,
                "Grouped 93",
            ),
            AcceptanceStep(
                "group-value",
                AcceptanceStepKind.ASSERT_FIELD_VALUE_EQUALS,
                _GROUP_REQUEST.control_name,
                "Grouped 93",
            ),
        ),
        preconditions=("task-owned extension is loaded into disposable TEST",),
        timeout_seconds=120.0,
        mutation_mode=AcceptanceMutationMode.MAY_COMMIT,
    )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_extension_form_structural_edits_fail_then_repair_in_real_onec(
    tmp_path: Path,
) -> None:
    task = extension_form_task()
    validate_extension_form_task(task)
    assert STRUCTURAL_ROOT_REQUEST == REQUEST
    executable = _require_windows_onec()
    base_source = tmp_path / "structural-base-source"
    extension_source = tmp_path / "structural-extension-source"
    control_extension_source = tmp_path / "structural-control-extension-source"
    skills_root = tmp_path / "structural-cc-1c-skills"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)

    materialized_skills = materialize_cc_1c_skills(skills_root)
    powershell = _add_baseline_form(materialized_skills, base_source, tmp_path)
    base_before = _tree_digest(base_source)
    controls = OperationControls(timeout_seconds=180.0)

    assessment = assess_extension_form_target(
        base_source,
        extension_source,
        REQUEST.target,
        REQUEST.form_name,
    )
    assert assessment.supported and assessment.binding is not None
    materializer = PinnedExtensionFormMaterializer(
        base_source,
        extension_source,
        materialized_skills,
        AsyncOwnedProcessRunner(),
        powershell_executable=powershell,
    )
    materialized = await materializer.ensure_adopted(assessment.binding, controls=controls)
    assert materialized.status is OperationStatus.SUCCEEDED
    assert materialized.receipt is not None and materialized.receipt.created
    assert _tree_digest(base_source) == base_before

    shutil.copytree(extension_source, control_extension_source)
    scenario = _structural_form_scenario()
    control_result, control_payload = await _browser_case(
        executable,
        base_source,
        control_extension_source,
        tmp_path,
        "structural-control",
        scenario=scenario,
    )
    assert control_result.status is not OperationStatus.SUCCEEDED
    assert control_payload["outcome"] == "assertion-failed"
    failed_step = next(step for step in control_payload["steps"] if step["passed"] is False)
    assert failed_step["step_id"] == "root-field"

    editor = PinnedFormEditor(
        extension_source,
        materialized_skills,
        AsyncOwnedProcessRunner(),
        powershell_executable=powershell,
        logical_base_root=base_source,
    )
    root_edit = await editor.add_bound_input_field(REQUEST, controls)
    assert root_edit.status is OperationStatus.SUCCEEDED
    assert root_edit.receipt is not None and root_edit.receipt.group_name is None

    group_edit = await editor.add_bound_input_group(_GROUP_REQUEST, controls)
    assert group_edit.status is OperationStatus.SUCCEEDED
    assert group_edit.receipt is not None
    assert group_edit.receipt.group_name == _GROUP_REQUEST.group_name

    root_attestation = await editor.attest_bound_input_field(REQUEST, controls)
    group_attestation = await editor.attest_bound_input_field(_GROUP_REQUEST, controls)
    assert root_attestation.status is OperationStatus.SUCCEEDED
    assert group_attestation.status is OperationStatus.SUCCEEDED
    assert group_attestation.attestation is not None
    assert group_attestation.attestation.group_name == _GROUP_REQUEST.group_name
    assert _tree_digest(base_source) == base_before

    effective_result, effective_payload = await _browser_case(
        executable,
        base_source,
        extension_source,
        tmp_path,
        "structural-effective",
        scenario=scenario,
    )
    assert effective_result.status is OperationStatus.SUCCEEDED
    assert effective_result.value is not None and effective_result.value.passed
    assert effective_payload["outcome"] == "passed"
    root_value = next(
        step for step in effective_payload["steps"] if step["step_id"] == "root-value"
    )
    group_value = next(
        step for step in effective_payload["steps"] if step["step_id"] == "group-value"
    )
    assert root_value["observed_value"] == "93"
    assert group_value["observed_value"] == "Grouped 93"
    assert _tree_digest(base_source) == base_before


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_realistic_form_module_extension_task_executes_without_mutating_base_source(
    tmp_path: Path,
) -> None:
    executable = _require_windows_onec()
    task = form_module_extension_task()
    state, plan = build_form_module_extension_plan(task, now=_NOW)
    base_source = tmp_path / "base-source"
    extension_source = tmp_path / "extension-source"
    control_extension_source = tmp_path / "control-extension-source"
    skills_root = tmp_path / "cc-1c-skills"
    shutil.copytree(BASE_FIXTURE, base_source)
    shutil.copytree(EXTENSION_FIXTURE, extension_source)

    materialized_skills = materialize_cc_1c_skills(skills_root)
    powershell = _add_baseline_form(materialized_skills, base_source, tmp_path)
    controls = OperationControls(timeout_seconds=180.0)
    form_editor = PinnedFormEditor(
        base_source,
        materialized_skills,
        AsyncOwnedProcessRunner(),
        powershell_executable=powershell,
    )
    form_edit = await form_editor.add_bound_input_field(REQUEST, controls)
    assert form_edit.status is OperationStatus.SUCCEEDED

    borrow_script = (
        materialized_skills / ".claude" / "skills" / "cfe-borrow" / "scripts" / "cfe-borrow.ps1"
    )
    _run_skill(
        powershell,
        borrow_script,
        (
            "-ExtensionPath",
            str(extension_source),
            "-ConfigPath",
            str(base_source),
            "-Object",
            "Catalog.GoldenItem.Form.ItemForm",
            "-BorrowMainAttribute",
            "Form",
        ),
        cwd=ROOT,
        log=tmp_path / "cfe-borrow.log",
    )

    form_xml = (
        extension_source / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    )
    form_event_change = tmp_path / "form-event.json"
    form_event_change.write_text(
        json.dumps(
            {
                "formEvents": [
                    {
                        "name": "OnOpen",
                        "handler": _FORM_EVENT_HANDLER,
                        "callType": "After",
                    }
                ]
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    form_edit_script = (
        materialized_skills / ".claude" / "skills" / "form-edit" / "scripts" / "form-edit.ps1"
    )
    _run_skill(
        powershell,
        form_edit_script,
        ("-FormPath", str(form_xml), "-JsonPath", str(form_event_change)),
        cwd=ROOT,
        log=tmp_path / "form-event-edit.log",
    )

    module = extension_source.joinpath(*FORM_EXTENSION_SOURCE.value.split("/"))
    assert module.is_file()
    module.write_text(_initial_extension_module(), encoding="utf-8")
    shutil.copytree(extension_source, control_extension_source)

    immutable_form_sha = hashlib.sha256(form_xml.read_bytes()).hexdigest()
    base_before = _tree_digest(base_source)
    workspace = ExtensionScopedRuntimeWorkspace(
        base_source,
        extension_source,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )
    baseline = workspace.create_task_baseline()
    task_dir = tmp_path / "change-policy"
    task_dir.mkdir()
    target_store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    policy_author = PolicyAwareInitialAuthor(
        _NoopAuthor(),
        workspace,
        target_store,
        checkpoints,
        mode=ChangeMode.EXTENSION_ONLY,
        allow_direct_fallback=False,
    )
    policy_result = await policy_author.author(state, plan)
    assert policy_result.decision is InitialAuthoringDecision.SUCCEEDED
    record = target_store.load()
    assert record is not None
    assert record.mutation_target is MutationTarget.EXTENSION
    assert len(record.extension_bindings) == 1
    assert record.extension_bindings[0].module_class is ExtensionModuleClass.FORM_MODULE
    assert record.extension_bindings[0].logical_source == FORM_EXTENSION_SOURCE
    assert workspace.mutation_target is MutationTarget.EXTENSION
    assert len(checkpoints.snapshots) == 1

    path = WorkspacePath(FORM_EXTENSION_SOURCE.value)
    original = workspace.read_bytes(path)
    mutation = task["mutation"]
    assert isinstance(mutation, dict)
    before = str(mutation["before"]).encode("utf-8")
    after = str(mutation["after"]).encode("utf-8")
    assert original.count(before) == 1
    workspace.write_bytes(path, original.replace(before, after, 1))
    diff = workspace.diff(baseline)
    assert [item.path.value for item in diff.stats] == [f"extension/{FORM_EXTENSION_SOURCE.value}"]
    assert hashlib.sha256(form_xml.read_bytes()).hexdigest() == immutable_form_sha
    assert _tree_digest(base_source) == base_before

    control_result, control_payload = await _browser_case(
        executable,
        base_source,
        control_extension_source,
        tmp_path,
        "control",
    )
    assert control_result.status is OperationStatus.UNKNOWN
    assert control_result.failure is not None
    assert control_result.failure.kind is FailureKind.UNKNOWN_STATE
    assert control_payload["outcome"] == "assertion-failed"
    assert control_payload["steps"][-1]["step_id"] == "field"
    assert control_payload["steps"][-1]["passed"] is False
    assert "disabled" in control_payload["steps"][-1]["summary"]

    effective_result, effective_payload = await _browser_case(
        executable,
        base_source,
        workspace.extension_root,
        tmp_path,
        "effective",
    )
    assert effective_result.status is OperationStatus.SUCCEEDED
    assert effective_result.value is not None and effective_result.value.passed
    assert effective_payload["outcome"] == "passed"
    assert effective_payload["steps"][-1]["step_id"] == "value"
    assert effective_payload["steps"][-1]["passed"] is True
    value_step = next(step for step in effective_payload["steps"] if step["step_id"] == "value")
    assert value_step["observed_value"] == "93"

    assert hashlib.sha256(form_xml.read_bytes()).hexdigest() == immutable_form_sha
    assert _tree_digest(base_source) == base_before
    workspace.cleanup()
    assert not workspace.state_root.exists()
