from __future__ import annotations

from integrations.runtime_tools import _load_paths_with_parent_confirmation
from tools.onec import ConfigurationTarget, OperationScope, ResourceRef, SourcePath


MODULE = SourcePath("CommonModules/Calculation/Ext/Module.bsl")
ROOT = SourcePath("CommonModules/Calculation.xml")


def test_top_level_metadata_load_adds_canonical_parent_confirmation_path() -> None:
    scope = OperationScope.partial(
        (ResourceRef.from_target(ConfigurationTarget("CommonModule", "Calculation")),)
    )

    paths = _load_paths_with_parent_confirmation((MODULE,), scope)

    assert paths == (ROOT, MODULE)
    assert scope.resources == (
        ResourceRef.from_target(ConfigurationTarget("CommonModule", "Calculation")),
    )


def test_explicit_parent_confirmation_path_is_not_duplicated() -> None:
    scope = OperationScope.partial(
        (ResourceRef.from_target(ConfigurationTarget("CommonModule", "Calculation")),)
    )

    paths = _load_paths_with_parent_confirmation((ROOT, MODULE), scope)

    assert paths == (ROOT, MODULE)


def test_child_metadata_scope_is_not_promoted_to_parent_confirmation() -> None:
    scope = OperationScope.partial(
        (
            ResourceRef.from_target(
                ConfigurationTarget("Catalog", "Items", ("Form", "ItemForm"))
            ),
        )
    )

    paths = _load_paths_with_parent_confirmation((MODULE,), scope)

    assert paths == (MODULE,)


def test_non_metadata_scope_is_not_promoted_to_parent_confirmation() -> None:
    scope = OperationScope.partial((ResourceRef.from_source_path(MODULE),))

    paths = _load_paths_with_parent_confirmation((MODULE,), scope)

    assert paths == (MODULE,)
