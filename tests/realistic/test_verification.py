from __future__ import annotations

import hashlib
from pathlib import Path

from tests.realistic.verification import (
    _snapshot_verification_projection,
    _verification_dump_target,
    configuration_target,
    object_projection,
    object_projection_matches,
    verification_projection,
    verification_projection_matches,
)
from tools.onec import ConfigurationTarget


def _snapshot_value(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}|size:{len(data)}"


def test_configuration_target_is_bound_to_trusted_metadata_identity(tmp_path: Path) -> None:
    source = tmp_path / "source"
    metadata = source / "Catalogs" / "Items.xml"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses">
  <Catalog>
    <Properties><Name>Items</Name></Properties>
  </Catalog>
</MetaDataObject>
""",
        encoding="utf-8",
    )

    target = configuration_target(
        source,
        "Catalogs/Items/Ext/ObjectModule.bsl",
    )

    assert target.reference == "Catalog.Items"


def test_nested_form_uses_canonical_child_dump_target() -> None:
    parent = ConfigurationTarget("Catalog", "Items")

    target = _verification_dump_target(
        "Catalogs/Items/Forms/ItemForm/Ext/Form/Module.bsl",
        parent,
    )

    assert target.reference == "Catalog.Items.Form.ItemForm"


def test_direct_module_keeps_top_level_dump_target() -> None:
    parent = ConfigurationTarget("Catalog", "Items")

    target = _verification_dump_target(
        "Catalogs/Items/Ext/ObjectModule.bsl",
        parent,
    )

    assert target == parent


def test_stale_test_object_cannot_match_private_oracle() -> None:
    pristine = {
        "Catalogs/Items.xml": "metadata",
        "Catalogs/Items/Ext/ObjectModule.bsl": "fixed",
        "Documents/Order.xml": "unrelated",
    }
    stale_test_dump = {
        "Catalogs/Items.xml": "metadata",
        "Catalogs/Items/Ext/ObjectModule.bsl": "seeded",
    }

    expected = object_projection(
        pristine,
        "Catalogs/Items/Ext/ObjectModule.bsl",
    )
    actual = object_projection(
        stale_test_dump,
        "Catalogs/Items/Ext/ObjectModule.bsl",
    )

    assert actual != expected


def test_missing_test_object_is_an_oracle_mismatch() -> None:
    pristine = {
        "Catalogs/Items.xml": "metadata",
        "Catalogs/Items/Ext/ObjectModule.bsl": "fixed",
    }

    assert not object_projection_matches(
        pristine,
        {"Documents/Order.xml": "unrelated"},
        "Catalogs/Items/Ext/ObjectModule.bsl",
    )


def test_direct_verification_projection_excludes_sibling_children() -> None:
    target_path = "Catalogs/Items/Ext/ObjectModule.bsl"
    snapshot = {
        "Catalogs/Items.xml": "metadata",
        target_path: "fixed",
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        "Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "form",
        "Catalogs/Items/Forms/ItemForm/Ext/Form/Module.bsl": "form-module",
    }

    assert verification_projection(snapshot, target_path) == {
        "Catalogs/Items.xml": "metadata",
        target_path: "fixed",
    }


def test_child_verification_projection_is_exact_child_subtree() -> None:
    target_path = "Catalogs/Items/Forms/ItemForm/Ext/Form/Module.bsl"
    snapshot = {
        "Catalogs/Items.xml": "parent-metadata",
        "Catalogs/Items/Ext/ObjectModule.bsl": "parent-module",
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        "Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "form",
        target_path: "fixed",
        "Catalogs/Items/Forms/OtherForm.xml": "other-metadata",
        "Catalogs/Items/Forms/OtherForm/Ext/Form.xml": "other-form",
    }

    assert verification_projection(snapshot, target_path) == {
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        "Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "form",
        target_path: "fixed",
    }


def test_child_verification_projection_rejects_missing_target() -> None:
    target_path = "Catalogs/Items/Forms/ItemForm/Ext/Form/Module.bsl"
    expected = {
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        "Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "form",
        target_path: "fixed",
    }
    actual = {
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        "Catalogs/Items/Forms/ItemForm/Ext/Form.xml": "form",
    }

    assert not verification_projection_matches(expected, actual, target_path)


def test_dump_projection_missing_hashed_target_is_clean_mismatch(tmp_path: Path) -> None:
    dump_root = tmp_path / "dump"
    metadata = dump_root / "Catalogs" / "Items.xml"
    metadata.parent.mkdir(parents=True)
    metadata_bytes = b"<MetaDataObject/>"
    metadata.write_bytes(metadata_bytes)

    target_path = "Catalogs/Items/Ext/ObjectModule.bsl"
    expected = {
        "Catalogs/Items.xml": f"size:{len(metadata_bytes)}",
        target_path: _snapshot_value(b"fixed"),
    }
    expected_scope = verification_projection(expected, target_path)

    actual = _snapshot_verification_projection(dump_root, expected_scope, target_path)

    assert target_path not in actual
    assert not verification_projection_matches(expected_scope, actual, target_path)


def test_dump_projection_hashes_present_expected_target(tmp_path: Path) -> None:
    dump_root = tmp_path / "dump"
    metadata = dump_root / "Catalogs" / "Items.xml"
    module = dump_root / "Catalogs" / "Items" / "Ext" / "ObjectModule.bsl"
    module.parent.mkdir(parents=True)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata_bytes = b"<MetaDataObject/>"
    module_bytes = b"fixed"
    metadata.write_bytes(metadata_bytes)
    module.write_bytes(module_bytes)

    target_path = "Catalogs/Items/Ext/ObjectModule.bsl"
    expected = {
        "Catalogs/Items.xml": f"size:{len(metadata_bytes)}",
        target_path: _snapshot_value(module_bytes),
    }
    expected_scope = verification_projection(expected, target_path)

    actual = _snapshot_verification_projection(dump_root, expected_scope, target_path)

    assert actual == expected_scope


def test_independent_verifier_avoids_redundant_full_designer_check() -> None:
    text = Path(__file__).with_name("verification.py").read_text(encoding="utf-8")

    assert "mcp.dump_objects" in text
    assert "OneCCliAdapter" not in text
    assert ".check_configuration(" not in text


def test_extension_form_oracle_projection_ignores_adoption_support_files() -> None:
    target_path = "Catalogs/Items/Forms/ItemForm/Ext/Form.xml"
    snapshot = {
        "Configuration.xml": "extension-root",
        "Catalogs/Items.xml": "adopted-parent",
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        target_path: "oracle-form",
    }

    assert verification_projection(snapshot, target_path) == {
        "Catalogs/Items/Forms/ItemForm.xml": "form-metadata",
        target_path: "oracle-form",
    }
