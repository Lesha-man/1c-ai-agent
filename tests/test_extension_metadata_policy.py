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
_OTHER_UUID = "33333333-3333-3333-3333-333333333333"


def _metadata_xml(
    object_type: str,
    name: str,
    uuid: str,
    *,
    adopted: bool = False,
    extended_uuid: str | None = None,
) -> str:
    ownership = ""
    if adopted:
        ownership += "<ObjectBelonging>Adopted</ObjectBelonging>"
    if extended_uuid is not None:
        ownership += f"<ExtendedConfigurationObject>{extended_uuid}</ExtendedConfigurationObject>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <{object_type} uuid="{uuid}">
    <Properties><Name>{name}</Name>{ownership}</Properties>
    <ChildObjects />
  </{object_type}>
</MetaDataObject>
"""


def _write_object(
    root: Path,
    target: ConfigurationTarget,
    xml: str,
) -> Path:
    directory = "Catalogs" if target.object_type == "Catalog" else "Documents"
    path = root / directory / f"{target.name}.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml, encoding="utf-8")
    return path


def _roots(
    tmp_path: Path,
    *,
    object_type: str = "Catalog",
    name: str = "GoldenItem",
) -> tuple[Path, Path, ConfigurationTarget]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()
    target = ConfigurationTarget(object_type, name)
    _write_object(base, target, _metadata_xml(object_type, name, _BASE_UUID))
    _write_object(
        extension,
        target,
        _metadata_xml(
            object_type,
            name,
            _EXTENSION_UUID,
            adopted=True,
            extended_uuid=_BASE_UUID,
        ),
    )
    return base, extension, target


@pytest.mark.parametrize("object_type", ["Catalog", "Document"])
def test_assessment_binds_supported_adopted_metadata(
    tmp_path: Path,
    object_type: str,
) -> None:
    base, extension, target = _roots(tmp_path, object_type=object_type)

    binding = assess_extension_metadata_representation(base, extension, target)

    expected_directory = "Catalogs" if object_type == "Catalog" else "Documents"
    assert binding.target == target
    assert binding.source_path.value == f"{expected_directory}/GoldenItem.xml"
    assert binding.base_object_uuid == _BASE_UUID
    assert binding.extension_object_uuid == _EXTENSION_UUID
    assert len(binding.base_source_sha256) == 64
    assert len(binding.extension_source_sha256) == 64
    assert len(binding.identity_sha256) == 64
    assert binding.to_dict()["identity_sha256"] == binding.identity_sha256


def test_missing_task_extension_representation_is_distinguished(tmp_path: Path) -> None:
    base, extension, target = _roots(tmp_path)
    (extension / "Catalogs" / "GoldenItem.xml").unlink()

    with pytest.raises(ExtensionMetadataPolicyError) as caught:
        assess_extension_metadata_representation(base, extension, target)

    assert caught.value.representation_missing is True
    assert caught.value.direct_fallback_safe is True


@pytest.mark.parametrize(
    ("extension_xml", "message"),
    [
        (
            _metadata_xml("Catalog", "GoldenItem", _EXTENSION_UUID),
            "ObjectBelonging=Adopted",
        ),
        (
            _metadata_xml(
                "Catalog",
                "GoldenItem",
                _EXTENSION_UUID,
                adopted=True,
                extended_uuid=_OTHER_UUID,
            ),
            "does not map",
        ),
        (
            _metadata_xml(
                "Catalog",
                "GoldenItem",
                _BASE_UUID,
                adopted=True,
                extended_uuid=_BASE_UUID,
            ),
            "must differ",
        ),
    ],
)
def test_malformed_or_ambiguous_adoption_blocks(
    tmp_path: Path,
    extension_xml: str,
    message: str,
) -> None:
    base, extension, target = _roots(tmp_path)
    _write_object(extension, target, extension_xml)

    with pytest.raises(ExtensionMetadataPolicyError, match=message) as caught:
        assess_extension_metadata_representation(base, extension, target)

    assert caught.value.representation_missing is False
    assert caught.value.direct_fallback_safe is False


def test_nonordinary_base_metadata_blocks(tmp_path: Path) -> None:
    base, extension, target = _roots(tmp_path)
    _write_object(
        base,
        target,
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _BASE_UUID,
            adopted=True,
            extended_uuid=_OTHER_UUID,
        ),
    )

    with pytest.raises(ExtensionMetadataPolicyError, match="ordinary base-configuration"):
        assess_extension_metadata_representation(base, extension, target)


def test_preexisting_extension_same_object_blocks_precedence(tmp_path: Path) -> None:
    base, extension, target = _roots(tmp_path)
    customer = tmp_path / "customer-extension"
    customer.mkdir()
    _write_object(
        customer,
        target,
        _metadata_xml(
            "Catalog",
            "GoldenItem",
            _OTHER_UUID,
            adopted=True,
            extended_uuid=_BASE_UUID,
        ),
    )
    existing = ExistingExtensionInput(
        "CustomerExtension",
        customer,
        "unit-test",
        "revision-1",
    )

    with pytest.raises(ExtensionMetadataPolicyError, match="pre-existing extension"):
        assess_extension_metadata_representation(
            base,
            extension,
            target,
            preexisting_extensions=(existing,),
        )


def test_unsupported_target_shapes_fail_before_source_access(tmp_path: Path) -> None:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    base.mkdir()
    extension.mkdir()

    with pytest.raises(ExtensionMetadataPolicyError, match="top-level"):
        assess_extension_metadata_representation(
            base,
            extension,
            ConfigurationTarget("Catalog", "GoldenItem", ("TabularSection", "Lines")),
        )
    with pytest.raises(ExtensionMetadataPolicyError, match="not repository-certified"):
        assess_extension_metadata_representation(
            base,
            extension,
            ConfigurationTarget("InformationRegister", "Prices"),
        )


def test_unsafe_xml_is_rejected_without_fallback(tmp_path: Path) -> None:
    base, extension, target = _roots(tmp_path)
    source = extension / "Catalogs" / "GoldenItem.xml"
    source.write_text(
        "<!DOCTYPE x [<!ENTITY p SYSTEM 'file:///etc/passwd'>]><MetaDataObject>&p;</MetaDataObject>",
        encoding="utf-8",
    )

    with pytest.raises(ExtensionMetadataPolicyError, match="prohibited DTD/entity") as caught:
        assess_extension_metadata_representation(base, extension, target)

    assert caught.value.direct_fallback_safe is False
