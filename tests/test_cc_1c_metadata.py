from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from integrations.cc_1c_skills.catalog import PINNED_REVISION, REVISION_MARKER
from integrations.cc_1c_skills.metadata import PinnedMetadataEditor
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataFailureKind,
    MetadataOperationName,
    MetadataScalarKind,
)
from tools.onec import (
    ConfigurationTarget,
    MutationState,
    OperationControls,
    OperationStatus,
)


_BASE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"
 xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <Catalog>
    <Properties><Name>GoldenItem</Name></Properties>
    <ChildObjects />
  </Catalog>
</MetaDataObject>
"""


def _with_string_attribute(name: str, length: int) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"
 xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <Catalog>
    <Properties><Name>GoldenItem</Name></Properties>
    <ChildObjects>
      <Attribute>
        <Properties>
          <Name>{name}</Name>
          <Type>
            <v8:Type>xs:string</v8:Type>
            <v8:StringQualifiers><v8:Length>{length}</v8:Length></v8:StringQualifiers>
          </Type>
        </Properties>
      </Attribute>
    </ChildObjects>
  </Catalog>
</MetaDataObject>
"""


def _with_boolean_attribute(name: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"
 xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <Catalog>
    <Properties><Name>GoldenItem</Name></Properties>
    <ChildObjects>
      <Attribute><Properties><Name>{name}</Name><Type><v8:Type>xs:boolean</v8:Type></Type></Properties></Attribute>
    </ChildObjects>
  </Catalog>
</MetaDataObject>
"""


def _skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    skill = root / ".claude" / "skills" / "meta-edit"
    scripts = skill / "scripts"
    scripts.mkdir(parents=True)
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    (skill / "SKILL.md").write_text(
        "---\nname: meta-edit\ndescription: Edit existing 1C metadata object XML\n"
        "allowed-tools: Bash, Read\n---\nUse the validated metadata editor.\n",
        encoding="utf-8",
    )
    (scripts / "meta-edit.ps1").write_text(
        "# pinned fake meta-edit for unit tests\n", encoding="utf-8"
    )
    return root


def _source_root(tmp_path: Path, xml: str = _BASE_XML) -> Path:
    root = tmp_path / "source"
    target = root / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True)
    target.write_text(xml, encoding="utf-8")
    return root


def _request(name: str = "НовыйРеквизит", length: int = 50) -> AddAttributeRequest:
    return AddAttributeRequest(
        ConfigurationTarget("Catalog", "GoldenItem"),
        MetadataAttributeDefinition(name, MetadataAttributeType.string(length)),
    )


class ScriptedRunner:
    def __init__(
        self,
        outcome: ProcessOutcome,
        mutate: Callable[[ProcessRequest], None] | None = None,
    ) -> None:
        self.outcome = outcome
        self.mutate = mutate
        self.calls: list[ProcessRequest] = []

    async def run(
        self,
        request: ProcessRequest,
        controls: OperationControls,
    ) -> ProcessOutcome:
        del controls
        self.calls.append(request)
        if self.mutate is not None:
            self.mutate(request)
        return self.outcome


def _write_requested_xml(request: ProcessRequest, xml: str) -> None:
    args = request.arguments
    target = Path(args[args.index("-ObjectPath") + 1])
    target.write_text(xml, encoding="utf-8")


def test_metadata_contract_rejects_invalid_identifier_and_unsupported_type() -> None:
    for name in ("", "1Field", "Bad-Name", "Bad Name"):
        with pytest.raises(ValueError, match="identifier"):
            MetadataAttributeDefinition(name, MetadataAttributeType.boolean())

    with pytest.raises(ValueError):
        MetadataScalarKind("date")
    with pytest.raises(ValueError, match="length"):
        MetadataAttributeType.string(0)
    with pytest.raises(ValueError, match="fraction"):
        MetadataAttributeType.number(5, 6)


def test_editor_declares_narrow_provenanced_capability(tmp_path: Path) -> None:
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01))
    editor = PinnedMetadataEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    capability = editor.capabilities().get(MetadataOperationName.ADD_ATTRIBUTE)
    assert capability is not None and capability.available
    assert capability.supported_object_types == ("Catalog", "Document")
    assert capability.supported_scalar_types == (
        MetadataScalarKind.STRING,
        MetadataScalarKind.NUMBER,
        MetadataScalarKind.BOOLEAN,
    )
    assert capability.provenance is not None
    assert capability.provenance.revision == PINNED_REVISION
    assert capability.provenance.skill_id == "meta-edit"
    assert capability.provenance.script_path.endswith("meta-edit/scripts/meta-edit.ps1")


@pytest.mark.asyncio
async def test_duplicate_attribute_is_rejected_before_editor_call(tmp_path: Path) -> None:
    source = _source_root(tmp_path, _with_string_attribute("НовыйРеквизит", 50))
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01))
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(_request("новыйреквизит"))

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.DUPLICATE_ATTRIBUTE
    assert result.failure.mutation_state is MutationState.NOT_MUTATED
    assert runner.calls == []


@pytest.mark.asyncio
async def test_success_invokes_only_pinned_add_attribute_and_postverifies_type(
    tmp_path: Path,
) -> None:
    source = _source_root(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, 0, 0.01, stdout="Validation OK"),
        lambda request: _write_requested_xml(request, _with_string_attribute("НовыйРеквизит", 50)),
    )
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(_request())

    assert result.succeeded
    assert result.receipt is not None
    assert result.receipt.source_path.value == "Catalogs/GoldenItem.xml"
    assert result.receipt.provenance.revision == PINNED_REVISION
    assert len(runner.calls) == 1
    arguments = runner.calls[0].arguments
    assert arguments[arguments.index("-Operation") + 1] == "add-attribute"
    assert arguments[arguments.index("-Value") + 1] == "НовыйРеквизит: String(50)"
    assert "-NoValidate" not in arguments


@pytest.mark.asyncio
async def test_success_with_wrong_generated_type_is_rejected(tmp_path: Path) -> None:
    source = _source_root(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, 0, 0.01),
        lambda request: _write_requested_xml(request, _with_boolean_attribute("НовыйРеквизит")),
    )
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED


@pytest.mark.asyncio
async def test_upstream_validation_failure_preserves_mutation_classification(
    tmp_path: Path,
) -> None:
    source = _source_root(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, 1, 0.01, stderr="Validation failed: invalid metadata"),
        lambda request: _write_requested_xml(request, _with_string_attribute("НовыйРеквизит", 50)),
    )
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.MUTATED
    assert result.diagnostics


@pytest.mark.asyncio
async def test_unconfirmed_editor_termination_is_unknown_state(tmp_path: Path) -> None:
    source = _source_root(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(
            True,
            None,
            0.01,
            timed_out=True,
            termination_confirmed=False,
        )
    )
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(_request())

    assert result.status is OperationStatus.UNKNOWN
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.UNKNOWN_STATE
    assert result.failure.mutation_state is MutationState.UNKNOWN


@pytest.mark.asyncio
async def test_invalid_metadata_source_fails_without_running_editor(tmp_path: Path) -> None:
    source = _source_root(tmp_path, "<broken")
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01))
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is MutationState.NOT_MUTATED
    assert not runner.calls
