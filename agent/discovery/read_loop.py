from __future__ import annotations

import hashlib

from tools.onec import OneCTools, OperationControls, OperationStatus

from .dependency_lookup import DependencyCache, expand_content_dependencies
from .failures import failure_question, record_operation_failure
from .model import DiscoveryBudget, DiscoveryFailure
from .ranking import CandidateAccumulator
from .resolution import member_definition_lines


async def read_and_expand(
    tools: OneCTools,
    selected: dict[str, CandidateAccumulator],
    pending: list[CandidateAccumulator],
    budget: DiscoveryBudget,
    controls: OperationControls,
    failures: list[DiscoveryFailure],
    unresolved: set[str],
    truncation: set[str],
) -> tuple[dict[str, str], dict[str, str], bool]:
    snapshots: dict[str, str] = {}
    digests: dict[str, str] = {}
    processed: set[str] = set()
    dependency_queries = 0
    dependency_cache: DependencyCache = {}

    while pending:
        pending.sort(
            key=lambda candidate: (
                candidate.dependency_depth,
                -candidate.score,
                candidate.source_path.value.casefold(),
            )
        )
        candidate = pending.pop(0)
        key = candidate.source_path.value
        if key in processed:
            continue
        processed.add(key)

        read = await tools.read_text(candidate.source_path, controls)
        if read.status is not OperationStatus.SUCCEEDED or read.value is None:
            failure, cancelled = record_operation_failure(
                failures,
                truncation,
                budget,
                candidate.source_path.value,
                read,
            )
            unresolved.add(failure_question("read", candidate.source_path.value, failure))
            if cancelled:
                return snapshots, digests, True
            continue

        content = read.value.content
        snapshots[key] = content
        digests[key] = read.value.sha256 or hashlib.sha256(content.encode("utf-8")).hexdigest()
        if candidate.dependency_members:
            candidate.lines.update(member_definition_lines(content, candidate.dependency_members))

        if (
            candidate.dependency_depth >= budget.max_dependency_depth
            or not candidate.source_path.value.endswith(".bsl")
        ):
            continue

        dependency_queries, cancelled = await expand_content_dependencies(
            tools,
            candidate,
            content,
            selected,
            pending,
            snapshots,
            dependency_cache,
            dependency_queries,
            budget,
            controls,
            failures,
            unresolved,
            truncation,
        )
        if cancelled:
            return snapshots, digests, True

    return snapshots, digests, False
