from __future__ import annotations

from pathlib import Path

from tests.realistic.verification import (
    configuration_target,
    object_projection,
    object_projection_matches,
)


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


def test_independent_designer_uses_provenance_bound_check_profile() -> None:
    text = Path(__file__).with_name("verification.py").read_text(encoding="utf-8")

    assert "configuration_check_profile_for_source_origin" in text
    assert "configuration_check_profile=configuration_check_profile_for_source_origin(" in text
    assert "config.source_origin" in text
