from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
)
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import ChangeMode, MutationTarget
from agent.state import TaskState
from integrations.change_mode import (
    ChangeTargetStore,
    PolicyAwareInitialAuthor,
    change_target_fingerprint,
    extension_eligibility,
)
from integrations.extension_form_target import ExtensionFormTargetBinding
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.executor_test_support import _state_and_plan
from tests.test_form_executor import _state_and_plan as _form_state_and_plan
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import CapabilityName, ConfigurationTarget
from tools.workspace import WorkspaceSnapshot

_REFERENCE = "Catalog.GoldenItem.Form.ItemForm.InputField.GoldenCode.Attribute.Code"
_PARENT_UUID = "11111111-1111-4111-8111-111111111111"
_FORM_UUID = "22222222-2222-4222-8222-222222222222"


def _write_base(root: Path) -> None:
    parent = root / "Catalogs" / "GoldenItem.xml"
    form_meta = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm.xml"
    form = root / "Catalogs" / "GoldenItem" / "Forms" / "ItemForm" / "Ext" / "Form.xml"
    form.parent.mkdir(parents=True)
    parent.write_text(
        f'<MetaDataObject><Catalog uuid="{_PARENT_UUID}"><Properties><Name>GoldenItem</Name>'
        "</Properties><ChildObjects><Form>ItemForm</Form></ChildObjects></Catalog></MetaDataObject>",
        encoding="utf-8",
    )
    form_meta.write_text(
        f'<MetaDataObject><Form uuid="{_FORM_UUID}"><Properties><Name>ItemForm</Name>'
        "<FormType>Managed</FormType></Properties></Form></MetaDataObject>",
        encoding="utf-8",
    )
    form.write_text("<Form><ChildItems/></Form>", encoding="utf-8")


def _workspace(tmp_path: Path) -> ScopedRuntimeWorkspace:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir(parents=True)
    extension.mkdir()
    _write_base(base)
    return ScopedRuntimeWorkspace(
        base,
        extension,
        base_state_root=tmp_path / "base-state",
        extension_state_root=tmp_path / "extension-state",
    )


def _form_plan() -> object:
    resource = PlannedResource(
        "form",
        PlannedResourceKind.CONFIGURATION_TARGET,
        _REFERENCE,
        True,
        "exact discovered managed form",
        ("form-evidence",),
    )
    author = PlanStep(
        "author",
        PlanStepKind.IMPLEMENTATION,
        "Semantic form edit.",
        ("form",),
        (CapabilityName.DUMP_OBJECTS,),
        (),
        True,
    )
    load = PlanStep(
        "load",
        PlanStepKind.IMPLEMENTATION,
        "Load exact form.",
        ("form",),
        (CapabilityName.LOAD_CHANGES,),
        ("author",),
        True,
    )
    return SimpleNamespace(
        change_class=PlanChangeClass.FORM,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(resource,),
        implementation_steps=(author, load),
        required_capabilities=(CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES),
    )


class _NeverAuthor:
    def __init__(self) -> None:
        self.calls = 0

    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        del state, plan, controls
        self.calls += 1
        return InitialAuthoringResult(
            InitialAuthoringDecision.SUCCEEDED,
            (),
            "unexpected inner author call",
        )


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


@pytest.mark.asyncio
async def test_form_target_can_be_prepared_without_invoking_inner_author(
    tmp_path: Path,
) -> None:
    state, plan = _form_state_and_plan()
    workspace = _workspace(tmp_path)
    workspace.create_task_baseline()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    store = ChangeTargetStore(task_dir)
    checkpoints = _CheckpointStore()
    inner = _NeverAuthor()
    author = PolicyAwareInitialAuthor(
        inner,
        workspace,
        store,
        checkpoints,
        mode=ChangeMode.EXTENSION_FIRST,
        allow_direct_fallback=False,
    )

    result = await author.prepare_target(state, plan)

    assert result.decision is InitialAuthoringDecision.SUCCEEDED
    assert inner.calls == 0
    assert workspace.mutation_target is MutationTarget.EXTENSION
    assert len(checkpoints.snapshots) == 1
    record = store.load()
    assert record is not None
    assert record.mutation_target is MutationTarget.EXTENSION
    assert len(record.extension_form_bindings) == 1
    assert record.extension_form_bindings[0].target == ConfigurationTarget(
        "Catalog", "GoldenItem"
    )
    assert record.extension_form_bindings[0].form_name == "ItemForm"
    assert workspace.policy_fingerprint == change_target_fingerprint(record)


def test_extension_policy_accepts_authoritative_form_before_adoption(tmp_path: Path) -> None:
    assessment = extension_eligibility(_form_plan(), _workspace(tmp_path))  # type: ignore[arg-type]

    assert assessment.supported
    assert "adoption" in assessment.reason


def test_form_binding_round_trips_as_durable_change_target(tmp_path: Path) -> None:
    state, plan = _state_and_plan()
    task = tmp_path / "task"
    task.mkdir()
    store = ChangeTargetStore(task)
    binding = ExtensionFormTargetBinding(
        ConfigurationTarget("Catalog", "GoldenItem"),
        "ItemForm",
        "a" * 64,
        _PARENT_UUID,
        _FORM_UUID,
    )

    record = store.record_decision(
        task_id=state.task_id,
        mode=ChangeMode.EXTENSION_FIRST,
        target=MutationTarget.EXTENSION,
        plan=plan,
        reason="authoritative managed form is extension-safe",
        extension_form_bindings=(binding,),
    )

    assert record.schema_version == 5
    assert record.extension_form_bindings == (binding,)
    assert store.load() == record
    assert change_target_fingerprint(store.load()) == change_target_fingerprint(record)  # type: ignore[arg-type]
