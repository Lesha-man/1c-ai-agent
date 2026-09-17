from __future__ import annotations

from pathlib import Path

import pytest

from integrations.effective_configuration import ExistingExtensionInput
from integrations.extension_metadata_policy import (
    ExtensionMetadataPolicyError,
    assess_extension_metadata_representation,
)
from tools.onec import ConfigurationTarget

_BASE_UUID = "11111111-1111-1111-1111-111111111111"
_EXTENSION_UUID = "22222222-2222-2222-2222-222222222222"


def _metadata_xml(*, extension: bool, extra: str = "") -> str:
    ownership = ""
    uuid = _BASE_UUID
    if extension:
        uuid = _EXTENSION_UUID
        ownership = (
            "<ObjectBelonging>Adopted</ObjectBelonging>"
            f"<ExtendedConfigurationObject>{_BASE_UUID}</ExtendedConfigurationObject>"
        )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog uuid="{uuid}">
    <Properties><Name>GoldenItem</Name>{ownership}</Properties>
    <ChildObjects>{extra}</ChildObjects>
  </Catalog>
</MetaDataObject>
"""


def _write(root: Path, *, extension: bool, extra: str = "") -> Path:
    source = root / "Catalogs" / "GoldenItem.xml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(_metadata_xml(extension=extension, extra=extra), encoding="utf-8")
    return source


def test_binding_identity_survives_authorized_extension_source_edit(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    _write(base, extension=False)
    source = _write(extension, extension=True)
    target = ConfigurationTarget("Catalog", "GoldenItem")

    before = assess_extension_metadata_representation(base, extension, target)
    source.write_text(
        _metadata_xml(
            extension=True,
            extra=(
                '<Attribute uuid="33333333-3333-3333-3333-333333333333">'
                "<Properties><Name>AddedByTypedEditor</Name></Properties>"
                "</Attribute>"
            ),
        ),
        encoding="utf-8",
    )
    after = assess_extension_metadata_representation(base, extension, target)

    assert before.extension_source_sha256 != after.extension_source_sha256
    assert before.identity_sha256 == after.identity_sha256


def test_preexisting_extension_must_match_snapshotted_fingerprint(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    customer = tmp_path / "customer"
    base.mkdir()
    extension.mkdir()
    customer.mkdir()
    _write(base, extension=False)
    _write(extension, extension=True)
    unrelated = customer / "CommonModules" / "CustomerOnly" / "Ext" / "Module.bsl"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("Procedure Before() EndProcedure\n", encoding="utf-8")
    existing = ExistingExtensionInput(
        "CustomerExtension",
        customer,
        "unit-test",
        "revision-1",
    )
    unrelated.write_text("Procedure After() EndProcedure\n", encoding="utf-8")

    with pytest.raises(
        ExtensionMetadataPolicyError,
        match="changed after effective-state snapshot",
    ):
        assess_extension_metadata_representation(
            base,
            extension,
            ConfigurationTarget("Catalog", "GoldenItem"),
            preexisting_extensions=(existing,),
        )
