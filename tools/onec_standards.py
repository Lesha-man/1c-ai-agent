from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

STANDARDS_SCHEMA_VERSION = 1
STANDARDS_CORPUS = "official-1c-development-standards"
_MAX_QUERY_CHARS = 512
_MAX_IDENTITY_CHARS = 512
_MAX_LOCATOR_CHARS = 2048
_MAX_MESSAGE_CHARS = 2048
_MAX_TITLE_CHARS = 512
_MAX_SECTION_CHARS = 512
_MAX_APPLICABILITY_CHARS = 4096
_MAX_SNIPPET_BYTES = 256 * 1024
_MAX_TIMESTAMP_CHARS = 128
_MAX_REVISION_CHARS = 128


class StandardsSource(StrEnum):
    ITS = "its.1c.ru"


class StandardsStatus(StrEnum):
    SUCCEEDED = "succeeded"
    NO_RESULT = "no-result"
    CACHE_MISSING = "cache-missing"
    CACHE_STALE = "cache-stale"
    SOURCE_UNAVAILABLE = "source-unavailable"
    ACCESS_REQUIRED = "access-required"
    TIMEOUT = "timeout"
    NETWORK_FAILURE = "network-failure"
    MALFORMED = "malformed"
    PARTIAL_SYNC = "partial-sync"
    UNSUPPORTED_SOURCE = "unsupported-source"


@dataclass(frozen=True, slots=True)
class StandardsBudget:
    result_limit: int = 5
    max_context_bytes: int = 16 * 1024

    def __post_init__(self) -> None:
        if not 1 <= self.result_limit <= 20:
            raise ValueError("standards result_limit must be between 1 and 20")
        if not 512 <= self.max_context_bytes <= 256 * 1024:
            raise ValueError("standards context budget is outside the supported range")


@dataclass(frozen=True, slots=True)
class StandardsSyncBudget:
    max_pages: int = 4096
    max_response_bytes: int = 2 * 1024 * 1024
    timeout_seconds: float = 20.0
    max_redirects: int = 3
    max_concurrency: int = 4
    max_links_per_page: int = 4096
    max_depth: int = 16

    def __post_init__(self) -> None:
        if not 1 <= self.max_pages <= 20_000:
            raise ValueError("standards sync page budget is outside the supported range")
        if not 4 * 1024 <= self.max_response_bytes <= 8 * 1024 * 1024:
            raise ValueError("standards response budget is outside the supported range")
        if not 0 < self.timeout_seconds <= 120:
            raise ValueError("standards timeout must be between 0 and 120 seconds")
        if not 0 <= self.max_redirects <= 5:
            raise ValueError("standards redirects must be between 0 and 5")
        if not 1 <= self.max_concurrency <= 8:
            raise ValueError("standards concurrency must be between 1 and 8")
        if not 1 <= self.max_links_per_page <= 16_384:
            raise ValueError("standards per-page link budget is outside the supported range")
        if not 0 <= self.max_depth <= 64:
            raise ValueError("standards navigation depth is outside the supported range")


@dataclass(frozen=True, slots=True)
class StandardsSearchRequest:
    query: str
    budget: StandardsBudget = field(default_factory=StandardsBudget)
    schema_version: int = STANDARDS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        query = self.query.strip()
        if self.schema_version != STANDARDS_SCHEMA_VERSION:
            raise ValueError("unsupported standards request schema version")
        if not query or len(query) > _MAX_QUERY_CHARS:
            raise ValueError("standards query must be non-empty and bounded")
        object.__setattr__(self, "query", query)


@dataclass(frozen=True, slots=True)
class StandardsReadRequest:
    evidence_id: str
    budget: StandardsBudget = field(default_factory=lambda: StandardsBudget(result_limit=1))
    schema_version: int = STANDARDS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        evidence_id = self.evidence_id.strip()
        if self.schema_version != STANDARDS_SCHEMA_VERSION:
            raise ValueError("unsupported standards request schema version")
        if not evidence_id or len(evidence_id) > _MAX_IDENTITY_CHARS:
            raise ValueError("standards evidence identity must be non-empty and bounded")
        if self.budget.result_limit != 1:
            raise ValueError("standards read budget must request exactly one result")
        object.__setattr__(self, "evidence_id", evidence_id)


@dataclass(frozen=True, slots=True)
class StandardSnippet:
    evidence_id: str
    standard_id: str | None
    title: str
    section: str
    applicability: str
    text: str
    canonical_locator: str
    source: StandardsSource
    synced_at: str
    content_sha256: str
    corpus_revision: str
    chunk_index: int
    truncated: bool = False
    corpus: str = STANDARDS_CORPUS

    def __post_init__(self) -> None:
        evidence_id = self.evidence_id.strip()
        standard_id = self.standard_id.strip().lower() if self.standard_id is not None else None
        title = self.title.strip()
        section = self.section.strip()
        applicability = self.applicability.strip()
        text = self.text.strip()
        locator = self.canonical_locator.strip()
        synced_at = self.synced_at.strip()
        revision = self.corpus_revision.strip().lower()
        if self.corpus != STANDARDS_CORPUS:
            raise ValueError("standards snippet uses an unsupported corpus identity")
        if not evidence_id or len(evidence_id) > _MAX_IDENTITY_CHARS:
            raise ValueError("standards evidence identity must be non-empty and bounded")
        if standard_id is not None and (
            len(standard_id) < 4
            or not standard_id.startswith("std")
            or not standard_id[3:].isdigit()
        ):
            raise ValueError("standards standard_id must use normalized stdNNN form")
        if not title or not section or not text or not locator or not synced_at or not revision:
            raise ValueError("standards snippet requires text and complete provenance")
        if len(title) > _MAX_TITLE_CHARS or len(section) > _MAX_SECTION_CHARS:
            raise ValueError("standards title/section exceeds the contract bound")
        if len(applicability) > _MAX_APPLICABILITY_CHARS:
            raise ValueError("standards applicability exceeds the contract bound")
        if len(locator) > _MAX_LOCATOR_CHARS:
            raise ValueError("standards canonical locator exceeds the contract bound")
        if len(synced_at) > _MAX_TIMESTAMP_CHARS:
            raise ValueError("standards sync timestamp exceeds the contract bound")
        if len(text.encode("utf-8")) > _MAX_SNIPPET_BYTES:
            raise ValueError("standards snippet text exceeds the contract bound")
        if self.chunk_index < 0:
            raise ValueError("standards chunk_index must be non-negative")
        digest = self.content_sha256.lower()
        if not _is_sha256(digest):
            raise ValueError("standards content_sha256 must be a SHA-256 digest")
        if len(revision) > _MAX_REVISION_CHARS or not _is_sha256(revision):
            raise ValueError("standards corpus_revision must be a SHA-256 digest")
        object.__setattr__(self, "evidence_id", evidence_id)
        object.__setattr__(self, "standard_id", standard_id)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "section", section)
        object.__setattr__(self, "applicability", applicability)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "canonical_locator", locator)
        object.__setattr__(self, "synced_at", synced_at)
        object.__setattr__(self, "content_sha256", digest)
        object.__setattr__(self, "corpus_revision", revision)


@dataclass(frozen=True, slots=True)
class StandardsResult:
    status: StandardsStatus
    snippets: tuple[StandardSnippet, ...] = ()
    message: str = ""
    corpus_revision: str | None = None
    corpus_complete: bool | None = None

    def __post_init__(self) -> None:
        message = self.message.strip()[:_MAX_MESSAGE_CHARS]
        revision = self.corpus_revision.lower() if self.corpus_revision is not None else None
        if self.status is StandardsStatus.SUCCEEDED and not self.snippets:
            raise ValueError("successful standards result requires snippets")
        if self.status is not StandardsStatus.SUCCEEDED and self.snippets:
            raise ValueError("failed standards result cannot contain accepted snippets")
        if revision is not None and not _is_sha256(revision):
            raise ValueError("standards result corpus_revision must be a SHA-256 digest")
        snippet_revisions = {item.corpus_revision for item in self.snippets}
        if len(snippet_revisions) > 1:
            raise ValueError("standards result mixes corpus revisions")
        if snippet_revisions and revision not in (None, next(iter(snippet_revisions))):
            raise ValueError("standards result revision differs from snippet provenance")
        if snippet_revisions and revision is None:
            revision = next(iter(snippet_revisions))
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "corpus_revision", revision)


class OfficialStandardsProvider(Protocol):
    async def search(self, request: StandardsSearchRequest) -> StandardsResult: ...

    async def read(self, request: StandardsReadRequest) -> StandardsResult: ...


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdef" for char in value)


__all__ = [
    "STANDARDS_CORPUS",
    "STANDARDS_SCHEMA_VERSION",
    "OfficialStandardsProvider",
    "StandardSnippet",
    "StandardsBudget",
    "StandardsReadRequest",
    "StandardsResult",
    "StandardsSearchRequest",
    "StandardsSource",
    "StandardsStatus",
    "StandardsSyncBudget",
]
