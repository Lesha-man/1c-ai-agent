from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agent._planner_types import (
    ExpectedMutationClass,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
)
from agent.change_policy import ChangeMode, MutationTarget
from integrations.change_mode import (
    ChangeTargetStore,
    change_target_fingerprint,
    extension_eligibility,
)
from integrations.extension_form_target import ExtensionFormTargetBinding
from integrations.scoped_workspace import ScopedRuntimeWorkspace
from tests.executor_test_support import _state_and_plan
from tools.onec import CapabilityName, ConfigurationTarget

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
