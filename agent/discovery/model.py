from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
    FailureKind,
    OperationStatus,
    Retryability,
    SourcePath,
)

DISCOVERY_SCHEMA_VERSION = 1
_MAX_FAILURE_SUBJECT_CHARS = 512
_MAX_FAILURE_MESSAGE_CHARS = 2048


class DiscoverySourceKind(str, Enum):
    SOURCE = "source"
    SKILL = "skill"
    PLATFORM_HELP = "platform-help"
    METADATA_HELP = "metadata-help"


@dataclass(frozen=True, slots=True)
class DiscoveryBudget:
    max_search_terms: int = 8
    max_search_hits: int = 64
    max_candidates: int = 24
    max_snippets: int = 24
    max_snippet_bytes: int = 8 * 1024
    max_context_bytes: int = 64 * 1024
    max_context_tokens: int = 16 * 1024
    max_dependency_depth: int = 2
    max_dependency_queries: int = 12
    max_failures: int = 32
    context_lines: int = 4

    def __post_init__(self) -> None:
        positive = (
            self.max_search_terms,
            self.max_search_hits,
            self.max_candidates,
            self.max_snippets,
            self.max_snippet_bytes,
            self.max_context_bytes,
            self.max_context_tokens,
            self.max_failures,
            self.context_lines,
        )
        if any(value <= 0 for value in positive):
            raise ValueError("discovery count and context budgets must be positive")
        if self.max_dependency_depth < 0 or self.max_dependency_queries < 0:
            raise ValueError("discovery dependency budgets must be non-negative")


@dataclass(frozen=True, slots=True)
class DiscoveryProvenance:
    origin: str
    revision: str
    path: str
    sha256: str | None = None
    line_start: int | None = None
    line_end: int | None = None

    def __post_init__(self) -> None:
        origin = self.origin.strip()
        revision = self.revision.strip()
        path = self.path.strip()
        if not origin or not revision or not path:
            raise ValueError("discovery provenance requires origin, revision, and path")
        if self.sha256 is not None:
            digest = self.sha256.lower()
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValueError("discovery provenance sha256 must be hexadecimal")
            object.__setattr__(self, "sha256", digest)
        if (self.line_start is None) != (self.line_end is None):
            raise ValueError("discovery provenance line range must be complete")
        if self.line_start is not None and (
            self.line_start < 1 or self.line_end is None or self.line_end < self.line_start
        ):
            raise ValueError("discovery provenance line range is invalid")
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "path", path)


@dataclass(frozen=True, slots=True)
class DiscoveryExternalContext:
    context_id: str
    kind: DiscoverySourceKind
    text: str
    provenance: DiscoveryProvenance
    reason: str
    truncated: bool = False

    def __post_init__(self) -> None:
        context_id = self.context_id.strip()
        reason = self.reason.strip()
        if not context_id or not reason:
            raise ValueError("external discovery context requires id and reason")
        if self.kind is DiscoverySourceKind.SOURCE:
            raise ValueError("source context is assembled through OneCTools.read_text")
        if self.provenance.sha256 is None:
            raise ValueError("external discovery context requires pinned sha256 provenance")
        object.__setattr__(self, "context_id", context_id)
        object.__setattr__(self, "reason", reason)


@dataclass(frozen=True, slots=True)
class DiscoveryRequest:
    task_goal: str
    search_terms: tuple[str, ...]
    external_context: tuple[DiscoveryExternalContext, ...] = ()
    budget: DiscoveryBudget = field(default_factory=DiscoveryBudget)

    def __post_init__(self) -> None:
        goal = self.task_goal.strip()
        terms = _dedupe_terms(self.search_terms)
        if not goal:
            raise ValueError("discovery task_goal must not be empty")
        if not terms:
            raise ValueError("discovery requires at least one search term")
        object.__setattr__(self, "task_goal", goal)
        object.__setattr__(self, "search_terms", terms)
        object.__setattr__(
            self,
            "external_context",
            _dedupe_external_context(self.external_context),
        )


@dataclass(frozen=True, slots=True)
class DiscoveryCandidate:
    source_path: SourcePath
    configuration_layer: str
    target: ConfigurationTarget | None
    score: int
    reasons: tuple[str, ...]
    matched_terms: tuple[str, ...]
    dependency_depth: int
    ambiguous: bool = False


@dataclass(frozen=True, slots=True)
class DiscoverySnippet:
    snippet_id: str
    kind: DiscoverySourceKind
    text: str
    provenance: DiscoveryProvenance
    reason: str
    source_path: SourcePath | None = None
    target: ConfigurationTarget | None = None
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class DiscoveryFailure:
    operation: CapabilityName
    subject: str
    status: OperationStatus
    kind: FailureKind
    retryability: Retryability
    message: str
    truncated: bool = False

    def __post_init__(self) -> None:
        if self.status is OperationStatus.SUCCEEDED:
            raise ValueError("discovery failure cannot have succeeded status")
        if not self.subject.strip() or not self.message.strip():
            raise ValueError("discovery failure requires subject and message")
        if len(self.subject) > _MAX_FAILURE_SUBJECT_CHARS:
            raise ValueError("discovery failure subject exceeds the contract bound")
        if len(self.message) > _MAX_FAILURE_MESSAGE_CHARS:
            raise ValueError("discovery failure message exceeds the contract bound")

    @classmethod
    def bounded(
        cls,
        operation: CapabilityName,
        subject: str,
        status: OperationStatus,
        kind: FailureKind,
        retryability: Retryability,
        message: str,
    ) -> DiscoveryFailure:
        normalized_subject = subject.strip() or operation.value
        normalized_message = message.strip() or kind.value
        bounded_subject = normalized_subject[:_MAX_FAILURE_SUBJECT_CHARS]
        bounded_message = normalized_message[:_MAX_FAILURE_MESSAGE_CHARS]
        return cls(
            operation=operation,
            subject=bounded_subject,
            status=status,
            kind=kind,
            retryability=retryability,
            message=bounded_message,
            truncated=(
                bounded_subject != normalized_subject or bounded_message != normalized_message
            ),
        )


@dataclass(frozen=True, slots=True)
class DiscoveryBundle:
    schema_version: int
    task_goal: str
    search_terms: tuple[str, ...]
    candidates: tuple[DiscoveryCandidate, ...]
    snippets: tuple[DiscoverySnippet, ...]
    selected_skill_ids: tuple[str, ...]
    failures: tuple[DiscoveryFailure, ...]
    unresolved_questions: tuple[str, ...]
    context_bytes: int
    estimated_context_tokens: int
    truncated: bool
    truncation_reasons: tuple[str, ...]


def _dedupe_terms(values: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        term = value.strip()
        key = term.casefold()
        if term and key not in seen:
            seen.add(key)
            result.append(term)
    return tuple(result)


def _dedupe_external_context(
    values: tuple[DiscoveryExternalContext, ...],
) -> tuple[DiscoveryExternalContext, ...]:
    result: list[DiscoveryExternalContext] = []
    seen: set[tuple[object, ...]] = set()
    for item in values:
        key = (
            item.kind,
            item.context_id,
            item.provenance.origin,
            item.provenance.revision,
            item.provenance.path,
            item.provenance.sha256,
            item.provenance.line_start,
            item.provenance.line_end,
            item.text,
            item.reason,
            item.truncated,
        )
        if key not in seen:
            seen.add(key)
            result.append(item)
    return tuple(result)
