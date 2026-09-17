from __future__ import annotations

from pathlib import Path

from integrations.effective_configuration import ExistingExtensionInput, source_tree_fingerprint
from integrations.extension_metadata_target import (
    assert_materialized_target_binding,
    assess_extension_metadata_target,
)
from tools.metadata import MetadataOperationName
from tools.onec import ConfigurationTarget

_BASE_UUID = "11111111-1111-1111-1111-111111111111"
_EXTENSION_UUID = "22222222-2222-2222-2222-222222222222"
_TARGET = ConfigurationTarget("Catalog", "GoldenItem")


def _xml(
    *,
    uuid: str = _BASE_UUID,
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
  <Catalog uuid="{uuid}">
    <Properties><Name>GoldenItem</Name>{ownership}</Properties>
    <ChildObjects />
  </Catalog>
</MetaDataObject>
"""


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "base"
    extension = tmp_path / "extension"
    target = base / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True)
    target.write_text(_xml(), encoding="utf-8")
    extension.mkdir()
    return base, extension


def _write_adopted(extension: Path) -> None:
    target = extension / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        _xml(uuid=_EXTENSION_UUID, adopted=True, extended_uuid=_BASE_UUID),
        encoding="utf-8",
    )


def test_missing_adopted_representation_is_still_pre_mutation_eligible(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)

    result = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
    )

    assert result.supported
    assert result.binding is not None
    assert result.binding.base_object_uuid == _BASE_UUID
    assert result.binding.source_path.value == "Catalogs/GoldenItem.xml"
    assert "will be materialized" in result.reason


def test_missing_adopted_representation_blocks_tabular_child_materialization(
    tmp_path: Path,
) -> None:
    base, extension = _roots(tmp_path)

    result = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
        _TARGET,
    )

    assert not result.supported
    assert result.binding is None
    assert result.direct_fallback_safe
    assert "already-adopted" in result.reason
    assert "child sections" in result.reason


def test_target_identity_is_stable_across_adopted_object_materialization(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    before = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
    )
    assert before.binding is not None

    _write_adopted(extension)
    after = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
    )

    assert after.binding is not None
    assert after.binding.identity_sha256 == before.binding.identity_sha256
    assert "already exists" in after.reason


def test_different_semantic_operation_has_different_durable_identity(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    _write_adopted(extension)
    simple = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
    )
    nested = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE,
        _TARGET,
    )

    assert simple.binding is not None and nested.binding is not None
    assert simple.binding.identity_sha256 != nested.binding.identity_sha256


def test_preexisting_extension_collision_blocks_without_direct_fallback(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    existing = tmp_path / "existing"
    _write_adopted(existing)
    manifest = ExistingExtensionInput(
        "CustomerExt",
        existing,
        "test-customer-extension",
        "revision-1",
        source_fingerprint=source_tree_fingerprint(existing),
    )

    result = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
        preexisting_extensions=(manifest,),
    )

    assert not result.supported
    assert result.binding is None
    assert not result.direct_fallback_safe
    assert "CustomerExt" in result.reason


def test_malformed_task_owned_representation_blocks_instead_of_becoming_pending(
    tmp_path: Path,
) -> None:
    base, extension = _roots(tmp_path)
    target = extension / "Catalogs" / "GoldenItem.xml"
    target.parent.mkdir(parents=True)
    target.write_text(_xml(uuid=_EXTENSION_UUID), encoding="utf-8")

    result = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
    )

    assert not result.supported
    assert result.binding is None
    assert not result.direct_fallback_safe


def test_materialized_binding_must_still_match_selected_base_identity(tmp_path: Path) -> None:
    base, extension = _roots(tmp_path)
    result = assess_extension_metadata_target(
        base,
        extension,
        MetadataOperationName.ADD_ATTRIBUTE,
        _TARGET,
    )
    assert result.binding is not None

    assert_materialized_target_binding(
        result.binding,
        base_source_sha256=result.binding.base_source_sha256,
        base_object_uuid=result.binding.base_object_uuid,
    )
