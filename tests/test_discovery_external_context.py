from __future__ import annotations

from typing import cast

import pytest

from agent.discovery import (
    DiscoveryEngine,
    DiscoveryExternalContext,
    DiscoveryProvenance,
    DiscoveryRequest,
    DiscoverySourceKind,
    resolve_source_resource,
)
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    SearchMatch,
    SourcePath,
)


class EmptyReadTools:
    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=(),
        )

    async def read_text(self, path: SourcePath, controls: OperationControls) -> object:
        raise AssertionError(f"unexpected read for {path} with {controls}")


@pytest.mark.asyncio
async def test_external_skill_and_help_context_are_assembled_with_provenance() -> None:
    skill = DiscoveryExternalContext(
        "metadata-search",
        DiscoverySourceKind.SKILL,
        "Use metadata names before broad source reads.",
        DiscoveryProvenance(
            "cc-1c-skills",
            "fddaca37e7ca1054be980e7438f2f71330540fd3",
            "skills/metadata-search/SKILL.md",
            sha256="a" * 64,
        ),
        "selected for metadata discovery",
    )
    help_item = DiscoveryExternalContext(
        "platform-help-query",
        DiscoverySourceKind.PLATFORM_HELP,
        "Platform help excerpt.",
        DiscoveryProvenance(
            "1C-platform-help",
            "8.3.27.1644",
            "query-language/topic",
            sha256="b" * 64,
        ),
        "relevant platform semantics",
    )
    engine = DiscoveryEngine(
        cast(OneCTools, EmptyReadTools()),
        source_revision="source-revision",
        source_origin="workspace",
    )

    bundle = await engine.discover(
        DiscoveryRequest("Find metadata behavior", ("metadata",), (skill, help_item))
    )

    assert bundle.selected_skill_ids == ("metadata-search",)
    assert {item.kind for item in bundle.snippets} == {
        DiscoverySourceKind.SKILL,
        DiscoverySourceKind.PLATFORM_HELP,
    }
    assert {item.provenance.sha256 for item in bundle.snippets} == {"a" * 64, "b" * 64}
    assert bundle.unresolved_questions == ()


def test_configuration_root_paths_preserve_layer_without_inventing_identifier() -> None:
    assert resolve_source_resource(SourcePath("Configuration.xml")) == ("main", None)
    assert resolve_source_resource(SourcePath("Extensions/Vendor/Configuration.xml")) == (
        "extension:Vendor",
        None,
    )
