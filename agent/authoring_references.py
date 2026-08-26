from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from tools.model import ContextSegment, ContextSegmentKind
from tools.onec import SourcePath

from ._planner_types import Plan

MAX_AUTHORING_REFERENCE_CHARS = 12_000
MAX_AUTHORING_REFERENCES = 5
MAX_ONE_AUTHORING_REFERENCE_CHARS = 3_500


class AuthoringReferenceCategory(StrEnum):
    LOGICAL_BASE = "logical-base"
    ANALOGOUS_MODULE = "analogous-module"
    PROJECT_USAGE = "project-usage"


@dataclass(frozen=True, slots=True)
class AuthoringReferenceTarget:
    path: SourcePath
    sha256: str

    def __post_init__(self) -> None:
        digest = self.sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("authoring reference target requires a SHA-256 digest")
        object.__setattr__(self, "sha256", digest)


@dataclass(frozen=True, slots=True)
class AuthoringReference:
    reference_id: str
    category: AuthoringReferenceCategory
    path: SourcePath
    source_layer: str
    source_origin: str
    source_revision: str
    sha256: str
    line_start: int
    line_end: int
    content: str
    reason: str
    truncated: bool = False

    def __post_init__(self) -> None:
        if not self.reference_id.strip():
            raise ValueError("authoring reference id must be non-empty")
        if not self.source_layer.strip() or not self.source_origin.strip():
            raise ValueError("authoring reference source provenance must be explicit")
        if not self.source_revision.strip() or not self.reason.strip():
            raise ValueError("authoring reference revision/reason must be explicit")
        digest = self.sha256.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("authoring reference requires a SHA-256 digest")
        if self.line_start < 1 or self.line_end < self.line_start:
            raise ValueError("authoring reference line range is invalid")
        if not self.content:
            raise ValueError("authoring reference content must be non-empty")
        if len(self.content) > MAX_ONE_AUTHORING_REFERENCE_CHARS:
            raise ValueError("one authoring reference exceeds the context bound")
        object.__setattr__(self, "sha256", digest)


@dataclass(frozen=True, slots=True)
class AuthoringReferenceBundle:
    references: tuple[AuthoringReference, ...] = ()
    truncated: bool = False

    def __post_init__(self) -> None:
        if len(self.references) > MAX_AUTHORING_REFERENCES:
            raise ValueError("authoring reference count exceeds the context bound")
        ids = [item.reference_id for item in self.references]
        if len(ids) != len(set(ids)):
            raise ValueError("authoring reference bundle contains duplicate ids")
        paths_and_ranges = [
            (item.path.value, item.line_start, item.line_end) for item in self.references
        ]
        if len(paths_and_ranges) != len(set(paths_and_ranges)):
            raise ValueError("authoring reference bundle contains duplicate source windows")
        if self.context_chars > MAX_AUTHORING_REFERENCE_CHARS:
            raise ValueError("authoring reference bundle exceeds the context bound")

    @property
    def context_chars(self) -> int:
        return sum(len(item.content) for item in self.references)

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(item.reference_id for item in self.references)


class AuthoringReferenceProvider(Protocol):
    async def collect(
        self,
        *,
        goal: str,
        plan: Plan,
        targets: tuple[AuthoringReferenceTarget, ...],
    ) -> AuthoringReferenceBundle: ...


def reference_context_segment(
    bundle: AuthoringReferenceBundle,
    *,
    segment_id: str,
) -> ContextSegment | None:
    if not bundle.references:
        return None
    payload = {
        "kind": "project-local-bsl-reference",
        "truncated": bundle.truncated,
        "references": [
            {
                "reference_id": item.reference_id,
                "category": item.category.value,
                "path": item.path.value,
                "source_layer": item.source_layer,
                "source_origin": item.source_origin,
                "source_revision": item.source_revision,
                "sha256": item.sha256,
                "line_start": item.line_start,
                "line_end": item.line_end,
                "content": item.content,
                "reason": item.reason,
                "truncated": item.truncated,
            }
            for item in bundle.references
        ],
    }
    return ContextSegment(
        segment_id,
        ContextSegmentKind.TOOL_EVIDENCE,
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        provenance="read-only project-local BSL references; never mutation authorization",
    )


__all__ = [
    "MAX_AUTHORING_REFERENCE_CHARS",
    "MAX_AUTHORING_REFERENCES",
    "MAX_ONE_AUTHORING_REFERENCE_CHARS",
    "AuthoringReference",
    "AuthoringReferenceBundle",
    "AuthoringReferenceCategory",
    "AuthoringReferenceProvider",
    "AuthoringReferenceTarget",
    "reference_context_segment",
]
