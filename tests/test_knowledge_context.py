from __future__ import annotations

import json

import pytest

from agent.knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeStage,
    content_sha256,
    select_knowledge,
)


def _evidence(
    evidence_id: str,
    text: str,
    *,
    kind: KnowledgeKind = KnowledgeKind.OFFICIAL_STANDARD,
    score: int = 100,
    required: bool = False,
    source: str = "https://its.1c.ru/db/v8std/content/1",
) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        evidence_id=evidence_id,
        kind=kind,
        reason="relevant to the current semantic change",
        source=source,
        title="Standard",
        section="Section",
        content_sha256=content_sha256(text),
        text=text,
        score=score,
        required=required,
    )


def test_selection_is_deterministic_and_provider_agnostic() -> None:
    candidates = (
        _evidence("std-low", "low", score=10),
        _evidence(
            "project-high",
            "high",
            kind=KnowledgeKind.PROJECT_REFERENCE,
            score=90,
            source="CommonModules/Checks/Ext/Module.bsl",
        ),
        _evidence("std-high", "normative", score=90),
    )
    budget = KnowledgeBudget(
        max_chars=4096,
        max_estimated_tokens=1024,
        max_items=3,
        max_item_chars=4096,
    )

    forward = select_knowledge(
        candidates,
        stage=KnowledgeStage.AUTHORING,
        budget=budget,
    )
    reverse = select_knowledge(
        tuple(reversed(candidates)),
        stage=KnowledgeStage.AUTHORING,
        budget=budget,
    )

    assert tuple(item.evidence_id for item in forward.evidence) == (
        "std-high",
        "project-high",
        "std-low",
    )
    assert forward == reverse


def test_same_content_is_deduplicated_and_required_candidate_wins() -> None:
    text = "same official guidance"
    optional = _evidence("optional", text, score=100)
    required = _evidence("required", text, score=1, required=True)

    result = select_knowledge(
        (optional, required),
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
    )

    assert tuple(item.evidence_id for item in result.evidence) == ("required",)
    assert result.deduplicated_count == 1
    assert result.required_omitted == ()
    assert result.truncated


def test_required_omission_is_explicit_when_hard_budget_cannot_fit_metadata() -> None:
    item = _evidence("required", "x", required=True)
    budget = KnowledgeBudget(
        max_chars=64,
        max_estimated_tokens=16,
        max_items=1,
        max_item_chars=64,
    )

    result = select_knowledge(
        (item,),
        stage=KnowledgeStage.REVIEW,
        budget=budget,
    )

    assert result.evidence == ()
    assert result.required_omitted == ("required",)
    assert result.omitted_count == 1
    assert result.truncated


def test_long_item_is_bounded_without_changing_full_content_identity() -> None:
    text = "А" * 8000
    item = _evidence("std-long", text)
    budget = KnowledgeBudget(
        max_chars=1200,
        max_estimated_tokens=300,
        max_items=2,
        max_item_chars=1200,
    )

    result = select_knowledge(
        (item,),
        stage=KnowledgeStage.AUTHORING,
        budget=budget,
    )

    assert len(result.evidence) == 1
    selected = result.evidence[0]
    assert selected.truncated
    assert selected.content_sha256 == content_sha256(text)
    assert selected.text != text
    assert result.total_chars <= budget.max_chars
    assert result.estimated_tokens <= budget.max_estimated_tokens
    assert result.truncated


def test_already_visible_evidence_does_not_consume_shared_budget() -> None:
    visible = _evidence("visible", "already in request", score=100)
    new = _evidence("new", "new evidence", score=50)

    result = select_knowledge(
        (visible, new),
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
        already_visible_evidence_ids=frozenset({"visible"}),
    )

    assert tuple(item.evidence_id for item in result.evidence) == ("new",)
    assert result.omitted_count == 1


def test_context_payload_preserves_authority_and_provenance_fields() -> None:
    item = _evidence(
        "docs-1",
        "exact platform semantics",
        kind=KnowledgeKind.OFFICIAL_DOCUMENTATION,
        source="https://its.1c.ru/db/metod8dev/content/1",
    )

    payload = json.loads(item.context_content)

    assert payload["kind"] == "official-1c-documentation"
    assert payload["source"] == item.source
    assert payload["content_sha256"] == item.content_sha256
    assert payload["reason"] == item.reason
    assert payload["text"] == item.text


def test_same_evidence_id_cannot_silently_change_content() -> None:
    first = _evidence("same-id", "first")
    second = _evidence("same-id", "second")

    with pytest.raises(ValueError, match="different content"):
        select_knowledge(
            (first, second),
            stage=KnowledgeStage.REPAIR,
            budget=KnowledgeBudget(),
        )


def test_weak_same_area_evidence_can_be_omitted_when_stronger_hit_exists() -> None:
    strong = _evidence("strong", "strong guidance", score=100_000)
    weak = KnowledgeEvidence(
        evidence_id="weak",
        kind=strong.kind,
        reason=strong.reason,
        source="https://its.1c.ru/db/v8std/content/2",
        title=strong.title,
        section=strong.section,
        content_sha256=content_sha256("weak guidance"),
        text="weak guidance",
        score=80_000,
    )

    result = select_knowledge(
        (weak, strong),
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
    )

    assert tuple(item.evidence_id for item in result.evidence) == ("strong",)
    assert result.omitted_count == 1
    assert result.truncated


def test_weaker_distinct_area_is_kept_when_budget_allows() -> None:
    strong = _evidence("strong", "strong guidance", score=100_000)
    distinct = KnowledgeEvidence(
        evidence_id="distinct",
        kind=strong.kind,
        reason=strong.reason,
        source="https://its.1c.ru/db/v8std/content/3",
        title="Different standard",
        section="Different concern",
        content_sha256=content_sha256("distinct guidance"),
        text="distinct guidance",
        score=70_000,
    )

    result = select_knowledge(
        (strong, distinct),
        stage=KnowledgeStage.PLANNING,
        budget=KnowledgeBudget(),
    )

    assert tuple(item.evidence_id for item in result.evidence) == ("strong", "distinct")


def test_same_text_from_different_authority_kinds_is_not_deduplicated() -> None:
    text = "same wording with different authority"
    standard = _evidence(
        "std-authority",
        text,
        kind=KnowledgeKind.OFFICIAL_STANDARD,
        source="https://its.1c.ru/db/v8std/content/996/hdoc",
    )
    documentation = _evidence(
        "docs-authority",
        text,
        kind=KnowledgeKind.OFFICIAL_DOCUMENTATION,
        source="https://1c-dn.com/library/example/",
    )

    result = select_knowledge(
        (standard, documentation),
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(),
    )

    assert {item.kind for item in result.evidence} == {
        KnowledgeKind.OFFICIAL_STANDARD,
        KnowledgeKind.OFFICIAL_DOCUMENTATION,
    }
    assert result.deduplicated_count == 0


def test_distinct_required_identities_survive_same_content_deduplication() -> None:
    text = "same compact dependency wording"
    first = _evidence(
        "required-a",
        text,
        kind=KnowledgeKind.UPSTREAM_SUMMARY,
        required=True,
        source="upstream-work-unit:unit-a",
    )
    second = _evidence(
        "required-b",
        text,
        kind=KnowledgeKind.UPSTREAM_SUMMARY,
        required=True,
        source="upstream-work-unit:unit-b",
    )

    result = select_knowledge(
        (first, second),
        stage=KnowledgeStage.REPAIR,
        budget=KnowledgeBudget(),
    )

    assert {item.evidence_id for item in result.evidence} == {
        "required-a",
        "required-b",
    }
    assert result.required_omitted == ()
    assert result.deduplicated_count == 0


def test_same_evidence_id_cannot_change_authority_with_same_content() -> None:
    text = "same text"
    standard = _evidence(
        "shared-id",
        text,
        kind=KnowledgeKind.OFFICIAL_STANDARD,
        source="https://its.1c.ru/db/v8std/content/997/hdoc",
    )
    documentation = _evidence(
        "shared-id",
        text,
        kind=KnowledgeKind.OFFICIAL_DOCUMENTATION,
        source="https://1c-dn.com/library/example/",
    )

    with pytest.raises(ValueError, match="different authority/provenance"):
        select_knowledge(
            (standard, documentation),
            stage=KnowledgeStage.REVIEW,
            budget=KnowledgeBudget(),
        )


def test_required_evidence_is_never_partially_truncated() -> None:
    text = "mandatory dependency fact " * 200
    required = _evidence(
        "required-full-fact",
        text,
        kind=KnowledgeKind.UPSTREAM_SUMMARY,
        required=True,
        source="upstream-work-unit:required",
    )
    budget = KnowledgeBudget(
        max_chars=700,
        max_estimated_tokens=175,
        max_items=2,
        max_item_chars=700,
    )

    result = select_knowledge(
        (required,),
        stage=KnowledgeStage.AUTHORING,
        budget=budget,
    )

    assert result.evidence == ()
    assert result.required_omitted == ("required-full-fact",)
    assert result.truncated


def test_optional_nontruncatable_evidence_is_omitted_instead_of_changing_identity() -> None:
    text = "content-addressed reference " * 200
    item = KnowledgeEvidence(
        evidence_id="style-ref:stable",
        kind=KnowledgeKind.PROJECT_REFERENCE,
        reason="content-addressed project reference",
        source="CommonModules/Checks/Ext/Module.bsl",
        title="project-usage",
        section="lines 10-30",
        content_sha256=content_sha256(text),
        text=text,
        score=100,
        allow_truncation=False,
    )

    result = select_knowledge(
        (item,),
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(
            max_chars=700,
            max_estimated_tokens=175,
            max_items=2,
            max_item_chars=700,
        ),
    )

    assert result.evidence == ()
    assert result.omitted_count == 1
    assert result.truncated
