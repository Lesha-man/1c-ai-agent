from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from integrations.cc_1c_skills.catalog import PINNED_REVISION, REVISION_MARKER
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.forms import AddBoundInputFieldRequest, FormFailureKind, FormOperationName
from tools.onec import ConfigurationTarget, MutationState, OperationControls, OperationStatus

_OBJECT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog>
    <Properties>
      <Name>GoldenItem</Name>
      <DefaultObjectForm>Catalog.GoldenItem.Form.ObjectForm</DefaultObjectForm>
    </Properties>
    <ChildObjects>
      <Attribute><Properties><Name>Комментарий</Name></Properties></Attribute>
    </ChildObjects>
  </Catalog>
</MetaDataObject>
"""
_ADOPTED_OBJECT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog>
    <Properties>
      <ObjectBelonging>Adopted</ObjectBelonging>
      <Name>GoldenItem</Name>
      <ExtendedConfigurationObject>11111111-1111-4111-8111-111111111111</ExtendedConfigurationObject>
    </Properties>
    <ChildObjects/>
  </Catalog>
</MetaDataObject>
"""
_FORM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
  </ChildItems>
</Form>
"""
_FORM_WITH_REQUEST = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    <InputField name="Комментарий" id="2">
      <DataPath>Объект.Комментарий</DataPath>
      <ContextMenu name="КомментарийКонтекстноеМеню" id="3" />
      <ExtendedTooltip name="КомментарийРасширеннаяПодсказка" id="4" />
    </InputField>
  </ChildItems>
</Form>
"""
_FORM_WITH_GROUP = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    <UsualGroup name="КомментарийГруппа" id="2">
      <ExtendedTooltip name="КомментарийГруппаРасширеннаяПодсказка" id="3" />
      <ChildItems>
        <InputField name="Комментарий" id="4">
          <DataPath>Объект.Комментарий</DataPath>
          <ContextMenu name="КомментарийКонтекстноеМеню" id="5" />
          <ExtendedTooltip name="КомментарийРасширеннаяПодсказка" id="6" />
        </InputField>
      </ChildItems>
    </UsualGroup>
  </ChildItems>
</Form>
"""
_FORM_WITH_GROUP_FIELD_OUTSIDE = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    <UsualGroup name="КомментарийГруппа" id="2">
      <ExtendedTooltip name="КомментарийГруппаРасширеннаяПодсказка" id="3" />
    </UsualGroup>
    <InputField name="Комментарий" id="4"><DataPath>Объект.Комментарий</DataPath></InputField>
  </ChildItems>
</Form>
"""
_FORM_WITH_UNRELATED = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    <InputField name="Комментарий" id="2"><DataPath>Объект.Комментарий</DataPath></InputField>
    <Button name="UnrelatedButton" id="9" />
  </ChildItems>
</Form>
"""
_ADOPTED_FORM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
  </ChildItems>
  <BaseForm>
    <ChildItems>
      <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    </ChildItems>
  </BaseForm>
</Form>
"""
_ADOPTED_FORM_WITH_REQUEST = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <ChildItems>
    <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    <InputField name="Комментарий" id="2">
      <DataPath>Объект.Комментарий</DataPath>
      <ContextMenu name="КомментарийКонтекстноеМеню" id="3" />
      <ExtendedTooltip name="КомментарийРасширеннаяПодсказка" id="4" />
    </InputField>
  </ChildItems>
  <BaseForm>
    <ChildItems>
      <InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>
    </ChildItems>
  </BaseForm>
</Form>
"""


def _skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    root.mkdir()
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    for skill_id in ("form-info", "form-edit", "form-validate"):
        skill = root / ".claude" / "skills" / skill_id
        scripts = skill / "scripts"
        scripts.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {skill_id}\ndescription: Managed form {skill_id}\n"
            "allowed-tools: Bash, Read\n---\nUse the validated form workflow.\n",
            encoding="utf-8",
        )
        (scripts / f"{skill_id}.ps1").write_text(
            f"# pinned fake {skill_id}\n",
            encoding="utf-8",
        )
    return root


def _source_root(
    tmp_path: Path,
    *,
    object_xml: str = _OBJECT_XML,
    form_xml: str = _FORM_XML,
) -> Path:
    root = tmp_path / "source"
    object_path = root / "Catalogs" / "GoldenItem.xml"
    form_path = root / "Catalogs" / "GoldenItem" / "Forms" / "ObjectForm" / "Ext" / "Form.xml"
    object_path.parent.mkdir(parents=True)
    form_path.parent.mkdir(parents=True)
    object_path.write_text(object_xml, encoding="utf-8")
    form_path.write_text(form_xml, encoding="utf-8")
    return root


def _request(
    *,
    control_name: str = "Комментарий",
    attribute_name: str = "Комментарий",
    parent: str | None = None,
    group_name: str | None = None,
) -> AddBoundInputFieldRequest:
    return AddBoundInputFieldRequest(
        ConfigurationTarget("Catalog", "GoldenItem"),
        "ObjectForm",
        control_name,
        attribute_name,
        parent,
        group_name=group_name,
    )


class ScriptedRunner:
    def __init__(
        self,
        outcome_for: Callable[[str, ProcessRequest], ProcessOutcome] | None = None,
        mutate: Callable[[str, ProcessRequest], None] | None = None,
    ) -> None:
        self.outcome_for = outcome_for or (
            lambda _name, _request: ProcessOutcome(True, 0, 0.01, stdout="OK")
        )
        self.mutate = mutate
        self.calls: list[tuple[str, ProcessRequest]] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        script = Path(request.arguments[request.arguments.index("-File") + 1]).stem
        self.calls.append((script, request))
        if self.mutate is not None:
            self.mutate(script, request)
        return self.outcome_for(script, request)


def _replace_form(script: str, request: ProcessRequest, xml: str) -> None:
    if script != "form-edit":
        return
    form_path = Path(request.arguments[request.arguments.index("-FormPath") + 1])
    form_path.write_text(xml, encoding="utf-8")


def test_form_contract_rejects_nonportable_or_child_targets() -> None:
    with pytest.raises(ValueError, match="control_name"):
        _request(control_name="Bad Name")
    with pytest.raises(ValueError, match="top-level"):
        AddBoundInputFieldRequest(
            ConfigurationTarget("Catalog", "GoldenItem", ("Form", "ObjectForm")),
            "ObjectForm",
            "Комментарий",
            "Комментарий",
        )


def test_editor_declares_pinned_narrow_capabilities(tmp_path: Path) -> None:
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), ScriptedRunner())

    manifest = editor.capabilities()
    assert {item.operation for item in manifest.capabilities} == set(FormOperationName)
    capability = manifest.get(FormOperationName.ADD_BOUND_INPUT_FIELD)
    assert capability is not None and capability.available
    assert capability.supported_object_types == ("Catalog", "Document")
    assert capability.provenance is not None
    assert capability.provenance.revision == PINNED_REVISION
    assert {item.skill_id for item in capability.provenance.scripts} == {
        "form-info",
        "form-edit",
        "form-validate",
    }


@pytest.mark.asyncio
async def test_analysis_reports_existing_controls_through_form_info(tmp_path: Path) -> None:
    runner = ScriptedRunner()
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.analyze_form(_request())

    assert result.succeeded and result.analysis is not None
    assert [(item.name, item.kind, item.data_path) for item in result.analysis.controls] == [
        ("Description", "InputField", "Объект.Description")
    ]
    assert [name for name, _ in runner.calls] == ["form-info"]


@pytest.mark.asyncio
async def test_malformed_multiple_baseform_snapshots_fail_closed(tmp_path: Path) -> None:
    malformed = _ADOPTED_FORM_XML.replace(
        "</Form>",
        "  <BaseForm><ChildItems/></BaseForm>\n</Form>",
    )
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
        form_xml=malformed,
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.analyze_form(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert "invalid BaseForm structure" in result.failure.message
    assert runner.calls == []


@pytest.mark.asyncio
async def test_adopted_extension_analysis_ignores_baseform_snapshot_duplicates(
    tmp_path: Path,
) -> None:
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
        form_xml=_ADOPTED_FORM_XML,
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.analyze_form(_request())

    assert result.succeeded and result.analysis is not None
    assert [(item.name, item.kind) for item in result.analysis.controls] == [
        ("Description", "InputField")
    ]
    assert [name for name, _ in runner.calls] == ["form-info"]


@pytest.mark.asyncio
async def test_adopted_extension_edit_preserves_baseform_snapshot(
    tmp_path: Path,
) -> None:
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
        form_xml=_ADOPTED_FORM_XML,
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(
            script,
            request,
            _ADOPTED_FORM_WITH_REQUEST,
        )
    )
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.succeeded and result.receipt is not None


@pytest.mark.asyncio
async def test_adopted_extension_edit_rejects_new_second_baseform(
    tmp_path: Path,
) -> None:
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
        form_xml=_ADOPTED_FORM_XML,
    )
    malformed_after = _ADOPTED_FORM_WITH_REQUEST.replace(
        "</Form>",
        "  <BaseForm><ChildItems/></BaseForm>\n</Form>",
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, malformed_after)
    )
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "invalid BaseForm structure" in result.failure.message


@pytest.mark.asyncio
async def test_adopted_extension_edit_rejects_baseform_snapshot_rewrite(
    tmp_path: Path,
) -> None:
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
        form_xml=_ADOPTED_FORM_XML,
    )
    changed_base = _ADOPTED_FORM_WITH_REQUEST.replace(
        '<InputField name="Description" id="1"><DataPath>Объект.Description</DataPath></InputField>\n'
        "    </ChildItems>\n  </BaseForm>",
        '<InputField name="ChangedBase" id="1"><DataPath>Объект.Description</DataPath></InputField>\n'
        "    </ChildItems>\n  </BaseForm>",
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, changed_base)
    )
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "BaseForm snapshot" in result.failure.message


@pytest.mark.asyncio
async def test_adopted_extension_uses_logical_base_for_default_form_and_binding(
    tmp_path: Path,
) -> None:
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, _FORM_WITH_REQUEST)
    )
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.succeeded
    assert result.receipt is not None
    assert [name for name, _ in runner.calls] == [
        "form-info",
        "form-edit",
        "form-validate",
        "form-info",
    ]


@pytest.mark.asyncio
async def test_adopted_extension_fails_closed_when_logical_base_default_form_disagrees(
    tmp_path: Path,
) -> None:
    base_object = _OBJECT_XML.replace(
        "<DefaultObjectForm>Catalog.GoldenItem.Form.ObjectForm</DefaultObjectForm>",
        "<DefaultObjectForm>Catalog.GoldenItem.Form.OtherForm</DefaultObjectForm>",
    )
    base = _source_root(tmp_path / "base", object_xml=base_object)
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.INVALID_REQUEST
    assert "default object form" in result.failure.message
    assert runner.calls == []


@pytest.mark.asyncio
async def test_duplicate_control_inside_active_form_part_still_fails_closed(
    tmp_path: Path,
) -> None:
    duplicate_active = _ADOPTED_FORM_XML.replace(
        "  </ChildItems>\n  <BaseForm>",
        '    <InputField name="Description" id="9"><DataPath>Объект.Description</DataPath></InputField>\n'
        "  </ChildItems>\n  <BaseForm>",
    )
    base = _source_root(tmp_path / "base")
    extension = _source_root(
        tmp_path / "extension",
        object_xml=_ADOPTED_OBJECT_XML,
        form_xml=duplicate_active,
    )
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        extension,
        _skills_root(tmp_path),
        runner,
        logical_base_root=base,
    )

    result = await editor.analyze_form(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert "duplicate named element: Description" in result.failure.message
    assert runner.calls == []


@pytest.mark.asyncio
async def test_missing_binding_and_duplicate_control_fail_before_edit(tmp_path: Path) -> None:
    missing_runner = ScriptedRunner()
    missing = PinnedFormEditor(
        _source_root(tmp_path / "missing"),
        _skills_root(tmp_path / "missing"),
        missing_runner,
    )
    result = await missing.add_bound_input_field(_request(attribute_name="Missing"))
    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.METADATA_BINDING_MISSING
    assert missing_runner.calls == []

    duplicate_runner = ScriptedRunner()
    duplicate = PinnedFormEditor(
        _source_root(tmp_path / "duplicate", form_xml=_FORM_WITH_REQUEST),
        _skills_root(tmp_path / "duplicate"),
        duplicate_runner,
    )
    result = await duplicate.add_bound_input_field(_request())
    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.DUPLICATE_CONTROL
    assert duplicate_runner.calls == []


@pytest.mark.asyncio
async def test_nonroot_layout_is_explicitly_unsupported(tmp_path: Path) -> None:
    runner = ScriptedRunner()
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request(parent="HeaderGroup"))

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.UNSUPPORTED_LAYOUT
    assert runner.calls == []


@pytest.mark.asyncio
async def test_success_runs_info_edit_validate_info_and_attests_binding(tmp_path: Path) -> None:
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, _FORM_WITH_REQUEST)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.succeeded and result.receipt is not None
    assert result.receipt.data_path == "Объект.Комментарий"
    assert result.receipt.source_path.value == "Catalogs/GoldenItem/Forms/ObjectForm/Ext/Form.xml"
    assert [name for name, _ in runner.calls] == [
        "form-info",
        "form-edit",
        "form-validate",
        "form-info",
    ]
    edit_request = runner.calls[1][1]
    json_path = Path(edit_request.arguments[edit_request.arguments.index("-JsonPath") + 1])
    assert not json_path.exists()


@pytest.mark.asyncio
async def test_group_edit_uses_typed_group_payload_and_attests_nested_field(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def mutate(script: str, request: ProcessRequest) -> None:
        if script != "form-edit":
            return
        json_path = Path(request.arguments[request.arguments.index("-JsonPath") + 1])
        captured.update(json.loads(json_path.read_text(encoding="utf-8")))
        _replace_form(script, request, _FORM_WITH_GROUP)

    runner = ScriptedRunner(mutate=mutate)
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)
    request = _request(group_name="КомментарийГруппа")

    result = await editor.add_bound_input_group(request)

    assert result.succeeded and result.receipt is not None
    assert result.operation is FormOperationName.ADD_BOUND_INPUT_GROUP
    assert result.receipt.group_name == "КомментарийГруппа"
    assert captured == {
        "elements": [
            {
                "group": "КомментарийГруппа",
                "children": [{"input": "Комментарий", "path": "Объект.Комментарий"}],
            }
        ]
    }

    attested = await editor.attest_bound_input_field(request)
    assert attested.succeeded and attested.attestation is not None
    assert attested.attestation.group_name == "КомментарийГруппа"


@pytest.mark.asyncio
async def test_group_edit_rejects_field_outside_requested_group(tmp_path: Path) -> None:
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(
            script,
            request,
            _FORM_WITH_GROUP_FIELD_OUTSIDE,
        )
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_group(_request(group_name="КомментарийГруппа"))

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert "not nested inside" in result.failure.message


@pytest.mark.asyncio
async def test_edit_accepts_new_root_childitems_used_only_for_requested_control(
    tmp_path: Path,
) -> None:
    before = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <AutoCommandBar name="ФормаКоманднаяПанель" id="-1"/>
</Form>
"""
    after = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <AutoCommandBar name="ФормаКоманднаяПанель" id="-1"/>
  <ChildItems>
    <InputField name="Комментарий" id="1000000">
      <DataPath>Объект.Комментарий</DataPath>
      <ContextMenu name="КомментарийКонтекстноеМеню" id="1000001"/>
      <ExtendedTooltip name="КомментарийРасширеннаяПодсказка" id="1000002"/>
    </InputField>
  </ChildItems>
</Form>
"""
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, after)
    )
    editor = PinnedFormEditor(
        _source_root(tmp_path, form_xml=before),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.succeeded and result.receipt is not None


@pytest.mark.asyncio
async def test_edit_rejects_duplicate_new_root_childitems(tmp_path: Path) -> None:
    before = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <AutoCommandBar name="ФормаКоманднаяПанель" id="-1"/>
</Form>
"""
    after = """<?xml version="1.0" encoding="UTF-8"?>
<Form xmlns="http://v8.1c.ru/8.3/xcf/logform">
  <AutoCommandBar name="ФормаКоманднаяПанель" id="-1"/>
  <ChildItems>
    <InputField name="Комментарий" id="1000000">
      <DataPath>Объект.Комментарий</DataPath>
      <ContextMenu name="КомментарийКонтекстноеМеню" id="1000001"/>
      <ExtendedTooltip name="КомментарийРасширеннаяПодсказка" id="1000002"/>
    </InputField>
  </ChildItems>
  <ChildItems/>
</Form>
"""
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, after)
    )
    editor = PinnedFormEditor(
        _source_root(tmp_path, form_xml=before),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "exactly one root ChildItems" in result.failure.message


@pytest.mark.asyncio
async def test_unrelated_form_tree_addition_is_rejected(tmp_path: Path) -> None:
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, _FORM_WITH_UNRELATED)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "unrelated" in result.failure.message


@pytest.mark.asyncio
async def test_prefixed_unrelated_control_is_rejected(tmp_path: Path) -> None:
    prefixed_unrelated = _FORM_WITH_REQUEST.replace(
        "    </InputField>",
        '    </InputField>\n    <Button name="КомментарийUnexpected" id="9" />',
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, prefixed_unrelated)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "КомментарийUnexpected" in result.failure.message


@pytest.mark.asyncio
async def test_prefixed_unrelated_group_element_is_rejected(tmp_path: Path) -> None:
    prefixed_unrelated = _FORM_WITH_GROUP.replace(
        '      <ExtendedTooltip name="КомментарийГруппаРасширеннаяПодсказка" id="3" />',
        '      <ExtendedTooltip name="КомментарийГруппаРасширеннаяПодсказка" id="3" />\n'
        '      <Button name="КомментарийГруппаUnexpected" id="9" />',
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, prefixed_unrelated)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_group(_request(group_name="КомментарийГруппа"))

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "КомментарийГруппаUnexpected" in result.failure.message


@pytest.mark.asyncio
async def test_allowed_companion_name_with_wrong_kind_is_rejected(tmp_path: Path) -> None:
    wrong_kind = _FORM_WITH_REQUEST.replace(
        '<ContextMenu name="КомментарийКонтекстноеМеню" id="3" />',
        '<Button name="КомментарийКонтекстноеМеню" id="3" />',
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, wrong_kind)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "КомментарийКонтекстноеМеню" in result.failure.message


@pytest.mark.asyncio
async def test_valid_companion_moved_outside_control_is_rejected(tmp_path: Path) -> None:
    moved = _FORM_WITH_REQUEST.replace(
        '      <ContextMenu name="КомментарийКонтекстноеМеню" id="3" />\n',
        "",
    ).replace(
        "    </InputField>",
        '    </InputField>\n    <ContextMenu name="КомментарийКонтекстноеМеню" id="3" />',
    )
    runner = ScriptedRunner(mutate=lambda script, request: _replace_form(script, request, moved))
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "direct ContextMenu child" in result.failure.message


@pytest.mark.asyncio
async def test_legacy_english_companion_name_is_rejected(tmp_path: Path) -> None:
    wrong_name = _FORM_WITH_REQUEST.replace(
        "КомментарийКонтекстноеМеню",
        "КомментарийContextMenu",
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, wrong_name)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "КомментарийContextMenu" in result.failure.message


@pytest.mark.asyncio
async def test_unnamed_structural_churn_outside_requested_control_is_rejected(
    tmp_path: Path,
) -> None:
    structural_churn = _FORM_WITH_REQUEST.replace(
        "  <ChildItems>",
        "  <AutoFillCheck>True</AutoFillCheck>\n  <ChildItems>",
    )
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(script, request, structural_churn)
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert "structure outside requested additions" in result.failure.message


@pytest.mark.asyncio
async def test_validation_failure_preserves_known_mutated_state(tmp_path: Path) -> None:
    def outcome(script: str, _request: ProcessRequest) -> ProcessOutcome:
        if script == "form-validate":
            return ProcessOutcome(True, 1, 0.01, stderr="Validation failed")
        return ProcessOutcome(True, 0, 0.01)

    runner = ScriptedRunner(
        outcome,
        lambda script, request: _replace_form(script, request, _FORM_WITH_REQUEST),
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.status is OperationStatus.FAILED and result.failure is not None
    assert result.failure.kind is FormFailureKind.VALIDATION_FAILED
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.diagnostics


@pytest.mark.asyncio
async def test_timed_out_mutating_edit_requires_reconciliation(tmp_path: Path) -> None:
    def outcome(script: str, _request: ProcessRequest) -> ProcessOutcome:
        if script == "form-edit":
            return ProcessOutcome(True, None, 0.01, timed_out=True)
        return ProcessOutcome(True, 0, 0.01)

    runner = ScriptedRunner(
        outcome,
        lambda script, request: _replace_form(script, request, _FORM_WITH_REQUEST),
    )
    editor = PinnedFormEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_bound_input_field(_request())

    assert result.failure is not None
    assert result.failure.kind is FormFailureKind.TIMEOUT
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.failure.retryability.value == "after_reconciliation"


@pytest.mark.asyncio
async def test_attestation_revalidates_existing_bound_control_read_only(tmp_path: Path) -> None:
    runner = ScriptedRunner()
    editor = PinnedFormEditor(
        _source_root(tmp_path, form_xml=_FORM_WITH_REQUEST),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.attest_bound_input_field(_request())

    assert result.succeeded and result.attestation is not None
    assert result.attestation.data_path == "Объект.Комментарий"
    assert result.attestation.tool_attestation.startswith("form-tool:sha256:")
    assert [name for name, _ in runner.calls] == ["form-validate", "form-info"]


@pytest.mark.asyncio
async def test_standard_catalog_description_binding_is_supported(tmp_path: Path) -> None:
    custom_child = (
        "<ChildObjects>\n"
        "      <Attribute><Properties><Name>Комментарий</Name></Properties></Attribute>\n"
        "    </ChildObjects>"
    )
    object_without_custom = _OBJECT_XML.replace(custom_child, "<ChildObjects/>")
    runner = ScriptedRunner(
        mutate=lambda script, request: _replace_form(
            script,
            request,
            _FORM_XML.replace(
                "</ChildItems>",
                (
                    '<InputField name="НовоеНаименование" id="7">'
                    "<DataPath>Объект.Description</DataPath>"
                    '<ContextMenu name="НовоеНаименованиеКонтекстноеМеню" id="8"/>'
                    '<ExtendedTooltip name="НовоеНаименованиеРасширеннаяПодсказка" id="9"/>'
                    "</InputField></ChildItems>"
                ),
            ),
        )
    )
    editor = PinnedFormEditor(
        _source_root(tmp_path, object_xml=object_without_custom),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.add_bound_input_field(
        _request(control_name="НовоеНаименование", attribute_name="Description")
    )

    assert result.succeeded
    assert result.receipt is not None
    assert result.receipt.data_path == "Объект.Description"
