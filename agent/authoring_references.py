from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from tools.model import ContextSegment, ContextSegmentKind
from tools.onec import SourcePath

MAX_AUTHORING_REFERENCE_CHARS = 12_000
MAX_AUTHORING_REFERENCES = 5
MAX_ONE_AUTHORING_REFERENCE_CHARS = 3_500
_MAX_REFERENCE_ID_CHARS = 128
_MAX_SOURCE_LAYER_CHARS = 256
_MAX_SOURCE_ORIGIN_CHARS = 512
_MAX_SOURCE_REVISION_CHARS = 512
_MAX_REFERENCE_REASON_CHARS = 1_024


class AuthoringReferenceStage(StrEnum):
    INITIAL = "initial-authoring"
    REPAIR = "source-corrective-repair"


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
        if len(self.reference_id) > _MAX_REFERENCE_ID_CHARS:
            raise ValueError("authoring reference id exceeds the context bound")
        if not self.source_layer.strip() or not self.source_origin.strip():
            raise ValueError("authoring reference source provenance must be explicit")
        if len(self.source_layer) > _MAX_SOURCE_LAYER_CHARS:
            raise ValueError("authoring reference source layer exceeds the context bound")
        if len(self.source_origin) > _MAX_SOURCE_ORIGIN_CHARS:
            raise ValueError("authoring reference source origin exceeds the context bound")
        if not self.source_revision.strip() or not self.reason.strip():
            raise ValueError("authoring reference revision/reason must be explicit")
        if len(self.source_revision) > _MAX_SOURCE_REVISION_CHARS:
            raise ValueError("authoring reference source revision exceeds the context bound")
        if len(self.reason) > _MAX_REFERENCE_REASON_CHARS:
            raise ValueError("authoring reference reason exceeds the context bound")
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
        windows = [
            (item.path.value.casefold(), item.sha256, item.line_start, item.line_end)
            for item in self.references
        ]
        if len(windows) != len(set(windows)):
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
        stage: AuthoringReferenceStage,
        goal: str,
        targets: tuple[AuthoringReferenceTarget, ...],
        search_texts: tuple[str, ...] = (),
        max_chars: int = MAX_AUTHORING_REFERENCE_CHARS,
    ) -> AuthoringReferenceBundle: ...


def bound_reference_bundle(
    bundle: AuthoringReferenceBundle,
    *,
    max_chars: int,
) -> AuthoringReferenceBundle:
    if max_chars < 0:
        raise ValueError("authoring reference max_chars cannot be negative")
    if max_chars == 0:
        return AuthoringReferenceBundle((), bool(bundle.references) or bundle.truncated)

    selected: list[AuthoringReference] = []
    used = 0
    truncated = bundle.truncated
    for item in bundle.references:
        if any(_windows_overlap(item, existing) for existing in selected):
            continue
        remaining = max_chars - used
        if remaining <= 0:
            truncated = True
            break
        content = item.content[:remaining]
        if not content:
            truncated = True
            break
        clipped = len(content) < len(item.content)
        line_end = item.line_end
        if clipped:
            line_end = min(
                item.line_end,
                item.line_start + _visible_line_count(content) - 1,
            )
        reference_id = item.reference_id
        if clipped:
            payload = (
                f"{item.path.value}\n{item.sha256}\n{item.line_start}:{line_end}\n{content}"
            ).encode()
            reference_id = "style-ref:" + hashlib.sha256(payload).hexdigest()[:24]
        selected.append(
            AuthoringReference(
                reference_id,
                item.category,
                item.path,
                item.source_layer,
                item.source_origin,
                item.source_revision,
                item.sha256,
                item.line_start,
                line_end,
                content,
                item.reason,
                item.truncated or clipped,
            )
        )
        used += len(content)
        if clipped:
            truncated = True
            break
    return AuthoringReferenceBundle(tuple(selected), truncated)


def _visible_line_count(content: str) -> int:
    return max(1, content.count("\n") + (0 if content.endswith("\n") else 1))


def _windows_overlap(left: AuthoringReference, right: AuthoringReference) -> bool:
    return (
        left.path.value.casefold() == right.path.value.casefold()
        and left.sha256 == right.sha256
        and left.line_start <= right.line_end
        and right.line_start <= left.line_end
    )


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
    "MAX_AUTHORING_REFERENCES",
    "MAX_AUTHORING_REFERENCE_CHARS",
    "MAX_ONE_AUTHORING_REFERENCE_CHARS",
    "AuthoringReference",
    "AuthoringReferenceBundle",
    "AuthoringReferenceCategory",
    "AuthoringReferenceProvider",
    "AuthoringReferenceStage",
    "AuthoringReferenceTarget",
    "bound_reference_bundle",
    "reference_context_segment",
]
