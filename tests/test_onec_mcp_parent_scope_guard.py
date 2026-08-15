from __future__ import annotations

from pathlib import Path

from integrations.onec_mcp.hardening_paths import load_paths_reason
from tools.onec import ConfigurationTarget, OperationScope, ResourceRef, SourcePath


def _scope(object_type: str, name: str) -> OperationScope:
    return OperationScope.partial(
        (ResourceRef.from_target(ConfigurationTarget(object_type, name)),)
    )


def test_public_mcp_load_guard_rejects_same_name_from_wrong_metadata_type(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    wrong = workspace / "Documents" / "Items.xml"
    wrong.parent.mkdir(parents=True)
    wrong.write_text("<fixture />", encoding="utf-8")

    reason = load_paths_reason(
        workspace,
        (SourcePath("Documents/Items.xml"),),
        _scope("Catalog", "Items"),
    )

    assert reason == "every requested load path must correspond to a scoped metadata object"


def test_public_mcp_load_guard_accepts_matching_type_and_name(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    correct = workspace / "Catalogs" / "Items.xml"
    correct.parent.mkdir(parents=True)
    correct.write_text("<fixture />", encoding="utf-8")

    assert (
        load_paths_reason(
            workspace,
            (SourcePath("Catalogs/Items.xml"),),
            _scope("Catalog", "Items"),
        )
        is None
    )
