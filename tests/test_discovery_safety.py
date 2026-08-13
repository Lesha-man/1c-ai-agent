from __future__ import annotations

import hashlib
from typing import cast

import pytest

from agent.discovery import (
    DiscoveryBudget,
    DiscoveryEngine,
    DiscoveryExternalContext,
    DiscoveryProvenance,
    DiscoveryRequest,
    DiscoverySourceKind,
)
from tools.onec import (
    CapabilityName,
    FailureKind,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


class SafetyTools:
    def __init__(
        self,
        searches: dict[str, tuple[SearchMatch, ...]],
        files: dict[str, str],
    ) -> None:
        self.searches = searches
        self.files = files

    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del controls
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=self.searches.get(query, ()),
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]:
        del controls
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        if path.value not in self.files:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.FAILED,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.INVALID_INPUT,
                    "source is unavailable",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        content = self.files[path.value]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            scope,
            value=TextSnapshot(path, content, digest),
        )

    def __getattr__(self, name: str) -> object:
        mutating = {"write_text", "dump_objects", "load_changes", "update_database", "run_test"}
        if name in mutating:
            raise AssertionError(f"discovery must not access mutating capability: {name}")
        raise AttributeError(name)


def _engine(tools: SafetyTools) -> DiscoveryEngine:
    return DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="0123456789abcdef",
        source_origin="fixture-repository",
    )


@pytest.mark.asyncio
async def test_main_extension_ambiguity_remains_explicit() -> None:
    main = SourcePath("CommonModules/Shared/Ext/Module.bsl")
    extension = SourcePath("Extensions/Vendor/CommonModules/Shared/Ext/Module.bsl")
    tools = SafetyTools(
        {
            "Shared": (
                SearchMatch(main, "Shared", 1),
                SearchMatch(extension, "Shared", 1),
            )
        },
        {main.value: "", extension.value: ""},
    )
    bundle = await _engine(tools).discover(DiscoveryRequest("Find Shared", ("Shared",)))
    assert len(bundle.candidates) == 2
    assert all(item.ambiguous for item in bundle.candidates)
    assert any("multiple plausible resources" in item for item in bundle.unresolved_questions)


@pytest.mark.asyncio
async def test_missing_source_is_unresolved_not_guessed() -> None:
    path = SourcePath("Documents/Missing/Ext/ObjectModule.bsl")
    tools = SafetyTools({"Missing": (SearchMatch(path, "Missing", 1),)}, {})
    bundle = await _engine(tools).discover(DiscoveryRequest("Find missing", ("Missing",)))
    assert bundle.candidates[0].source_path == path
    assert bundle.snippets == ()
    assert bundle.failures[0].kind is FailureKind.INVALID_INPUT
    assert any("read failed" in item for item in bundle.unresolved_questions)


@pytest.mark.asyncio
async def test_context_budget_is_hard_and_task_metadata_is_preserved() -> None:
    path = SourcePath("CommonModules/Large/Ext/Module.bsl")
    tools = SafetyTools(
        {"Large": (SearchMatch(path, "Large", 1),)},
        {path.value: "X" * 4096},
    )
    budget = DiscoveryBudget(
        max_snippet_bytes=32,
        max_context_bytes=32,
        max_context_tokens=8,
        max_dependency_depth=0,
    )
    bundle = await _engine(tools).discover(
        DiscoveryRequest("Keep this complete task goal", ("Large",), budget=budget)
    )
    assert bundle.task_goal == "Keep this complete task goal"
    assert bundle.search_terms == ("Large",)
    assert bundle.context_bytes <= 32
    assert bundle.estimated_context_tokens <= 8
    assert bundle.truncated and bundle.snippets[0].truncated


def test_external_context_requires_pinned_provenance_and_dedupes() -> None:
    provenance = DiscoveryProvenance(
        "cc-1c-skills",
        "deadbeef",
        "skills/search/SKILL.md",
        sha256="a" * 64,
    )
    skill = DiscoveryExternalContext(
        "search-skill",
        DiscoverySourceKind.SKILL,
        "bounded skill guidance",
        provenance,
        "selected for source discovery",
    )
    request = DiscoveryRequest("goal", ("term",), (skill, skill))
    assert request.external_context == (skill,)
    with pytest.raises(ValueError, match="pinned sha256"):
        DiscoveryExternalContext(
            "help",
            DiscoverySourceKind.PLATFORM_HELP,
            "text",
            DiscoveryProvenance("platform", "rev", "topic"),
            "reason",
        )
