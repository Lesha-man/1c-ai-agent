from __future__ import annotations

from pathlib import Path

import pytest

from integrations.metadata_inspection import inspect_metadata_source
from tools.metadata_inspection import (
    MAX_METADATA_MEMBERS,
    MAX_TYPE_SUMMARY_CHARS,
    CommonModuleExecution,
    MetadataInspectionError,
    MetadataInspectionFailureKind,
    MetadataInspectionRequest,
    MetadataMemberKind,
    MetadataObjectKind,
    MetadataOwnership,
)
from tools.onec import ConfigurationTarget

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


def _request(
    kind: str,
    name: str,
    ownership: MetadataOwnership | None = None,
) -> MetadataInspectionRequest:
    return MetadataInspectionRequest(ConfigurationTarget(kind, name), ownership)


def _write_object(root: Path, directory: str, name: str, xml: str) -> Path:
    path = root / directory / f"{name}.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml, encoding="utf-8")
    return path


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def test_real_fixture_catalog_is_normalized_with_source_provenance() -> None:
    result = inspect_metadata_source(
        FIXTURE,
        _request("Catalog", "GoldenItem"),
        source_revision="fixture-v1",
    )

    assert result.object_kind is MetadataObjectKind.CATALOG
    assert result.ownership is MetadataOwnership.BASE
    assert result.target.reference == "Catalog.GoldenItem"
    assert result.provenance.source_path.value == "Catalogs/GoldenItem.xml"
    assert result.provenance.source_revision == "fixture-v1"
    assert len(result.provenance.source_sha256) == 64
    assert [item.name for item in result.modules] == ["ObjectModule"]
    assert result.modules[0].source_path.value == "Catalogs/GoldenItem/Ext/ObjectModule.bsl"
    assert not result.truncated


def test_real_fixture_common_module_exposes_execution_semantics() -> None:
    result = inspect_metadata_source(
        FIXTURE,
        _request("CommonModule", "М"),
        source_revision="fixture-v1",
    )

    assert result.object_kind is MetadataObjectKind.COMMON_MODULE
    assert result.common_module_execution == CommonModuleExecution(
        global_=False,
        client_managed_application=False,
        server=True,
        external_connection=False,
        client_ordinary_application=False,
        server_call=False,
        privileged=False,
        return_values_reuse="DontUse",
    )
    assert [item.name for item in result.modules] == ["Module"]
    assert result.modules[0].source_path.value == "CommonModules/М/Ext/Module.bsl"
    assert len(result.modules[0].source_sha256) == 64


def test_information_register_structure_keeps_dimensions_resources_and_register_properties(
    tmp_path: Path,
) -> None:
    _write_object(
        tmp_path,
        "InformationRegisters",
        "Prices",
        """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns:v8="http://v8.1c.ru/8.1/data/core">
  <InformationRegister>
    <Properties>
      <Name>Prices</Name>
      <Periodicity>Day</Periodicity>
      <WriteMode>RecorderSubordinate</WriteMode>
      <Recorders><Item>Document.PriceImport</Item></Recorders>
    </Properties>
    <ChildObjects>
      <Dimension><Properties><Name>Nomenclature</Name><Type><v8:Type>CatalogRef.Nomenclature</v8:Type></Type></Properties></Dimension>
      <Dimension><Properties><Name>PriceType</Name><Type><v8:Type>CatalogRef.PriceTypes</v8:Type></Type></Properties></Dimension>
      <Resource><Properties><Name>Price</Name><Type><v8:Type>xs:decimal</v8:Type></Type></Properties></Resource>
      <Attribute><Properties><Name>Source</Name><Type><v8:Type>xs:string</v8:Type></Type></Properties></Attribute>
    </ChildObjects>
  </InformationRegister>
</MetaDataObject>
""",
    )

    result = inspect_metadata_source(
        tmp_path,
        _request("InformationRegister", "Prices"),
        source_revision="rev-42",
    )

    assert [item.name for item in result.dimensions] == ["Nomenclature", "PriceType"]
    assert all(item.kind is MetadataMemberKind.DIMENSION for item in result.dimensions)
    assert [item.name for item in result.resources] == ["Price"]
    assert [item.name for item in result.attributes] == ["Source"]
    assert result.periodicity == "Day"
    assert result.write_mode == "RecorderSubordinate"
    assert result.recorders == ("Document.PriceImport",)
    assert "CatalogRef.Nomenclature" in (result.dimensions[0].type_summary or "")


def test_document_structure_contains_attributes_table_sections_forms_and_all_modules(
    tmp_path: Path,
) -> None:
    _write_object(
        tmp_path,
        "Documents",
        "Order",
        """<MetaDataObject>
  <Document>
    <Properties><Name>Order</Name></Properties>
    <ChildObjects>
      <Attribute><Properties><Name>Customer</Name></Properties></Attribute>
      <TabularSection>
        <Properties><Name>Lines</Name></Properties>
        <ChildObjects>
          <Attribute><Properties><Name>Item</Name></Properties></Attribute>
          <Attribute><Properties><Name>Quantity</Name></Properties></Attribute>
        </ChildObjects>
      </TabularSection>
      <Form><Properties><Name>DocumentForm</Name></Properties></Form>
    </ChildObjects>
  </Document>
</MetaDataObject>""",
    )
    module_root = tmp_path / "Documents" / "Order" / "Ext"
    module_root.mkdir(parents=True)
    (module_root / "ObjectModule.bsl").write_text(
        "Процедура X()\nКонецПроцедуры",
        encoding="utf-8",
    )
    (module_root / "ManagerModule.bsl").write_text("", encoding="utf-8")
    form_module = (
        tmp_path
        / "Documents"
        / "Order"
        / "Forms"
        / "DocumentForm"
        / "Ext"
        / "Form"
        / "Module.bsl"
    )
    form_module.parent.mkdir(parents=True)
    form_module.write_text("Процедура ПриОткрытии()\nКонецПроцедуры", encoding="utf-8")

    result = inspect_metadata_source(
        tmp_path,
        _request("Document", "Order"),
        source_revision="rev-doc",
    )

    assert [item.name for item in result.attributes] == ["Customer"]
    assert [item.name for item in result.tabular_sections] == ["Lines"]
    assert [item.name for item in result.tabular_sections[0].attributes] == ["Item", "Quantity"]
    assert result.forms == ("DocumentForm",)
    assert [item.identity for item in result.modules] == [
        "ManagerModule",
        "ObjectModule",
        "DocumentForm.FormModule",
    ]
    form = result.modules[-1]
    assert form.owner == "DocumentForm"
    assert form.source_path.value == "Documents/Order/Forms/DocumentForm/Ext/Form/Module.bsl"
    assert all(len(item.source_sha256) == 64 for item in result.modules)


def test_extension_ownership_is_explicit_and_never_inferred() -> None:
    result = inspect_metadata_source(
        FIXTURE,
        _request("Catalog", "GoldenItem", MetadataOwnership.EXTENSION),
        source_revision="extension-rev",
        ownership=MetadataOwnership.EXTENSION,
    )

    assert result.ownership is MetadataOwnership.EXTENSION
    assert result.provenance.source_revision == "extension-rev"


def test_wrong_explicit_ownership_does_not_cross_source_scope() -> None:
    with pytest.raises(MetadataInspectionError) as exc_info:
        inspect_metadata_source(
            FIXTURE,
            _request("Catalog", "GoldenItem", MetadataOwnership.EXTENSION),
            source_revision="base-rev",
            ownership=MetadataOwnership.BASE,
        )
    assert exc_info.value.kind is MetadataInspectionFailureKind.NOT_FOUND


def test_case_insensitive_lookup_returns_authoritative_source_identity() -> None:
    result = inspect_metadata_source(
        FIXTURE,
        _request("Catalog", "goldenitem"),
        source_revision="fixture-v1",
    )

    assert result.target.reference == "Catalog.GoldenItem"


def test_casefold_collision_fails_closed_as_ambiguous(tmp_path: Path) -> None:
    directory = tmp_path / "Catalogs"
    directory.mkdir()
    for name in ("Straße", "Strasse"):
        (directory / f"{name}.xml").write_text(
            "<MetaDataObject><Catalog><Properties>"
            f"<Name>{name}</Name>"
            "</Properties><ChildObjects /></Catalog></MetaDataObject>",
            encoding="utf-8",
        )

    with pytest.raises(MetadataInspectionError) as exc_info:
        inspect_metadata_source(
            tmp_path,
            _request("Catalog", "STRASSE"),
            source_revision="rev",
        )

    assert exc_info.value.kind is MetadataInspectionFailureKind.AMBIGUOUS


def test_unsupported_kind_and_malformed_source_are_distinct(tmp_path: Path) -> None:
    with pytest.raises(MetadataInspectionError) as unsupported:
        inspect_metadata_source(
            tmp_path,
            _request("Report", "Sales"),
            source_revision="rev",
        )
    assert unsupported.value.kind is MetadataInspectionFailureKind.UNSUPPORTED_KIND

    _write_object(tmp_path, "Catalogs", "Broken", "<MetaDataObject><Catalog>")
    with pytest.raises(MetadataInspectionError) as malformed:
        inspect_metadata_source(
            tmp_path,
            _request("Catalog", "Broken"),
            source_revision="rev",
        )
    assert malformed.value.kind is MetadataInspectionFailureKind.MALFORMED_SOURCE


def test_large_object_is_deterministically_bounded_and_reports_omissions(tmp_path: Path) -> None:
    attributes = "".join(
        f"<Attribute><Properties><Name>A{index:03d}</Name></Properties></Attribute>"
        for index in reversed(range(MAX_METADATA_MEMBERS + 12))
    )
    _write_object(
        tmp_path,
        "Catalogs",
        "Large",
        "<MetaDataObject><Catalog><Properties><Name>Large</Name></Properties>"
        f"<ChildObjects>{attributes}</ChildObjects></Catalog></MetaDataObject>",
    )

    result = inspect_metadata_source(
        tmp_path,
        _request("Catalog", "Large"),
        source_revision="rev-large",
    )

    assert len(result.attributes) == MAX_METADATA_MEMBERS
    assert result.attributes[0].name == "A000"
    assert result.attributes[-1].name == f"A{MAX_METADATA_MEMBERS - 1:03d}"
    assert result.omitted_member_count == 12
    assert result.truncated


def test_complex_type_summary_marks_its_own_truncation(tmp_path: Path) -> None:
    leaves = "".join(f"<T{index}>Value{index}</T{index}>" for index in range(24))
    _write_object(
        tmp_path,
        "Catalogs",
        "Typed",
        "<MetaDataObject><Catalog><Properties><Name>Typed</Name></Properties>"
        "<ChildObjects><Attribute><Properties><Name>A</Name><Type>"
        f"{leaves}</Type></Properties></Attribute></ChildObjects></Catalog></MetaDataObject>",
    )

    result = inspect_metadata_source(
        tmp_path,
        _request("Catalog", "Typed"),
        source_revision="rev-type",
    )

    summary = result.attributes[0].type_summary or ""
    assert len(summary) <= MAX_TYPE_SUMMARY_CHARS
    assert "[type summary truncated]" in summary


def test_unsafe_expected_module_path_fails_closed_instead_of_looking_absent(
    tmp_path: Path,
) -> None:
    _write_object(
        tmp_path,
        "Catalogs",
        "UnsafeModule",
        "<MetaDataObject><Catalog><Properties><Name>UnsafeModule</Name></Properties>"
        "<ChildObjects /></Catalog></MetaDataObject>",
    )
    module = tmp_path / "Catalogs" / "UnsafeModule" / "Ext" / "ObjectModule.bsl"
    module.parent.mkdir(parents=True)
    try:
        module.symlink_to(tmp_path / "missing-module.bsl")
    except OSError:
        pytest.skip("symlink creation is unavailable on this platform")

    with pytest.raises(MetadataInspectionError) as exc_info:
        inspect_metadata_source(
            tmp_path,
            _request("Catalog", "UnsafeModule"),
            source_revision="rev-unsafe",
        )

    assert exc_info.value.kind is MetadataInspectionFailureKind.SOURCE_UNAVAILABLE


def test_inspection_does_not_mutate_source_tree(tmp_path: Path) -> None:
    _write_object(
        tmp_path,
        "AccumulationRegisters",
        "Stock",
        """<MetaDataObject><AccumulationRegister>
<Properties><Name>Stock</Name><RegisterType>Balances</RegisterType></Properties>
<ChildObjects><Dimension><Properties><Name>Warehouse</Name></Properties></Dimension>
<Resource><Properties><Name>Quantity</Name></Properties></Resource></ChildObjects>
</AccumulationRegister></MetaDataObject>""",
    )
    before = _tree_bytes(tmp_path)

    result = inspect_metadata_source(
        tmp_path,
        _request("AccumulationRegister", "Stock"),
        source_revision="rev-stock",
    )

    assert result.register_type == "Balances"
    assert _tree_bytes(tmp_path) == before