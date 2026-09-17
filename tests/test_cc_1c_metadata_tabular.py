from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from integrations.cc_1c_skills.catalog import PINNED_REVISION, REVISION_MARKER
from integrations.cc_1c_skills.metadata import PinnedMetadataEditor
from integrations.onec_cli.process import ProcessOutcome, ProcessRequest
from tools.metadata import (
    AddTabularSectionAttributeRequest,
    MetadataAttributeDefinition,
    MetadataAttributeType,
    MetadataFailureKind,
    MetadataOperationName,
)
from tools.onec import ConfigurationTarget, OperationControls, OperationStatus

_BASE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"
 xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <Document>
    <Properties><Name>Order</Name></Properties>
    <ChildObjects>
      <TabularSection>
        <Properties><Name>Lines</Name></Properties>
        <ChildObjects />
      </TabularSection>
    </ChildObjects>
  </Document>
</MetaDataObject>
"""


def _with_attribute(name: str = "Discount", *, unrelated: bool = False) -> str:
    extra = "<Comment>unexpected</Comment>" if unrelated else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"
 xmlns:v8="http://v8.1c.ru/8.1/data/core" xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <Document>
    <Properties><Name>Order</Name></Properties>
    <ChildObjects>
      <TabularSection>
        <Properties><Name>Lines</Name>{extra}</Properties>
        <ChildObjects>
          <Attribute>
            <Properties>
              <Name>{name}</Name>
              <Type>
                <v8:Type>xs:decimal</v8:Type>
                <v8:NumberQualifiers>
                  <v8:Digits>15</v8:Digits><v8:FractionDigits>2</v8:FractionDigits>
                </v8:NumberQualifiers>
              </Type>
            </Properties>
          </Attribute>
        </ChildObjects>
      </TabularSection>
    </ChildObjects>
  </Document>
</MetaDataObject>
"""


def _skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    skill = root / ".claude" / "skills" / "meta-edit"
    scripts = skill / "scripts"
    scripts.mkdir(parents=True)
    (root / REVISION_MARKER).write_text(PINNED_REVISION + "\n", encoding="ascii")
    (skill / "SKILL.md").write_text(
        "---\nname: meta-edit\ndescription: Edit 1C metadata\nallowed-tools: Bash, Read\n---\n",
        encoding="utf-8",
    )
    (scripts / "meta-edit.ps1").write_text("# pinned unit-test script\n", encoding="utf-8")
    return root


def _source_root(tmp_path: Path, xml: str = _BASE_XML) -> Path:
    root = tmp_path / "source"
    source = root / "Documents" / "Order.xml"
    source.parent.mkdir(parents=True)
    source.write_text(xml, encoding="utf-8")
    return root


def _request() -> AddTabularSectionAttributeRequest:
    return AddTabularSectionAttributeRequest(
        ConfigurationTarget("Document", "Order"),
        "Lines",
        MetadataAttributeDefinition("Discount", MetadataAttributeType.number(15, 2)),
    )


class _Runner:
    def __init__(
        self,
        outcome: ProcessOutcome,
        mutate: Callable[[ProcessRequest], None] | None = None,
    ) -> None:
        self.outcome = outcome
        self.mutate = mutate
        self.calls: list[ProcessRequest] = []

    async def run(self, request: ProcessRequest, controls: OperationControls) -> ProcessOutcome:
        del controls
        self.calls.append(request)
        if self.mutate is not None:
            self.mutate(request)
        return self.outcome


def _replace_source(request: ProcessRequest, xml: str) -> None:
    arguments = request.arguments
    Path(arguments[arguments.index("-ObjectPath") + 1]).write_text(xml, encoding="utf-8")


def test_contract_rejects_invalid_tabular_section_identifier() -> None:
    with pytest.raises(ValueError, match="tabular section"):
        AddTabularSectionAttributeRequest(
            ConfigurationTarget("Document", "Order"),
            "Bad Name",
            MetadataAttributeDefinition("Discount", MetadataAttributeType.number()),
        )


def test_editor_declares_tabular_section_attribute_capability(tmp_path: Path) -> None:
    editor = PinnedMetadataEditor(
        _source_root(tmp_path),
        _skills_root(tmp_path),
        _Runner(ProcessOutcome(True, 0, 0.01)),
    )

    capability = editor.capabilities().get(MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE)

    assert capability is not None and capability.available
    assert capability.supported_object_types == ("Catalog", "Document")
    assert capability.provenance is not None
    assert capability.provenance.revision == PINNED_REVISION


@pytest.mark.asyncio
async def test_tabular_section_attribute_uses_pinned_typed_operation(tmp_path: Path) -> None:
    runner = _Runner(
        ProcessOutcome(True, 0, 0.01),
        lambda request: _replace_source(request, _with_attribute()),
    )
    editor = PinnedMetadataEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_tabular_section_attribute(_request())

    assert result.succeeded
    assert result.operation is MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE
    assert result.receipt is not None
    assert result.receipt.tabular_section == "Lines"
    arguments = runner.calls[0].arguments
    assert arguments[arguments.index("-Operation") + 1] == "add-ts-attribute"
    assert arguments[arguments.index("-Value") + 1] == "Lines.Discount: Number(15,2)"

    attestation = await editor.attest_tabular_section_attribute(_request())
    assert attestation.succeeded
    assert attestation.attestation is not None
    assert attestation.attestation.tabular_section == "Lines"


@pytest.mark.asyncio
async def test_duplicate_nested_attribute_is_terminal_before_editor(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.01))
    editor = PinnedMetadataEditor(
        _source_root(tmp_path, _with_attribute("discount")),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.add_tabular_section_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.DUPLICATE_ATTRIBUTE
    assert runner.calls == []


@pytest.mark.asyncio
async def test_missing_tabular_section_is_terminal_before_editor(tmp_path: Path) -> None:
    runner = _Runner(ProcessOutcome(True, 0, 0.01))
    editor = PinnedMetadataEditor(
        _source_root(tmp_path, _BASE_XML.replace("<Name>Lines</Name>", "<Name>Other</Name>")),
        _skills_root(tmp_path),
        runner,
    )

    result = await editor.add_tabular_section_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.TARGET_NOT_FOUND
    assert runner.calls == []


@pytest.mark.asyncio
async def test_unrelated_nested_xml_churn_is_rejected(tmp_path: Path) -> None:
    runner = _Runner(
        ProcessOutcome(True, 0, 0.01),
        lambda request: _replace_source(request, _with_attribute(unrelated=True)),
    )
    editor = PinnedMetadataEditor(_source_root(tmp_path), _skills_root(tmp_path), runner)

    result = await editor.add_tabular_section_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION


@pytest.mark.asyncio
async def test_wrong_nested_type_is_not_attested(tmp_path: Path) -> None:
    wrong = _with_attribute().replace("xs:decimal", "xs:string")
    editor = PinnedMetadataEditor(
        _source_root(tmp_path, wrong),
        _skills_root(tmp_path),
        _Runner(ProcessOutcome(True, 0, 0.01)),
    )

    result = await editor.attest_tabular_section_attribute(_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
