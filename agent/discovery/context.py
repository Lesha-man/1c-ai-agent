from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .candidate import CandidateAccumulator
from .model import (
    DiscoveryBudget,
    DiscoveryExternalContext,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)

_TOKEN_BYTES_ESTIMATE = 4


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
) -> tuple[tuple[DiscoverySnippet, ...], int, int]:
    state = ContextBudgetState(budget)
    snippets: list[DiscoverySnippet] = []

    # Authoritative source evidence is primary; optional help cannot starve it.
    for candidate in ranked:
        content = snapshots.get(candidate.source_path.value)
        if content is None:
            continue
        excerpt, line_start, line_end = source_excerpt(
            content,
            candidate.lines,
            budget.context_lines,
        )
        bounded, was_truncated = state.bound(excerpt)
        if bounded is None:
            truncation.add("context-budget")
            break
        if was_truncated:
            line_end = min(line_end, line_start + bounded.count("\n"))
        provenance = DiscoveryProvenance(
            origin=source_origin,
            revision=source_revision,
            path=candidate.source_path.value,
            sha256=digests[candidate.source_path.value],
            line_start=line_start,
            line_end=line_end,
        )
        snippets.append(
            DiscoverySnippet(
                snippet_id=snippet_id(provenance, bounded),
                kind=DiscoverySourceKind.SOURCE,
                text=bounded,
                provenance=provenance,
                reason=primary_reason(candidate),
                source_path=candidate.source_path,
                target=candidate.target,
                truncated=was_truncated,
            )
        )
        if was_truncated:
            truncation.add("snippet-byte-or-token-budget")

    for external in sorted(external_context, key=external_sort_key):
        bounded, was_truncated = state.bound(external.text)
        if bounded is None:
            truncation.add("context-budget")
            break
        snippets.append(
            DiscoverySnippet(
                snippet_id=snippet_id(external.provenance, bounded),
                kind=external.kind,
                text=bounded,
                provenance=external.provenance,
                reason=external.reason,
                truncated=was_truncated,
            )
        )
        if was_truncated:
            truncation.add("snippet-byte-or-token-budget")

    return tuple(snippets), state.used_bytes, state.used_tokens


def source_excerpt(
    content: str,
    lines: set[int],
    context: int,
) -> tuple[str, int, int]:
    split = content.splitlines()
    if not split:
        return content, 1, 1
    if not lines:
        end = min(len(split), max(1, context * 2 + 1))
        return "\n".join(split[:end]), 1, end
    start = max(1, min(lines) - context)
    end = min(len(split), max(lines) + context)
    return "\n".join(split[start - 1 : end]), start, end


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
    return sorted(candidate.reasons)[0] if candidate.reasons else "candidate-source"


def external_sort_key(item: DiscoveryExternalContext) -> tuple[str, str, str]:
    return item.kind.value, item.context_id, item.provenance.path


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
