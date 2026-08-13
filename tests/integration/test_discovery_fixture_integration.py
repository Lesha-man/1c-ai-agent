from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import cast

import pytest

from agent.discovery import DiscoveryBudget, DiscoveryEngine, DiscoveryRequest
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


class FixtureSourceTools:
    """Read-only semantic test double over the repository's real 1C fixture dump."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self.read_paths: list[str] = []

    async def search_code(
        self,
        query: str,
        controls: object = None,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        matches: list[SearchMatch] = []
        folded = query.casefold()
        for path in sorted(self._root.rglob("*")):
            if path.suffix.lower() not in {".bsl", ".xml"}:
                continue
            content = path.read_text(encoding="utf-8-sig")
            relative = SourcePath(path.relative_to(self._root).as_posix())
            for number, line in enumerate(content.splitlines(), start=1):
                if folded in line.casefold():
                    matches.append(SearchMatch(relative, line.strip(), number))
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=tuple(matches),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: object = None,
    ) -> OperationResult[TextSnapshot]:
        del controls
        self.read_paths.append(path.value)
        content = (self._root / path.value).read_text(encoding="utf-8-sig")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, digest),
        )


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_discovery_targets_relevant_real_fixture_module() -> None:
    tools = FixtureSourceTools(FIXTURE)
    engine = DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision=os.environ.get("GITHUB_SHA", "repository-fixture"),
        source_origin="fixtures/onec/TestConfiguration",
    )

    bundle = await engine.discover(
        DiscoveryRequest(
            "Find the fixture module that returns the baseline value",
            ("baseline",),
            budget=DiscoveryBudget(max_candidates=4, max_dependency_depth=0),
        )
    )

    relevant = "CommonModules/М/Ext/Module.bsl"
    unrelated = "CommonModules/Второй/Ext/Module.bsl"
    assert any(item.source_path.value == relevant for item in bundle.candidates)
    assert any(item.provenance.path == relevant for item in bundle.snippets)
    assert unrelated not in tools.read_paths
    assert all(item.provenance.sha256 for item in bundle.snippets)
