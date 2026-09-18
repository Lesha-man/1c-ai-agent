from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, cast

from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionRequest,
    MetadataInspectionTools,
    MetadataMember,
    MetadataOwnership,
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
from tools.runtime_diagnostics import (
    EventLogResult,
    OneCRuntimeDiagnostics,
    ReadOnlyQueryResult,
    event_log_request_from_arguments,
    read_only_query_request_from_arguments,
)

from ._planner_context import FollowUpEvidence
from ._planner_types import PlannerValidationError
from .discovery import resolve_source_resource

_READ_ONLY_FOLLOW_UPS = frozenset(
    {
        CapabilityName.SEARCH_CODE,
        CapabilityName.READ_TEXT,
        CapabilityName.INSPECT_METADATA,
        CapabilityName.READ_ONLY_QUERY,
        CapabilityName.READ_EVENT_LOG,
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
    semantically_truncated = False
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
    elif call.name is CapabilityName.INSPECT_METADATA:
        request = _metadata_request_argument(args, "target")
        inspection_result = await cast(MetadataInspectionTools, tools).inspect_metadata(
            request,
            controls,
        )
        payload = _metadata_payload(inspection_result)
        ownership_hint = "any" if request.ownership is None else request.ownership.value
        provenance = f"inspect_metadata:{request.target.reference}:{ownership_hint}"
        if inspection_result.succeeded and inspection_result.value is not None:
            inspection = inspection_result.value
            semantically_truncated = inspection.truncated
            provenance += (
                f":{inspection.ownership.value}:{inspection.provenance.source_revision}:"
                f"{inspection.provenance.source_sha256}"
            )
            refs.add(inspection.target.reference)
            refs.add(inspection.provenance.source_path.value)
            refs.update(item.source_path.value for item in inspection.modules)
        cancelled = inspection_result.status is OperationStatus.CANCELLED
    elif call.name is CapabilityName.READ_ONLY_QUERY:
        query_result = await cast(OneCRuntimeDiagnostics, tools).read_only_query(
            read_only_query_request_from_arguments(args),
            controls,
        )
        payload = _query_diagnostic_payload(query_result)
        payload["semantic_request"] = args
        request_sha256 = _semantic_request_sha256(args)
        provenance = f"read_only_query:request-sha256={request_sha256}"
        if query_result.succeeded and query_result.value is not None:
            semantically_truncated = query_result.value.truncated
            provenance += (
                f":{query_result.value.backend.backend_id}:{query_result.value.backend.revision}"
            )
        cancelled = query_result.status is OperationStatus.CANCELLED
    else:
        event_result = await cast(OneCRuntimeDiagnostics, tools).read_event_log(
            event_log_request_from_arguments(args),
            controls,
        )
        payload = _event_log_payload(event_result)
        payload["semantic_request"] = args
        request_sha256 = _semantic_request_sha256(args)
        provenance = f"read_event_log:request-sha256={request_sha256}"
        if event_result.succeeded and event_result.value is not None:
            semantically_truncated = event_result.value.truncated
            provenance += (
                f":{event_result.value.backend.backend_id}:{event_result.value.backend.revision}"
            )
        cancelled = event_result.status is OperationStatus.CANCELLED

    evidence_id = f"followup-{call.call_id}"
    payload["evidence_id"] = evidence_id
    bounded, context_truncated = _bounded_payload_with_truncation(
        payload,
        max_chars=max_chars,
    )
    if semantically_truncated or context_truncated:
        refs.clear()
    evidence = FollowUpEvidence(
        segment_id=evidence_id,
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


def _query_diagnostic_payload(
    result: OperationResult[ReadOnlyQueryResult],
) -> dict[str, object]:
    payload: dict[str, object] = {"status": result.status.value}
    _attach_failure(payload, result)
    value = result.value
    if value is not None:
        payload["query"] = {
            "backend": value.backend.to_dict(),
            "columns": [item.name for item in value.columns],
            "rows": [
                [
                    {
                        "kind": cell.kind.value,
                        "text": cell.text,
                        "truncated": cell.truncated,
                        "full_sha256": cell.full_sha256,
                    }
                    for cell in row.cells
                ]
                for row in value.rows
            ],
            "truncated": value.truncated,
            "truncation_reasons": list(value.truncation_reasons),
        }
    return payload


def _event_log_payload(
    result: OperationResult[EventLogResult],
) -> dict[str, object]:
    payload: dict[str, object] = {"status": result.status.value}
    _attach_failure(payload, result)
    value = result.value
    if value is not None:
        payload["event_log"] = {
            "backend": value.backend.to_dict(),
            "records": [
                {
                    "moment": item.moment.isoformat(),
                    "level": None if item.level is None else item.level.value,
                    "event_name": item.event_name,
                    "application_name": item.application_name,
                    "user": item.user,
                    "session": item.session,
                    "transaction_status": (
                        None if item.transaction_status is None else item.transaction_status.value
                    ),
                    "metadata": item.metadata,
                    "comment": item.comment,
                    "data": item.data,
                    "text_truncated": item.text_truncated,
                }
                for item in value.records
            ],
            "truncated": value.truncated,
            "truncation_reasons": list(value.truncation_reasons),
        }
    return payload


def _metadata_payload(result: OperationResult[MetadataInspection]) -> dict[str, object]:
    payload: dict[str, object] = {"status": result.status.value}
    _attach_failure(payload, result)
    if result.diagnostics:
        payload["diagnostics"] = [
            {"code": item.code, "message": item.message} for item in result.diagnostics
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
                "owner": item.owner,
                "identity": item.identity,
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


def _semantic_request_sha256(arguments: dict[str, object]) -> str:
    canonical = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _attach_failure(payload: dict[str, object], result: OperationResult[Any]) -> None:
    if result.failure is not None:
        payload["failure"] = {
            "kind": result.failure.kind.value,
            "message": result.failure.message,
            "retryability": result.failure.retryability.value,
        }


def _bounded_payload(payload: dict[str, object], *, max_chars: int) -> str:
    content, _ = _bounded_payload_with_truncation(payload, max_chars=max_chars)
    return content


def _bounded_payload_with_truncation(
    payload: dict[str, object],
    *,
    max_chars: int,
) -> tuple[str, bool]:
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content) <= max_chars:
        return content, False
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    evidence_id = payload.get("evidence_id")
    prefix_chars = max_chars
    while prefix_chars >= 0:
        bounded_payload: dict[str, object] = {
            "context_truncated": True,
            "full_payload_sha256": digest,
            "payload_prefix": content[:prefix_chars],
        }
        if isinstance(evidence_id, str):
            bounded_payload["evidence_id"] = evidence_id
        bounded = json.dumps(
            bounded_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(bounded) <= max_chars:
            return bounded, True
        prefix_chars -= max(1, len(bounded) - max_chars)
    raise PlannerValidationError("planner follow-up budget cannot encode truncation metadata")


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
    required = {"object_type", "name"}
    allowed = {*required, "ownership"}
    if not required.issubset(raw) or not set(raw).issubset(allowed):
        raise PlannerValidationError(
            f"planner tool argument {name!r} requires object_type/name and optional ownership"
        )
    object_type = raw.get("object_type")
    object_name = raw.get("name")
    if not isinstance(object_type, str) or not isinstance(object_name, str):
        raise PlannerValidationError(
            f"planner tool argument {name!r} object_type/name must be strings"
        )
    ownership: MetadataOwnership | None = None
    ownership_raw = raw.get("ownership")
    if ownership_raw is not None:
        if not isinstance(ownership_raw, str):
            raise PlannerValidationError(
                f"planner tool argument {name!r} ownership must be a string"
            )
        try:
            ownership = MetadataOwnership(ownership_raw)
        except ValueError as exc:
            raise PlannerValidationError(
                f"planner tool argument {name!r} ownership must be base or extension"
            ) from exc
    try:
        return MetadataInspectionRequest(
            ConfigurationTarget(object_type, object_name),
            ownership,
        )
    except (TypeError, ValueError) as exc:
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
