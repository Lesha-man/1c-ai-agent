from __future__ import annotations

from agent.knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeLookupMode,
    KnowledgeStage,
    KnowledgeTelemetry,
    content_sha256,
    select_knowledge,
)


def _item(evidence_id: str, kind: KnowledgeKind, text: str) -> KnowledgeEvidence:
    return KnowledgeEvidence(
        evidence_id=evidence_id,
        kind=kind,
        reason="telemetry fixture",
        source=f"fixture:{kind.value}",
        title=kind.value,
        section="fixture",
        content_sha256=content_sha256(text),
        text=text,
        score=100,
        work_unit_id="unit-1",
    )


def test_knowledge_telemetry_is_bounded_and_contains_no_raw_snippets() -> None:
    telemetry = KnowledgeTelemetry()
    selection = select_knowledge(
        (
            _item("std-1", KnowledgeKind.OFFICIAL_STANDARD, "secret standards text"),
            _item("project-1", KnowledgeKind.PROJECT_REFERENCE, "private source text"),
        ),
        stage=KnowledgeStage.AUTHORING,
        budget=KnowledgeBudget(),
    )

    telemetry.record_selection(
        stage=KnowledgeStage.AUTHORING,
        lookup_mode=KnowledgeLookupMode.AUTOMATIC,
        outcome="succeeded",
        searched={
            KnowledgeKind.OFFICIAL_STANDARD: 3,
            KnowledgeKind.PROJECT_REFERENCE: 5,
        },
        selection=selection,
        cache_hit=True,
        work_unit_id="unit-1",
    )
    telemetry.record_citations(("std-1", "discovery-source-1"))
    payload = telemetry.report_payload()

    assert payload["schema_version"] == 1
    assert payload["events"] == 1
    assert payload["work_units"] == 1
    assert payload["selected_evidence_ids"] == ["std-1", "project-1"]
    assert payload["cited_evidence_ids"] == ["std-1"]
    stages = payload["stages"]
    assert isinstance(stages, dict)
    authoring = stages["authoring"]
    assert isinstance(authoring, dict)
    assert authoring["automatic_lookups"] == 1
    assert authoring["cache_hits"] == 1
    kinds = payload["kinds"]
    assert isinstance(kinds, dict)
    standards = kinds["official-1c-standard"]
    references = kinds["project-local-bsl-reference"]
    assert isinstance(standards, dict)
    assert isinstance(references, dict)
    assert standards["searched"] == 3
    assert references["selected"] == 1
    serialized = repr(payload)
    assert "secret standards text" not in serialized
    assert "private source text" not in serialized


def test_model_requested_lookup_and_required_omission_are_distinct_metrics() -> None:
    telemetry = KnowledgeTelemetry()
    required = KnowledgeEvidence(
        evidence_id="required-dependency",
        kind=KnowledgeKind.UPSTREAM_SUMMARY,
        reason="mandatory dependency",
        source="upstream:unit-a",
        title="unit-a",
        section="summary",
        content_sha256=content_sha256("dependency summary"),
        text="dependency summary",
        score=1_000_000,
        required=True,
        work_unit_id="unit-b",
    )
    selection = select_knowledge(
        (required,),
        stage=KnowledgeStage.REPAIR,
        budget=KnowledgeBudget(
            max_chars=128,
            max_estimated_tokens=32,
            max_items=1,
            max_item_chars=128,
        ),
    )

    telemetry.record_selection(
        stage=KnowledgeStage.REPAIR,
        lookup_mode=KnowledgeLookupMode.MODEL_REQUESTED,
        outcome="budget-exhausted",
        searched={KnowledgeKind.UPSTREAM_SUMMARY: 1},
        selection=selection,
        work_unit_id="unit-b",
    )
    payload = telemetry.report_payload()

    stages = payload["stages"]
    assert isinstance(stages, dict)
    repair = stages["repair"]
    assert isinstance(repair, dict)
    assert repair["model_requested_lookups"] == 1
    assert repair["required_omission_events"] == 1
