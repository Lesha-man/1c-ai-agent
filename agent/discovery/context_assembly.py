from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from tools.onec import SourcePath

from .context_windows import source_windows
from .model import (
    DiscoveryBudget,
    DiscoveryExternalContext,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from .ranking import CandidateAccumulator

_TOKEN_BYTES_ESTIMATE = 4
SourceProvenanceResolver = Callable[[SourcePath], tuple[str, str]]


@dataclass(slots=True)
class ContextBudgetState:
    budget: DiscoveryBudget
    used_bytes: int = 0
    used_tokens: int = 0
    used_snippets: int = 0

    def bound(self, text: str) -> tuple[str | None, bool]:
        if self.used_snippets >= self.budget.max_snippets:
            return None, True
        remaining_bytes = self.budget.max_context_bytes - self.used_bytes
        remaining_tokens = self.budget.max_context_tokens - self.used_tokens
        if remaining_bytes <= 0 or remaining_tokens <= 0:
            return None, True
        max_bytes = min(
            self.budget.max_snippet_bytes,
            remaining_bytes,
            remaining_tokens * _TOKEN_BYTES_ESTIMATE,
        )
        bounded, truncated = _truncate_utf8(text, max_bytes)
        if not bounded and text:
            return None, True
        tokens = estimate_tokens(bounded)
        self.used_bytes += len(bounded.encode("utf-8"))
        self.used_tokens += tokens
        self.used_snippets += 1
        return bounded, truncated


def assemble_context(
    ranked: list[CandidateAccumulator],
    snapshots: dict[str, str],
    digests: dict[str, str],
    external_context: tuple[DiscoveryExternalContext, ...],
    *,
    budget: DiscoveryBudget,
    source_origin: str,
    source_revision: str,
    truncation: set[str],
    source_provenance: SourceProvenanceResolver | None = None,
) -> tuple[tuple[DiscoverySnippet, ...], int, int]:
    state = ContextBudgetState(budget)
    snippets: list[DiscoverySnippet] = []
    source_exhausted = False
    for candidate in ranked:
        content = snapshots.get(candidate.source_path.value)
        if content is None:
            continue
        origin, revision = _source_identity(
            candidate.source_path,
            source_origin,
            source_revision,
            source_provenance,
        )
        for excerpt, line_start, line_end in source_windows(
            content, candidate.lines, budget.context_lines
        ):
            bounded, was_truncated = state.bound(excerpt)
            if bounded is None:
                truncation.add("context-budget")
                source_exhausted = True
                break
            if was_truncated:
                line_end = min(line_end, line_start + bounded.count("\n"))
            provenance = DiscoveryProvenance(
                origin,
                revision,
                candidate.source_path.value,
                digests[candidate.source_path.value],
                line_start,
                line_end,
            )
            snippets.append(
                DiscoverySnippet(
                    snippet_id(provenance, bounded),
                    DiscoverySourceKind.SOURCE,
                    bounded,
                    provenance,
                    primary_reason(candidate),
                    candidate.source_path,
                    candidate.target,
                    was_truncated,
                )
            )
            if was_truncated:
                truncation.add("snippet-byte-or-token-budget")
        if source_exhausted:
            break
    for external in sorted(external_context, key=external_sort_key):
        bounded, was_truncated = state.bound(external.text)
        if bounded is None:
            truncation.add("context-budget")
            break
        effective_truncation = external.truncated or was_truncated
        provenance = _bounded_external_provenance(external.provenance, bounded, was_truncated)
        snippets.append(
            DiscoverySnippet(
                snippet_id(provenance, bounded),
                external.kind,
                bounded,
                provenance,
                external.reason,
                truncated=effective_truncation,
            )
        )
        if external.truncated:
            truncation.add("external-source-truncated")
        if was_truncated:
            truncation.add("snippet-byte-or-token-budget")
    return tuple(snippets), state.used_bytes, state.used_tokens


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    encoded = len(text.encode("utf-8"))
    return (encoded + _TOKEN_BYTES_ESTIMATE - 1) // _TOKEN_BYTES_ESTIMATE


def snippet_id(provenance: DiscoveryProvenance, text: str) -> str:
    payload = "\0".join(
        (
            provenance.origin,
            provenance.revision,
            provenance.path,
            str(provenance.line_start or 0),
            str(provenance.line_end or 0),
            text,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def primary_reason(candidate: CandidateAccumulator) -> str:
    return min(candidate.reasons) if candidate.reasons else "candidate-source"


def external_sort_key(item: DiscoveryExternalContext) -> tuple[str, str, str]:
    return item.kind.value, item.context_id, item.provenance.path


def _source_identity(
    path: SourcePath,
    default_origin: str,
    default_revision: str,
    resolver: SourceProvenanceResolver | None,
) -> tuple[str, str]:
    if resolver is None:
        return default_origin, default_revision
    origin, revision = resolver(path)
    origin = origin.strip()
    revision = revision.strip()
    if not origin or not revision:
        raise ValueError("resolved discovery source provenance must be explicit")
    return origin, revision


def _bounded_external_provenance(
    provenance: DiscoveryProvenance, bounded: str, truncated: bool
) -> DiscoveryProvenance:
    if not truncated or provenance.line_start is None or provenance.line_end is None:
        return provenance
    return DiscoveryProvenance(
        provenance.origin,
        provenance.revision,
        provenance.path,
        provenance.sha256,
        provenance.line_start,
        min(provenance.line_end, provenance.line_start + bounded.count("\n")),
    )


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    prefix = encoded[:max_bytes]
    while prefix:
        try:
            return prefix.decode("utf-8"), True
        except UnicodeDecodeError:
            prefix = prefix[:-1]
    return "", bool(encoded)
