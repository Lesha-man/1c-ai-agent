from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent.discovery import DiscoveryBudget, DiscoveryEngine, DiscoveryRequest
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools, materialize_onec_mcp
from tools.onec import CapabilityName, MutationEffect, OperationControls

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"


@pytest.mark.integration
@pytest.mark.onec
@pytest.mark.asyncio
async def test_discovery_uses_mapped_mcp_on_repository_fixture(tmp_path: Path) -> None:
    run_root = tmp_path / "discovery-mcp"
    upstream = run_root / "vendor" / "1C_mcp"
    workspace = run_root / "workspace"
    evidence = run_root / "evidence"
    workspace.mkdir(parents=True)
    evidence.mkdir()
    materialize_onec_mcp(upstream)

    tools = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=upstream,
            python_executable=Path(sys.executable).resolve(),
            source_root=FIXTURE,
            workspace_root=workspace,
            evidence_root=evidence,
        )
    )
    controls = OperationControls(timeout_seconds=90.0)
    try:
        manifest = await tools.probe_capabilities(controls)
        search = manifest.require(CapabilityName.SEARCH_CODE)
        read = manifest.require(CapabilityName.READ_TEXT)
        assert search.mutation_effect is MutationEffect.READ_ONLY
        assert read.mutation_effect is MutationEffect.READ_ONLY
        for name in (CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES):
            item = manifest.get(name)
            assert item is not None and not item.available

        engine = DiscoveryEngine(
            tools,
            source_revision=os.environ.get("GITHUB_SHA", "repository-fixture"),
            source_origin="fixtures/onec/TestConfiguration",
        )
        bundle = await engine.discover(
            DiscoveryRequest(
                "Find the fixture module that returns the baseline value",
                ("baseline",),
                budget=DiscoveryBudget(max_candidates=4, max_dependency_depth=0),
            ),
            controls,
        )
    finally:
        await tools.close()

    relevant = "CommonModules/М/Ext/Module.bsl"
    unrelated = "CommonModules/Второй/Ext/Module.bsl"
    assert any(item.source_path.value == relevant for item in bundle.candidates)
    assert any(item.provenance.path == relevant for item in bundle.snippets)
    assert all(item.provenance.sha256 for item in bundle.snippets)
    assert all(item.source_path.value != unrelated for item in bundle.candidates)
    assert all(item.provenance.path != unrelated for item in bundle.snippets)
    assert bundle.unresolved_questions == ()
