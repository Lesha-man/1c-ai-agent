from __future__ import annotations

import json
from dataclasses import dataclass

from tools.model import ToolCallIntent
from tools.onec import (
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationStatus,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)

from ._planner_context import FollowUpEvidence
from ._planner_types import PlannerValidationError
from .discovery import resolve_source_resource

_READ_ONLY_FOLLOW_UPS = frozenset({CapabilityName.SEARCH_CODE, CapabilityName.READ_TEXT})
_MAX_SEARCH_MATCHES = 32
_MAX_SEARCH_EXCERPT_CHARS = 1024


@dataclass(frozen=True, slots=True)
class FollowUpResult:
    evidence: FollowUpEvidence
    chars: int
    cancelled: bool


async def execute_follow_up(
    tools: OneCTools,
    call: ToolCallIntent,
    controls: OperationControls,
    *,
    max_chars: int,
) -> FollowUpResult:
    if max_chars <= 0:
        raise PlannerValidationError("planner follow-up evidence budget is exhausted")
    if call.name not in _READ_ONLY_FOLLOW_UPS:
        raise PlannerValidationError(
            f"planning rejected mutating or unsupported model tool call: {call.name.value}"
        )

    args = call.arguments()
    refs: set[str] = set()
    if call.name is CapabilityName.SEARCH_CODE:
        query = _string_argument(args, "query")
        search_result = await tools.search_code(query, controls)
        payload = _search_payload(search_result)
        provenance = f"search_code:{query}"
        if search_result.succeeded and search_result.value is not None:
            for match in search_result.value[:_MAX_SEARCH_MATCHES]:
                refs.update(_path_refs(match.path))
        cancelled = search_result.status is OperationStatus.CANCELLED
    else:
        path = _source_path_argument(args, "path")
        read_result = await tools.read_text(path, controls)
        payload = _read_payload(read_result, max_chars=max_chars)
        provenance = f"read_text:{path.value}"
        if read_result.succeeded and read_result.value is not None:
            refs.update(_path_refs(read_result.value.path))
        cancelled = read_result.status is OperationStatus.CANCELLED

    content = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    bounded = content[:max_chars]
    evidence = FollowUpEvidence(
        segment_id=f"followup-{call.call_id}",
        content=bounded,
        provenance=provenance,
        resource_refs=tuple(sorted(refs)),
    )
    return FollowUpResult(
        evidence=evidence,
        chars=len(bounded),
        cancelled=cancelled,
    )


def _search_payload(
    result: OperationResult[tuple[SearchMatch, ...]],
) -> dict[str, object]:
    payload: dict[str, object] = {"status": result.status.value}
    if result.failure is not None:
        payload["failure"] = {
            "kind": result.failure.kind.value,
            "message": result.failure.message,
            "retryability": result.failure.retryability.value,
        }
    if result.value is not None:
        payload["matches"] = [
            {
                "path": item.path.value,
                "line": item.line,
                "excerpt": item.excerpt[:_MAX_SEARCH_EXCERPT_CHARS],
            }
            for item in result.value[:_MAX_SEARCH_MATCHES]
        ]
    return payload


def _read_payload(
    result: OperationResult[TextSnapshot],
    *,
    max_chars: int,
) -> dict[str, object]:
    payload: dict[str, object] = {"status": result.status.value}
    if result.failure is not None:
        payload["failure"] = {
            "kind": result.failure.kind.value,
            "message": result.failure.message,
            "retryability": result.failure.retryability.value,
        }
    if result.value is not None:
        snapshot = result.value
        payload["snapshot"] = {
            "path": snapshot.path.value,
            "sha256": snapshot.sha256,
            "content": snapshot.content[:max_chars],
        }
    return payload


def _path_refs(path: SourcePath) -> set[str]:
    refs = {path.value}
    _, target = resolve_source_resource(path)
    if target is not None:
        refs.add(target.reference)
    return refs


def _string_argument(args: dict[str, object], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str):
        raise PlannerValidationError(f"planner tool argument {name!r} must be a string")
    return value


def _source_path_argument(args: dict[str, object], name: str) -> SourcePath:
    value = _string_argument(args, name)
    try:
        return SourcePath(value)
    except ValueError as exc:
        raise PlannerValidationError(
            f"planner tool argument {name!r} must be a safe portable source path"
        ) from exc
