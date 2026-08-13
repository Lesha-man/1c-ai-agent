from __future__ import annotations

import hashlib
from typing import cast

import pytest

from agent.discovery import DiscoveryBudget, DiscoveryEngine, DiscoveryRequest
from agent.discovery.ambiguity import ambiguity_questions, final_candidates
from agent.discovery.candidate import CandidateAccumulator, accumulate_search_hit, rank
from agent.discovery.context import source_windows
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


class ReviewTools:
    def __init__(
        self,
        searches: dict[str, tuple[SearchMatch, ...]],
        files: dict[str, str],
    ) -> None:
        self.searches = searches
        self.files = files
        self.read_calls: list[str] = []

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
        self.read_calls.append(path.value)
        content = self.files[path.value]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, digest),
        )


def _engine(tools: ReviewTools) -> DiscoveryEngine:
    return DiscoveryEngine(
        cast(OneCTools, tools),
        source_revision="review-fix",
        source_origin="fixture",
    )


def test_repeated_hits_do_not_multiply_one_term_score() -> None:
    incidental = SourcePath("CommonModules/Noise/Ext/Module.bsl")
    exact = SourcePath("Catalogs/Needle.xml")
    accumulators: dict[str, CandidateAccumulator] = {}

    for line in range(1, 5):
        accumulate_search_hit(
            accumulators,
            "Needle",
            SearchMatch(incidental, "Needle appears here", line),
        )
    accumulate_search_hit(
        accumulators,
        "Needle",
        SearchMatch(exact, "Needle", 1),
    )

    assert accumulators[incidental.value].score == 14
    assert rank(accumulators.values())[0].source_path == exact


def test_ambiguity_is_scoped_to_competing_terms() -> None:
    catalog = CandidateAccumulator(
        SourcePath("Catalogs/Customer.xml"),
        "main",
        ConfigurationTarget("Catalog", "Customer"),
        matched_terms={"customer catalog"},
    )
    document = CandidateAccumulator(
        SourcePath("Documents/Customer.xml"),
        "main",
        ConfigurationTarget("Document", "Customer"),
        matched_terms={"customer document"},
    )

    candidates = final_candidates([catalog, document])

    assert not any(item.ambiguous for item in candidates)
    assert ambiguity_questions(candidates) == ()


def test_same_term_still_marks_distinct_roots_ambiguous() -> None:
    catalog = CandidateAccumulator(
        SourcePath("Catalogs/Customer.xml"),
        "main",
        ConfigurationTarget("Catalog", "Customer"),
        matched_terms={"customer"},
    )
    document = CandidateAccumulator(
        SourcePath("Documents/Customer.xml"),
        "main",
        ConfigurationTarget("Document", "Customer"),
        matched_terms={"customer"},
    )

    candidates = final_candidates([catalog, document])

    assert all(item.ambiguous for item in candidates)
    assert len(ambiguity_questions(candidates)) == 1


def test_distant_hits_create_separate_context_windows() -> None:
    content = "\n".join(f"line {number}" for number in range(1, 31))

    windows = source_windows(content, {2, 29}, 1)

    assert len(windows) == 2
    assert windows[0][1:] == (1, 3)
    assert windows[1][1:] == (28, 30)
    assert "line 2" in windows[0][0]
    assert "line 29" in windows[1][0]


@pytest.mark.asyncio
async def test_dependency_snippet_is_centered_on_referenced_member() -> None:
    document = SourcePath("Documents/Sale/Ext/ObjectModule.bsl")
    metadata = SourcePath("CommonModules/SharedChecks.xml")
    dependency = SourcePath("CommonModules/SharedChecks/Ext/Module.bsl")
    dependency_content = "\n".join(
        ["// header"] * 12
        + [
            "Процедура Validate() Экспорт",
            "Возврат;",
            "КонецПроцедуры",
        ]
    )
    tools = ReviewTools(
        {
            "sale validation": (
                SearchMatch(document, "SharedChecks.Validate();", 1),
            ),
            "SharedChecks": (SearchMatch(metadata, "SharedChecks", 1),),
        },
        {
            document.value: "SharedChecks.Validate();\n",
            dependency.value: dependency_content,
        },
    )

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            "Trace validation",
            ("sale validation",),
            budget=DiscoveryBudget(context_lines=1),
        )
    )

    dependency_snippets = [
        item
        for item in bundle.snippets
        if item.source_path is not None and item.source_path.value == dependency.value
    ]
    assert dependency_snippets
    assert "Процедура Validate" in dependency_snippets[0].text
    assert dependency_snippets[0].provenance.line_start is not None
    assert dependency_snippets[0].provenance.line_start > 1


@pytest.mark.asyncio
async def test_unused_dependency_reserve_is_backfilled_with_direct_candidates() -> None:
    paths = tuple(SourcePath(f"Catalogs/C{index}.xml") for index in range(4))
    tools = ReviewTools(
        {
            "customer": tuple(
                SearchMatch(path, "customer", 1)
                for path in paths
            )
        },
        {path.value: "<Catalog/>\n" for path in paths},
    )

    bundle = await _engine(tools).discover(
        DiscoveryRequest(
            "Find customer metadata",
            ("customer",),
            budget=DiscoveryBudget(max_candidates=4),
        )
    )

    assert len(bundle.candidates) == 4
    assert set(tools.read_calls) == {path.value for path in paths}
    assert "candidate-budget" not in bundle.truncation_reasons
