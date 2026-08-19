from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, cast

from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionRequest,
    MetadataInspectionTools,
    MetadataMember,
)
from tools.model import ToolCallIntent
from tools.onec import (
    CapabilityName,
    ConfigurationTarget,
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

_READ_ONLY_FOLLOW_UPS = frozenset(
    {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
    }
)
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
    elif call.name is CapabilityName.READ_TEXT:
        path = _source_path_argument(args, "path")
        read_result = await tools.read_text(path, controls)
        payload = _read_payload(read_result, max_chars=max_chars)
        provenance = f"read_text:{path.value}"
        if read_result.succeeded and read_result.value is not None:
            refs.update(_path_refs(read_result.value.path))
        cancelled = read_result.status is OperationStatus.CANCELLED
    else:
        request = _metadata_request_argument(args, "target")
        inspection_result = await cast(MetadataInspectionTools, tools).inspect_metadata(
            request,
            controls,
        )
        payload = _metadata_payload(inspection_result)
        provenance = f"inspect_metadata:{request.target.reference}"
        if inspection_result.succeeded and inspection_result.value is not None:
            inspection = inspection_result.value
            provenance += (
                f":{inspection.provenance.source_revision}:"
                f"{inspection.provenance.source_sha256}"
            )
            refs.add(inspection.target.reference)
            refs.add(inspection.provenance.source_path.value)
            refs.update(item.source_path.value for item in inspection.modules)
        cancelled = inspection_result.status is OperationStatus.CANCELLED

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
    _attach_failure(payload, result)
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
    _attach_failure(payload, result)
    if result.value is not None:
        snapshot = result.value
        payload["snapshot"] = {
            "path": snapshot.path.value,
            "sha256": snapshot.sha256,
            "content": snapshot.content[:max_chars],
        }
    return payload


def _metadata_payload(result: OperationResult[MetadataInspection]) -> dict[str, object]:
    payload: dict[str, object] = {"status": result.status.value}
    _attach_failure(payload, result)
    if result.diagnostics:
        payload["diagnostics"] = [
            {"code": item.code, "message": item.message}
            for item in result.diagnostics
        ]
    inspection = result.value
    if inspection is None:
        return payload
    payload["inspection"] = {
        "target": inspection.target.reference,
        "kind": inspection.object_kind.value,
        "ownership": inspection.ownership.value,
        "provenance": {
            "path": inspection.provenance.source_path.value,
            "revision": inspection.provenance.source_revision,
            "sha256": inspection.provenance.source_sha256,
        },
        "attributes": [_member_payload(item) for item in inspection.attributes],
        "tabular_sections": [
            {
                "name": section.name,
                "attributes": [_member_payload(item) for item in section.attributes],
                "omitted_attribute_count": section.omitted_attribute_count,
            }
            for section in inspection.tabular_sections
        ],
        "dimensions": [_member_payload(item) for item in inspection.dimensions],
        "resources": [_member_payload(item) for item in inspection.resources],
        "forms": list(inspection.forms),
        "modules": [
            {
                "name": item.name,
                "path": item.source_path.value,
                "sha256": item.source_sha256,
            }
            for item in inspection.modules
        ],
        "register": {
            "periodicity": inspection.periodicity,
            "write_mode": inspection.write_mode,
            "register_type": inspection.register_type,
            "recorders": list(inspection.recorders),
        },
        "common_module_execution": (
            None
            if inspection.common_module_execution is None
            else {
                "global": inspection.common_module_execution.global_,
                "client_managed_application": (
                    inspection.common_module_execution.client_managed_application
                ),
                "server": inspection.common_module_execution.server,
                "external_connection": inspection.common_module_execution.external_connection,
                "client_ordinary_application": (
                    inspection.common_module_execution.client_ordinary_application
                ),
                "server_call": inspection.common_module_execution.server_call,
                "privileged": inspection.common_module_execution.privileged,
                "return_values_reuse": inspection.common_module_execution.return_values_reuse,
            }
        ),
        "truncated": inspection.truncated,
        "omitted_member_count": inspection.omitted_member_count,
    }
    return payload


def _member_payload(item: MetadataMember) -> dict[str, object]:
    return {
        "name": item.name,
        "kind": item.kind.value,
        "type": item.type_summary,
    }


def _attach_failure(payload: dict[str, object], result: OperationResult[Any]) -> None:
    if result.failure is not None:
        payload["failure"] = {
            "kind": result.failure.kind.value,
            "message": result.failure.message,
            "retryability": result.failure.retryability.value,
        }


def _path_refs(path: SourcePath) -> set[str]:
    refs = {path.value}
    _, target = resolve_source_resource(path)
    if target is not None:
        refs.add(target.reference)
    return refs


def _metadata_request_argument(
    args: dict[str, object],
    name: str,
) -> MetadataInspectionRequest:
    raw = args.get(name)
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise PlannerValidationError(f"planner tool argument {name!r} must be an object")
    if set(raw) != {"object_type", "name"}:
        raise PlannerValidationError(
            f"planner tool argument {name!r} requires exactly object_type and name"
        )
    object_type = raw.get("object_type")
    object_name = raw.get("name")
    if not isinstance(object_type, str) or not isinstance(object_name, str):
        raise PlannerValidationError(
            f"planner tool argument {name!r} object_type/name must be strings"
        )
    try:
        return MetadataInspectionRequest(ConfigurationTarget(object_type, object_name))
    except ValueError as exc:
        raise PlannerValidationError(
            f"planner tool argument {name!r} is not a valid top-level metadata target"
        ) from exc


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
