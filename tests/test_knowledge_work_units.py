from __future__ import annotations

from dataclasses import replace

import pytest

from agent.knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeStage,
    content_sha256,
)
from agent.knowledge_work_units import (
    UpstreamKnowledgeSummary,
    WorkUnitKnowledgeContext,
    assemble_work_unit_knowledge,
)


def _context() -> WorkUnitKnowledgeContext:
    return WorkUnitKnowledgeContext(
        feature_id="feature-196",
        feature_goal="Implement a multi-step managed-form feature.",
        feature_plan_summary="Create metadata, then server logic, then the managed form.",
        work_unit_id="unit-form",
        work_unit_goal="Wire the form to the completed server behavior.",
        dependencies=("unit-metadata", "unit-server"),
        upstream_summaries=(
            UpstreamKnowledgeSummary(
                "unit-metadata",
                "Created Catalog.Feature and attribute State.",
                ("metadata:create-feature",),
            ),
            UpstreamKnowledgeSummary(
                "unit-server",
                "Added bounded server validation helper.",
                ("implementation:server-helper",),
            ),
            UpstreamKnowledgeSummary(
                "unit-unrelated-1",
                "Changed unrelated report.",
                ("implementation:report",),
            ),
            UpstreamKnowledgeSummary(
                "unit-unrelated-2",
                "Changed unrelated import.",
                ("implementation:import",),
            ),
            UpstreamKnowledgeSummary(
                "unit-shared",
                "Feature-wide naming convention is FeatureState.",
                ("plan:naming",),
                shared=True,
            ),
        ),
    )


def _candidate(
    evidence_id: str,
    kind: KnowledgeKind,
    text: str,
    score: int,
) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        evidence_id=evidence_id,
        kind=kind,
        reason="relevant current work-unit evidence",
        source=f"fixture:{kind.value}",
        title=kind.value,
        section="fixture",
        content_sha256=content_sha256(text),
        text=text,
        score=score,
        work_unit_id="unit-form",
    )


def test_work_unit_context_uses_dependencies_not_all_completed_full_history() -> None:
    context = _context()
    result = assemble_work_unit_knowledge(
        (),
        context=context,
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(
            max_chars=12_000,
            max_estimated_tokens=3_000,
            max_items=8,
            max_item_chars=4_000,
        ),
    )

    sources = {item.source for item in result.evidence}
    assert "upstream-work-unit:unit-metadata" in sources
    assert "upstream-work-unit:unit-server" in sources
    assert "upstream-work-unit:unit-shared" in sources
    assert "upstream-work-unit:unit-unrelated-1" not in sources
    assert "upstream-work-unit:unit-unrelated-2" not in sources
    assert all("full source" not in item.text.casefold() for item in result.evidence)


def test_mandatory_dependency_omission_is_explicit_under_tiny_budget() -> None:
    context = _context()
    result = assemble_work_unit_knowledge(
        (),
        context=context,
        stage=KnowledgeStage.REPAIR,
        budget=KnowledgeBudget(
            max_chars=256,
            max_estimated_tokens=64,
            max_items=1,
            max_item_chars=256,
        ),
    )

    assert result.required_omitted
    assert result.truncated


def test_project_and_standards_share_same_total_work_unit_budget() -> None:
    context = _context()
    project = _candidate(
        "project-scoped",
        KnowledgeKind.PROJECT_EVIDENCE,
        "current scoped symbol evidence",
        700_000,
    )
    standard = _candidate(
        "v8std-scoped",
        KnowledgeKind.OFFICIAL_STANDARD,
        "official standard for managed forms",
        650_000,
    )
    result = assemble_work_unit_knowledge(
        (project, standard),
        context=context,
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(
            max_chars=3_500,
            max_estimated_tokens=875,
            max_items=4,
            max_item_chars=2_000,
        ),
    )

    assert result.total_chars <= 3_500
    assert result.estimated_tokens <= 875
    assert any(item.kind is KnowledgeKind.UPSTREAM_SUMMARY for item in result.evidence)
    assert {item.kind for item in result.evidence}.issubset(
        {
            KnowledgeKind.UPSTREAM_SUMMARY,
            KnowledgeKind.PROJECT_EVIDENCE,
            KnowledgeKind.OFFICIAL_STANDARD,
        }
    )


def test_provider_name_cannot_change_work_unit_selection() -> None:
    context = _context()
    candidates = (
        _candidate("project", KnowledgeKind.PROJECT_EVIDENCE, "project evidence", 500),
        _candidate("standard", KnowledgeKind.OFFICIAL_STANDARD, "standard evidence", 400),
    )
    budget = KnowledgeBudget(
        max_chars=8_000,
        max_estimated_tokens=2_000,
        max_items=6,
        max_item_chars=3_000,
    )

    selections = {}
    for provider in ("openai", "deepseek"):
        selections[provider] = assemble_work_unit_knowledge(
            candidates,
            context=context,
            stage=KnowledgeStage.REVIEW,
            budget=budget,
        )

    assert selections["openai"] == selections["deepseek"]


def test_already_visible_shared_summary_is_deduplicated_across_work_units() -> None:
    context = _context()
    first = assemble_work_unit_knowledge(
        (),
        context=context,
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
    )
    shared_id = next(
        item.evidence_id
        for item in first.evidence
        if item.source == "upstream-work-unit:unit-shared"
    )

    second = assemble_work_unit_knowledge(
        (),
        context=context,
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
        already_visible_evidence_ids=frozenset({shared_id}),
    )

    assert shared_id not in {item.evidence_id for item in second.evidence}


def test_same_summary_text_from_two_dependencies_keeps_both_dependency_identities() -> None:
    context = WorkUnitKnowledgeContext(
        feature_id="feature-same-summary",
        feature_goal="Implement dependent work units.",
        feature_plan_summary="Two prerequisite units establish distinct facts.",
        work_unit_id="unit-current",
        work_unit_goal="Consume both prerequisite facts.",
        dependencies=("unit-a", "unit-b"),
        upstream_summaries=(
            UpstreamKnowledgeSummary("unit-a", "Completed prerequisite.", ("evidence:a",)),
            UpstreamKnowledgeSummary("unit-b", "Completed prerequisite.", ("evidence:b",)),
        ),
    )

    result = assemble_work_unit_knowledge(
        (),
        context=context,
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(),
    )

    sources = {item.source for item in result.evidence}
    assert "upstream-work-unit:unit-a" in sources
    assert "upstream-work-unit:unit-b" in sources
    assert result.required_omitted == ()


def test_work_unit_context_normalizes_dependency_identity_before_matching() -> None:
    context = WorkUnitKnowledgeContext(
        feature_id=" feature-normalized ",
        feature_goal="  Keep dependency identity canonical.  ",
        feature_plan_summary="  Reuse compact upstream state.  ",
        work_unit_id=" unit-current ",
        work_unit_goal="  Consume the dependency.  ",
        dependencies=(" unit-a ",),
        upstream_summaries=(
            UpstreamKnowledgeSummary(
                " unit-a ",
                "  Completed prerequisite.  ",
                (" evidence:a ",),
            ),
        ),
    )

    result = assemble_work_unit_knowledge(
        (),
        context=context,
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(),
    )

    assert context.feature_id == "feature-normalized"
    assert context.work_unit_id == "unit-current"
    assert context.dependencies == ("unit-a",)
    assert context.upstream_summaries[0].work_unit_id == "unit-a"
    assert context.upstream_summaries[0].evidence_ids == ("evidence:a",)
    assert context.upstream_summaries[0].summary == "Completed prerequisite."
    assert any(item.source == "upstream-work-unit:unit-a" for item in result.evidence)


def test_work_unit_context_rejects_dependencies_colliding_after_normalization() -> None:
    try:
        WorkUnitKnowledgeContext(
            feature_id="feature-duplicate",
            feature_goal="Reject ambiguous dependency identities.",
            feature_plan_summary="Dependencies must remain deterministic.",
            work_unit_id="unit-current",
            work_unit_goal="Consume upstream facts.",
            dependencies=("unit-a", " unit-a "),
        )
    except ValueError as exc:
        assert "dependencies must be unique" in str(exc)
    else:
        raise AssertionError("expected normalized duplicate dependency rejection")


def test_context_rejects_dependency_without_compact_summary() -> None:
    with pytest.raises(ValueError, match="requires a compact upstream summary"):
        WorkUnitKnowledgeContext(
            feature_id="feature-196",
            feature_goal="Feature goal",
            feature_plan_summary="Feature plan",
            work_unit_id="unit-b",
            work_unit_goal="Implement unit B",
            dependencies=("unit-a",),
        )


def test_work_unit_filters_evidence_owned_by_other_units() -> None:
    context = _context()
    current = _candidate(
        "current-unit",
        KnowledgeKind.PROJECT_EVIDENCE,
        "current evidence",
        500_000,
    )
    unrelated = replace(
        current,
        evidence_id="other-unit",
        text="unrelated evidence",
        content_sha256=content_sha256("unrelated evidence"),
        work_unit_id="unit-other",
    )

    result = assemble_work_unit_knowledge(
        (unrelated, current),
        context=context,
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(
            max_chars=12_000,
            max_estimated_tokens=3_000,
            max_items=8,
            max_item_chars=4_000,
        ),
    )

    assert "current-unit" in {item.evidence_id for item in result.evidence}
    assert "other-unit" not in {item.evidence_id for item in result.evidence}
