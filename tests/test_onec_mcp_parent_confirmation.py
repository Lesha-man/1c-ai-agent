from __future__ import annotations

import pytest

from integrations.onec_mcp.adapter import _confirm_parent_object_load
from tools.onec import SourcePath


@pytest.mark.parametrize(
    ("paths", "objects", "expected"),
    (
        ((SourcePath("Catalogs/Items.xml"),), ("Catalog.Items",), True),
        ((SourcePath("Documents/Items.xml"),), ("Catalog.Items",), False),
        ((SourcePath("Catalogs/Items.xml"),), ("Document.Items",), False),
        (
            (SourcePath("AccountingRegisters/Хозрасчетный.xml"),),
            ("AccountingRegister.Хозрасчетный",),
            True,
        ),
        ((SourcePath("Unknowns/Items.xml"),), ("Unknown.Items",), False),
        (
            (SourcePath("Catalogs/Items.xml"), SourcePath("Documents/Items.xml")),
            ("Catalog.Items", "Document.Items"),
            True,
        ),
    ),
)
def test_parent_confirmation_matches_metadata_type_and_name(
    paths: tuple[SourcePath, ...],
    objects: tuple[str, ...],
    expected: bool,
) -> None:
    assert _confirm_parent_object_load(paths, objects) is expected
