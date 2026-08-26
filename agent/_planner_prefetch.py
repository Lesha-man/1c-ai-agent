from __future__ import annotations

import json
from pathlib import PurePosixPath

from tools.model import (
    ModelFinishReason,
    ModelRequest,
    RawModelResponse,
    RawToolCall,
    ToolCallIntent,
    normalize_response,
)
from tools.onec import CapabilityName

from ._planner_types import PlannerValidationError
from .discovery import DiscoveryBundle

_BROAD_SOURCE_NAMES = frozenset({"configuration.xml", "configdumpinfo.xml"})


def select_prefetch_call(
    discovery: DiscoveryBundle,
    available_capabilities: frozenset[CapabilityName],
) -> RawToolCall | None:
    """Select at most one deterministic, read-only prefetch from strong discovery evidence."""

    if discovery.truncated or discovery.unresolved_questions or not discovery.candidates:
        return None
    candidate = discovery.candidates[0]
    if candidate.ambiguous or candidate.dependency_depth != 0:
        return None
    if any(
        other.dependency_depth == 0
        and not other.ambiguous
        and other.score >= candidate.score
        for other in discovery.candidates[1:]
    ):
        return None

    path = candidate.source_path.value
    name = PurePosixPath(path).name.casefold()
    if name in _BROAD_SOURCE_NAMES:
        return None

    target = candidate.target
    if (
        target is not None
        and not target.child_path
        and path.casefold().endswith(".xml")
        and CapabilityName.INSPECT_METADATA in available_capabilities
    ):
        arguments = {
            "target": {
                "object_type": target.object_type,
                "name": target.name,
            }
        }
        return RawToolCall(
            "prefetch-metadata-1",
            CapabilityName.INSPECT_METADATA.value,
            _canonical_arguments(arguments),
        )

    if (
        path.casefold().endswith(".bsl")
        and CapabilityName.READ_TEXT in available_capabilities
    ):
        return RawToolCall(
            "prefetch-source-1",
            CapabilityName.READ_TEXT.value,
            _canonical_arguments({"path": path}),
        )
    return None


def validated_prefetch_intent(
    request: ModelRequest,
    call: RawToolCall,
) -> ToolCallIntent:
    """Validate deterministic prefetch through the public model tool-schema boundary."""

    result = normalize_response(
        request,
        RawModelResponse(
            ModelFinishReason.TOOL_CALLS,
            tool_calls=(call,),
        ),
        duration_seconds=0.0,
    )
    if not result.succeeded:
        failure = result.failure
        detail = "unknown validation failure" if failure is None else failure.message
        raise PlannerValidationError(
            f"planner deterministic prefetch validation failed: {detail}"
        )
    if len(result.tool_calls) != 1:
        raise PlannerValidationError(
            "planner deterministic prefetch did not produce exactly one validated read-only call"
        )
    return result.tool_calls[0]


def _canonical_arguments(payload: dict[str, object]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


__all__ = ["select_prefetch_call", "validated_prefetch_intent"]
