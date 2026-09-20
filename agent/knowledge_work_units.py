from __future__ import annotations

import json
from dataclasses import dataclass

from .knowledge_context import (
    KnowledgeBudget,
    KnowledgeEvidence,
    KnowledgeKind,
    KnowledgeSelection,
    KnowledgeStage,
    content_sha256,
    select_knowledge,
)

_MAX_ID_CHARS = 256
_MAX_GOAL_CHARS = 8192
_MAX_SUMMARY_CHARS = 4096
_MAX_EVIDENCE_IDS = 32


@dataclass(frozen=True, slots=True)
class UpstreamKnowledgeSummary:
    work_unit_id: str
    summary: str
    evidence_ids: tuple[str, ...] = ()
    shared: bool = False

    def __post_init__(self) -> None:
        work_unit_id = _require_id(self.work_unit_id, "upstream work_unit_id")
        summary = _require_text(self.summary, "upstream summary", _MAX_SUMMARY_CHARS)
        if not isinstance(self.evidence_ids, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.evidence_ids
        ):
            raise TypeError("upstream evidence_ids must be a tuple of non-empty strings")
        evidence_ids = tuple(item.strip() for item in self.evidence_ids)
        if len(evidence_ids) > _MAX_EVIDENCE_IDS:
            raise ValueError("upstream evidence_ids exceed the compact summary bound")
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("upstream evidence_ids must be unique")
        if not isinstance(self.shared, bool):
            raise TypeError("upstream shared flag must be boolean")
        object.__setattr__(self, "work_unit_id", work_unit_id)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "evidence_ids", evidence_ids)


@dataclass(frozen=True, slots=True)
class WorkUnitKnowledgeContext:
    feature_id: str
    feature_goal: str
    feature_plan_summary: str
    work_unit_id: str
    work_unit_goal: str
    dependencies: tuple[str, ...] = ()
    upstream_summaries: tuple[UpstreamKnowledgeSummary, ...] = ()

    def __post_init__(self) -> None:
        feature_id = _require_id(self.feature_id, "feature_id")
        work_unit_id = _require_id(self.work_unit_id, "work_unit_id")
        feature_goal = _require_text(self.feature_goal, "feature_goal", _MAX_GOAL_CHARS)
        feature_plan_summary = _require_text(
            self.feature_plan_summary,
            "feature_plan_summary",
            _MAX_SUMMARY_CHARS,
        )
        work_unit_goal = _require_text(self.work_unit_goal, "work_unit_goal", _MAX_GOAL_CHARS)
        if not isinstance(self.dependencies, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.dependencies
        ):
            raise TypeError("work-unit dependencies must be a tuple of non-empty strings")
        dependencies = tuple(
            _require_id(item, "work-unit dependency") for item in self.dependencies
        )
        if len(dependencies) != len(set(dependencies)):
            raise ValueError("work-unit dependencies must be unique")
        if work_unit_id in dependencies:
            raise ValueError("work unit cannot depend on itself")
        if not isinstance(self.upstream_summaries, tuple) or any(
            not isinstance(item, UpstreamKnowledgeSummary) for item in self.upstream_summaries
        ):
            raise TypeError("upstream_summaries must be typed summaries")
        ids = tuple(item.work_unit_id for item in self.upstream_summaries)
        if len(ids) != len(set(ids)):
            raise ValueError("upstream summaries must have unique work_unit_id values")
        missing_dependencies = tuple(item for item in dependencies if item not in set(ids))
        if missing_dependencies:
            raise ValueError(
                "each work-unit dependency requires a compact upstream summary: "
                + ", ".join(missing_dependencies)
            )
        object.__setattr__(self, "feature_id", feature_id)
        object.__setattr__(self, "feature_goal", feature_goal)
        object.__setattr__(self, "feature_plan_summary", feature_plan_summary)
        object.__setattr__(self, "work_unit_id", work_unit_id)
        object.__setattr__(self, "work_unit_goal", work_unit_goal)
        object.__setattr__(self, "dependencies", dependencies)

    def relevant_upstream(self) -> tuple[UpstreamKnowledgeSummary, ...]:
        dependencies = set(self.dependencies)
        return tuple(
            item
            for item in self.upstream_summaries
            if item.work_unit_id in dependencies or item.shared
        )


def assemble_work_unit_knowledge(
    candidates: tuple[KnowledgeEvidence, ...],
    *,
    context: WorkUnitKnowledgeContext,
    stage: KnowledgeStage,
    budget: KnowledgeBudget,
    already_visible_evidence_ids: frozenset[str] = frozenset(),
) -> KnowledgeSelection:
    if not isinstance(context, WorkUnitKnowledgeContext):
        raise TypeError("context must be a WorkUnitKnowledgeContext")
    current_candidates = tuple(
        item
        for item in candidates
        if item.work_unit_id is None or item.work_unit_id == context.work_unit_id
    )
    scoped = (
        *_feature_summary_candidates(context),
        *current_candidates,
        *_upstream_candidates(context),
    )
    return select_knowledge(
        tuple(scoped),
        stage=stage,
        budget=budget,
        already_visible_evidence_ids=already_visible_evidence_ids,
    )


def _feature_summary_candidates(
    context: WorkUnitKnowledgeContext,
) -> tuple[KnowledgeEvidence, ...]:
    payload = json.dumps(
        {
            "feature_id": context.feature_id,
            "feature_goal": context.feature_goal,
            "feature_plan_summary": context.feature_plan_summary,
            "current_work_unit_id": context.work_unit_id,
            "current_work_unit_goal": context.work_unit_goal,
            "dependencies": context.dependencies,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = content_sha256(payload)
    return (
        KnowledgeEvidence(
            evidence_id=f"feature-summary:{context.feature_id}:{digest[:24]}",
            kind=KnowledgeKind.UPSTREAM_SUMMARY,
            reason="compact shared feature/work-unit context",
            source=f"feature:{context.feature_id}",
            title="Shared feature plan summary",
            section=f"work-unit:{context.work_unit_id}",
            content_sha256=digest,
            text=payload,
            score=1_000_000,
            required=True,
            work_unit_id=context.work_unit_id,
        ),
    )


def _upstream_candidates(
    context: WorkUnitKnowledgeContext,
) -> tuple[KnowledgeEvidence, ...]:
    dependencies = set(context.dependencies)
    result: list[KnowledgeEvidence] = []
    for item in context.relevant_upstream():
        payload = json.dumps(
            {
                "upstream_work_unit_id": item.work_unit_id,
                "summary": item.summary,
                "evidence_ids": item.evidence_ids,
                "shared": item.shared,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = content_sha256(payload)
        result.append(
            KnowledgeEvidence(
                evidence_id=(f"upstream-summary:{item.work_unit_id}:{digest[:24]}"),
                kind=KnowledgeKind.UPSTREAM_SUMMARY,
                reason=(
                    "mandatory dependency summary"
                    if item.work_unit_id in dependencies
                    else "shared upstream feature summary"
                ),
                source=f"upstream-work-unit:{item.work_unit_id}",
                title=f"Completed work unit {item.work_unit_id}",
                section="compact durable summary",
                content_sha256=digest,
                text=payload,
                score=900_000 if item.work_unit_id in dependencies else 600_000,
                required=item.work_unit_id in dependencies,
                work_unit_id=context.work_unit_id,
            )
        )
    return tuple(result)


def _require_id(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    text = value.strip()
    if not text or len(text) > _MAX_ID_CHARS or any(char.isspace() for char in text):
        raise ValueError(f"{field_name} must be one bounded identifier")
    return text


def _require_text(value: object, field_name: str, max_chars: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{field_name} must be non-empty")
    if len(text) > max_chars:
        raise ValueError(f"{field_name} exceeds the context bound")
    return text


__all__ = [
    "UpstreamKnowledgeSummary",
    "WorkUnitKnowledgeContext",
    "assemble_work_unit_knowledge",
]
