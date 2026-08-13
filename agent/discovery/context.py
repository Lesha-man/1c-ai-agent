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
    source_exhausted = False

    for candidate in ranked:
        content = snapshots.get(candidate.source_path.value)
        if content is None:
            continue
        for excerpt, line_start, line_end in source_windows(
            content,
            candidate.lines,
            budget.context_lines,
        ):
            bounded, was_truncated = state.bound(excerpt)
            if bounded is None:
                truncation.add("context-budget")
                source_exhausted = True
                break
            if was_truncated:
                line_end = min(line_end, line_start + bounded.count("\n"))
            provenance = DiscoveryProvenance(
                source_origin,
                source_revision,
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
        provenance = _bounded_external_provenance(
            external.provenance,
            bounded,
            was_truncated,
        )
        snippets.append(
            DiscoverySnippet(
                snippet_id(provenance, bounded),
                external.kind,
                bounded,
                provenance,
                external.reason,
                truncated=was_truncated,
            )
        )
        if was_truncated:
            truncation.add("snippet-byte-or-token-budget")

    return tuple(snippets), state.used_bytes, state.used_tokens


def source_windows(
    content: str,
    lines: set[int],
    context: int,
) -> tuple[tuple[str, int, int], ...]:
    split = content.splitlines()
    if not split:
        return ((content, 1, 1),)
    if not lines:
        end = min(len(split), max(1, context * 2 + 1))
        return (("\n".join(split[:end]), 1, end),)

    clamped = sorted({min(max(line, 1), len(split)) for line in lines})
    intervals: list[tuple[int, int]] = []
    for line in clamped:
        start = max(1, line - context)
        end = min(len(split), line + context)
        if intervals and start <= intervals[-1][1] + 1:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], end))
        else:
            intervals.append((start, end))

    return tuple(
        ("\n".join(split[start - 1 : end]), start, end)
        for start, end in intervals
    )


def source_excerpt(
    content: str,
    lines: set[int],
    context: int,
) -> tuple[str, int, int]:
    return source_windows(content, lines, context)[0]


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


def _bounded_external_provenance(
    provenance: DiscoveryProvenance,
    bounded: str,
    truncated: bool,
) -> DiscoveryProvenance:
    if not truncated or provenance.line_start is None or provenance.line_end is None:
        return provenance
    return DiscoveryProvenance(
        provenance.origin,
        provenance.revision,
        provenance.path,
        provenance.sha256,
        provenance.line_start,
        min(
            provenance.line_end,
            provenance.line_start + bounded.count("\n"),
        ),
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
