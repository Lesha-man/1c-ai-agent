from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum


class KnowledgeStage(StrEnum):
    PLANNING = "planning"
    AUTHORING = "authoring"
    REPAIR = "repair"
    REVIEW = "review"


class KnowledgeLookupMode(StrEnum):
    AUTOMATIC = "automatic"
    MODEL_REQUESTED = "model-requested"


class KnowledgeKind(StrEnum):
    PROJECT_EVIDENCE = "project-evidence"
    OFFICIAL_DOCUMENTATION = "official-1c-documentation"
    OFFICIAL_STANDARD = "official-1c-standard"
    PROJECT_REFERENCE = "project-local-bsl-reference"
    UPSTREAM_SUMMARY = "upstream-summary"


@dataclass(frozen=True, slots=True)
class KnowledgeEvidence:
    evidence_id: str
    kind: KnowledgeKind
    reason: str
    source: str
    title: str
    section: str
    content_sha256: str
    text: str
    score: int
    required: bool = False
    truncated: bool = False
    allow_truncation: bool = True
    work_unit_id: str | None = None

    def __post_init__(self) -> None:
        for name, value, limit in (
            ("evidence_id", self.evidence_id, 512),
            ("reason", self.reason, 1024),
            ("source", self.source, 2048),
            ("title", self.title, 512),
            ("section", self.section, 512),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            if len(value) > limit:
                raise ValueError(f"{name} exceeds the knowledge evidence bound")
        if not isinstance(self.kind, KnowledgeKind):
            raise TypeError("knowledge evidence kind must be repository-owned")
        digest = self.content_sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("knowledge evidence content_sha256 must be a SHA-256 digest")
        if not isinstance(self.text, str) or not self.text:
            raise ValueError("knowledge evidence text must be non-empty")
        if isinstance(self.score, bool) or not isinstance(self.score, int):
            raise TypeError("knowledge evidence score must be an integer")
        if not 0 <= self.score <= 1_000_000:
            raise ValueError("knowledge evidence score is outside the supported range")
        if (
            not isinstance(self.required, bool)
            or not isinstance(self.truncated, bool)
            or not isinstance(self.allow_truncation, bool)
        ):
            raise TypeError("knowledge evidence flags must be booleans")
        if self.work_unit_id is not None:
            if not isinstance(self.work_unit_id, str) or not self.work_unit_id.strip():
                raise ValueError("work_unit_id must be non-empty when present")
            if len(self.work_unit_id) > 256:
                raise ValueError("work_unit_id exceeds the knowledge evidence bound")
        object.__setattr__(self, "content_sha256", digest)

    @property
    def estimated_tokens(self) -> int:
        return max(1, (self.context_chars + 3) // 4)

    @property
    def context_chars(self) -> int:
        return len(self.context_content)

    @property
    def context_content(self) -> str:
        return json.dumps(
            {
                "evidence_id": self.evidence_id,
                "kind": self.kind.value,
                "reason": self.reason,
                "source": self.source,
                "title": self.title,
                "section": self.section,
                "content_sha256": self.content_sha256,
                "text": self.text,
                "truncated": self.truncated,
                "work_unit_id": self.work_unit_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def bounded(self, max_context_chars: int) -> KnowledgeEvidence | None:
        if isinstance(max_context_chars, bool) or not isinstance(max_context_chars, int):
            raise TypeError("max_context_chars must be an integer")
        if max_context_chars <= 0:
            return None
        if self.context_chars <= max_context_chars:
            return self
        if not self.allow_truncation:
            return None

        low = 1
        high = len(self.text)
        best: KnowledgeEvidence | None = None
        while low <= high:
            middle = (low + high) // 2
            candidate = replace(self, text=self.text[:middle], truncated=True)
            if candidate.context_chars <= max_context_chars and candidate.text:
                best = candidate
                low = middle + 1
            else:
                high = middle - 1
        return best


@dataclass(frozen=True, slots=True)
class KnowledgeBudget:
    max_chars: int = 16 * 1024
    max_estimated_tokens: int = 4096
    max_items: int = 8
    max_item_chars: int = 6 * 1024

    def __post_init__(self) -> None:
        for name, value in (
            ("max_chars", self.max_chars),
            ("max_estimated_tokens", self.max_estimated_tokens),
            ("max_items", self.max_items),
            ("max_item_chars", self.max_item_chars),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.max_item_chars > self.max_chars:
            raise ValueError("max_item_chars cannot exceed max_chars")


@dataclass(frozen=True, slots=True)
class KnowledgeSelection:
    evidence: tuple[KnowledgeEvidence, ...]
    total_chars: int
    estimated_tokens: int
    omitted_count: int
    deduplicated_count: int
    required_omitted: tuple[str, ...]
    truncated: bool

    def __post_init__(self) -> None:
        ids = tuple(item.evidence_id for item in self.evidence)
        if len(ids) != len(set(ids)):
            raise ValueError("knowledge selection contains duplicate evidence IDs")
        if self.total_chars != sum(item.context_chars for item in self.evidence):
            raise ValueError("knowledge selection character accounting is inconsistent")
        if self.estimated_tokens != sum(item.estimated_tokens for item in self.evidence):
            raise ValueError("knowledge selection token accounting is inconsistent")
        for name, value in (
            ("total_chars", self.total_chars),
            ("estimated_tokens", self.estimated_tokens),
            ("omitted_count", self.omitted_count),
            ("deduplicated_count", self.deduplicated_count),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if len(self.required_omitted) != len(set(self.required_omitted)):
            raise ValueError("required_omitted must be unique")
        if not isinstance(self.truncated, bool):
            raise TypeError("knowledge selection truncated must be boolean")


def select_knowledge(
    candidates: tuple[KnowledgeEvidence, ...],
    *,
    stage: KnowledgeStage,
    budget: KnowledgeBudget,
    already_visible_evidence_ids: frozenset[str] = frozenset(),
) -> KnowledgeSelection:
    if not isinstance(stage, KnowledgeStage):
        raise TypeError("knowledge stage must be repository-owned")
    if not isinstance(budget, KnowledgeBudget):
        raise TypeError("knowledge budget must be a KnowledgeBudget")
    if not isinstance(candidates, tuple) or any(
        not isinstance(item, KnowledgeEvidence) for item in candidates
    ):
        raise TypeError("knowledge candidates must be typed evidence")
    if not isinstance(already_visible_evidence_ids, frozenset) or any(
        not isinstance(item, str) for item in already_visible_evidence_ids
    ):
        raise TypeError("already visible evidence IDs must be a frozenset of strings")

    unique_by_id: dict[str, KnowledgeEvidence] = {}
    for item in candidates:
        previous = unique_by_id.get(item.evidence_id)
        if previous is None:
            unique_by_id[item.evidence_id] = item
            continue
        if previous.content_sha256 != item.content_sha256:
            raise ValueError("same knowledge evidence_id refers to different content")
        if previous.kind is not item.kind or previous.source != item.source:
            raise ValueError("same knowledge evidence_id refers to different authority/provenance")
        preferred = _preferred(previous, item)
        if not previous.allow_truncation or not item.allow_truncation:
            preferred = replace(preferred, allow_truncation=False)
        unique_by_id[item.evidence_id] = preferred

    visible_filtered = tuple(
        item
        for evidence_id, item in unique_by_id.items()
        if evidence_id not in already_visible_evidence_ids
    )
    by_authority_and_hash: dict[
        tuple[KnowledgeKind, str],
        list[KnowledgeEvidence],
    ] = {}
    deduplicated = len(candidates) - len(unique_by_id)
    for item in visible_filtered:
        by_authority_and_hash.setdefault(
            (item.kind, item.content_sha256),
            [],
        ).append(item)

    deduplicated_evidence: list[KnowledgeEvidence] = []
    for group in by_authority_and_hash.values():
        required = tuple(item for item in group if item.required)
        if required:
            deduplicated_evidence.extend(required)
            deduplicated += len(group) - len(required)
            continue
        deduplicated_evidence.append(min(group, key=_selection_key))
        deduplicated += len(group) - 1

    ordered = sorted(deduplicated_evidence, key=_selection_key)
    selected: list[KnowledgeEvidence] = []
    required_omitted: list[str] = []
    used_chars = 0
    used_tokens = 0
    omitted = len(unique_by_id) - len(visible_filtered)

    for item in ordered:
        if not item.required and not _has_marginal_value(item, tuple(selected)):
            omitted += 1
            continue
        if len(selected) >= budget.max_items:
            omitted += 1
            if item.required:
                required_omitted.append(item.evidence_id)
            continue

        remaining_chars = min(
            budget.max_item_chars,
            budget.max_chars - used_chars,
        )
        remaining_tokens = budget.max_estimated_tokens - used_tokens
        if remaining_chars <= 0 or remaining_tokens <= 0:
            omitted += 1
            if item.required:
                required_omitted.append(item.evidence_id)
            continue

        token_char_limit = remaining_tokens * 4
        bounded = item.bounded(min(remaining_chars, token_char_limit))
        if bounded is None:
            omitted += 1
            if item.required:
                required_omitted.append(item.evidence_id)
            continue
        if item.required and bounded.truncated:
            omitted += 1
            required_omitted.append(item.evidence_id)
            continue
        if bounded.estimated_tokens > remaining_tokens:
            omitted += 1
            if item.required:
                required_omitted.append(item.evidence_id)
            continue

        selected.append(bounded)
        used_chars += bounded.context_chars
        used_tokens += bounded.estimated_tokens

    selected_ids = {item.evidence_id for item in selected}
    required_omitted.extend(
        item.evidence_id
        for item in ordered
        if item.required
        and item.evidence_id not in selected_ids
        and item.evidence_id not in required_omitted
    )
    truncated = bool(
        omitted
        or deduplicated
        or required_omitted
        or any(item.truncated for item in selected)
        or len(selected) < len(ordered)
    )
    return KnowledgeSelection(
        tuple(selected),
        used_chars,
        used_tokens,
        omitted,
        deduplicated,
        tuple(required_omitted),
        truncated,
    )


@dataclass(frozen=True, slots=True)
class KnowledgeTelemetryEvent:
    stage: KnowledgeStage
    lookup_mode: KnowledgeLookupMode
    outcome: str
    searched: tuple[tuple[KnowledgeKind, int], ...]
    selected: tuple[tuple[KnowledgeKind, int], ...]
    selected_chars: tuple[tuple[KnowledgeKind, int], ...]
    selected_tokens: tuple[tuple[KnowledgeKind, int], ...]
    selected_evidence_ids: tuple[str, ...]
    required_omitted: tuple[str, ...]
    truncated: bool
    cache_hit: bool = False
    work_unit_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.stage, KnowledgeStage):
            raise TypeError("knowledge telemetry stage must be repository-owned")
        if not isinstance(self.lookup_mode, KnowledgeLookupMode):
            raise TypeError("knowledge telemetry lookup_mode must be repository-owned")
        if not isinstance(self.outcome, str) or not self.outcome.strip():
            raise ValueError("knowledge telemetry outcome must be non-empty")
        if len(self.outcome) > 128:
            raise ValueError("knowledge telemetry outcome exceeds the bound")
        for name, values in (
            ("searched", self.searched),
            ("selected", self.selected),
            ("selected_chars", self.selected_chars),
            ("selected_tokens", self.selected_tokens),
        ):
            if any(
                not isinstance(kind, KnowledgeKind)
                or isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
                for kind, value in values
            ):
                raise ValueError(f"knowledge telemetry {name} is invalid")
            if tuple(kind.value for kind, _ in values) != tuple(
                sorted(kind.value for kind, _ in values)
            ):
                raise ValueError(f"knowledge telemetry {name} must be deterministically sorted")
        if not isinstance(self.truncated, bool) or not isinstance(self.cache_hit, bool):
            raise TypeError("knowledge telemetry flags must be booleans")
        if self.work_unit_id is not None and (
            not isinstance(self.work_unit_id, str) or not self.work_unit_id.strip()
        ):
            raise ValueError("knowledge telemetry work_unit_id must be non-empty when present")


@dataclass(slots=True)
class KnowledgeTelemetry:
    events: list[KnowledgeTelemetryEvent] = field(default_factory=list)
    cited_evidence_ids: set[str] = field(default_factory=set)

    def record_selection(
        self,
        *,
        stage: KnowledgeStage,
        lookup_mode: KnowledgeLookupMode,
        outcome: str,
        searched: Mapping[KnowledgeKind, int],
        selection: KnowledgeSelection,
        cache_hit: bool = False,
        work_unit_id: str | None = None,
    ) -> None:
        if not isinstance(selection, KnowledgeSelection):
            raise TypeError("knowledge telemetry requires a KnowledgeSelection")
        counts: dict[KnowledgeKind, int] = {}
        chars: dict[KnowledgeKind, int] = {}
        tokens: dict[KnowledgeKind, int] = {}
        for item in selection.evidence:
            counts[item.kind] = counts.get(item.kind, 0) + 1
            chars[item.kind] = chars.get(item.kind, 0) + item.context_chars
            tokens[item.kind] = tokens.get(item.kind, 0) + item.estimated_tokens
        self.events.append(
            KnowledgeTelemetryEvent(
                stage,
                lookup_mode,
                outcome.strip(),
                _sorted_kind_counts(searched),
                _sorted_kind_counts(counts),
                _sorted_kind_counts(chars),
                _sorted_kind_counts(tokens),
                tuple(item.evidence_id for item in selection.evidence),
                selection.required_omitted,
                selection.truncated,
                cache_hit,
                work_unit_id,
            )
        )

    def record_citations(self, evidence_ids: tuple[str, ...]) -> None:
        if not isinstance(evidence_ids, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in evidence_ids
        ):
            raise TypeError("cited evidence IDs must be a tuple of non-empty strings")
        self.cited_evidence_ids.update(evidence_ids)

    def report_payload(self) -> dict[str, object]:
        stages: dict[str, dict[str, int]] = {}
        kinds: dict[str, dict[str, int]] = {}
        selected_ids: list[str] = []
        seen_ids: set[str] = set()
        selected_ids_truncated = False
        work_units: set[str] = set()
        for event in self.events:
            stage = stages.setdefault(
                event.stage.value,
                {
                    "events": 0,
                    "automatic_lookups": 0,
                    "model_requested_lookups": 0,
                    "truncation_events": 0,
                    "required_omission_events": 0,
                    "cache_hits": 0,
                },
            )
            stage["events"] = stage["events"] + 1
            lookup_key = (
                "automatic_lookups"
                if event.lookup_mode is KnowledgeLookupMode.AUTOMATIC
                else "model_requested_lookups"
            )
            stage[lookup_key] = stage[lookup_key] + 1
            if event.truncated:
                stage["truncation_events"] = stage["truncation_events"] + 1
            if event.required_omitted:
                stage["required_omission_events"] += 1
            if event.cache_hit:
                stage["cache_hits"] = stage["cache_hits"] + 1
            if event.work_unit_id is not None:
                work_units.add(event.work_unit_id)
            for metric_name, values in (
                ("searched", event.searched),
                ("selected", event.selected),
                ("selected_chars", event.selected_chars),
                ("selected_tokens", event.selected_tokens),
            ):
                for kind, value in values:
                    bucket = kinds.setdefault(
                        kind.value,
                        {
                            "searched": 0,
                            "selected": 0,
                            "selected_chars": 0,
                            "selected_tokens": 0,
                        },
                    )
                    bucket[metric_name] += value
            for evidence_id in event.selected_evidence_ids:
                if evidence_id in seen_ids:
                    continue
                seen_ids.add(evidence_id)
                if len(selected_ids) >= 64:
                    selected_ids_truncated = True
                    continue
                selected_ids.append(evidence_id)
        selected_citations = sorted(self.cited_evidence_ids.intersection(seen_ids))
        return {
            "schema_version": 1,
            "events": len(self.events),
            "stages": stages,
            "kinds": kinds,
            "work_units": len(work_units),
            "selected_evidence_ids": selected_ids,
            "selected_evidence_ids_truncated": selected_ids_truncated,
            "cited_evidence_ids": selected_citations[:64],
            "cited_evidence_ids_truncated": len(selected_citations) > 64,
        }


def _sorted_kind_counts(
    values: Mapping[KnowledgeKind, int],
) -> tuple[tuple[KnowledgeKind, int], ...]:
    result: list[tuple[KnowledgeKind, int]] = []
    for kind, value in values.items():
        if not isinstance(kind, KnowledgeKind):
            raise TypeError("knowledge telemetry kind must be repository-owned")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("knowledge telemetry count must be non-negative")
        result.append((kind, value))
    return tuple(sorted(result, key=lambda item: item[0].value))


def content_sha256(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("knowledge content must be text")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_marginal_value(
    candidate: KnowledgeEvidence,
    selected: tuple[KnowledgeEvidence, ...],
) -> bool:
    same_kind = tuple(item for item in selected if item.kind is candidate.kind)
    if not same_kind:
        return True
    best_score = max(item.score for item in same_kind)
    if candidate.score + 10_000 >= best_score:
        return True
    candidate_area = (candidate.title.casefold(), candidate.section.casefold())
    return all(
        (item.title.casefold(), item.section.casefold()) != candidate_area for item in same_kind
    )


def _preferred(left: KnowledgeEvidence, right: KnowledgeEvidence) -> KnowledgeEvidence:
    return min((left, right), key=_selection_key)


def _selection_key(item: KnowledgeEvidence) -> tuple[object, ...]:
    return (
        0 if item.required else 1,
        -item.score,
        item.kind.value,
        item.source.casefold(),
        item.title.casefold(),
        item.section.casefold(),
        item.evidence_id,
    )


__all__ = [
    "KnowledgeBudget",
    "KnowledgeEvidence",
    "KnowledgeKind",
    "KnowledgeLookupMode",
    "KnowledgeSelection",
    "KnowledgeStage",
    "KnowledgeTelemetry",
    "KnowledgeTelemetryEvent",
    "content_sha256",
    "select_knowledge",
]
