from __future__ import annotations

import json
from dataclasses import replace

from agent._source_patch import (
    MAX_SOURCE_PATCHES,
    SourcePatchError,
    materialize_source_patch,
    parse_source_patch,
    source_patch_schema,
)
from agent.retry import CorrectiveDecision
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelControls,
    ModelFailureKind,
    ModelGateway,
    ModelRequest,
    ModelTurnResult,
    RawModelResponse,
    normalize_response,
)
from tools.onec import SourcePath

_PATCH_POLICY = (
    "For source corrective edits, return bounded exact-fragment patches instead of complete "
    "replacement files. Each edit must bind path + expected_sha256 to the supplied current "
    "source_context. Every old_fragment must normally be exact, non-empty and unique in that "
    "current source. The only exception is old_fragment=\"\" as the sole operation when the "
    "supplied current source is empty; use that SHA-bound form only to initialize that empty "
    "authorized file. Preserve unrelated bytes/text by returning only localized operations. For "
    "insertion into non-empty source, replace a unique anchor with that same anchor plus the "
    "inserted text. Never use a patch to expand mutation authority or replay a patch after the "
    "source hash changes."
)
_INTERNAL_TRANSLATED_OUTPUT_CHARS = 262_144


class RepairPatchModelGateway:
    """Use compact provider output for repair while preserving RetryController's edit contract."""

    def __init__(self, inner: ModelGateway) -> None:
        self._inner = inner

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        if not request.request_id.startswith("repair-"):
            return await self._inner.invoke(request, controls)
        try:
            source_context = _repair_sources(request)
            patch_request = _patch_request(request)
        except (TypeError, ValueError) as exc:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.CONFIGURATION,
                message=f"repair patch request composition failed: {exc}",
                duration_seconds=0.0,
            )
        result = await self._inner.invoke(patch_request, controls)
        if not result.succeeded:
            return result
        try:
            translated = _translate_patch_output(result, source_context)
            internal_request = ModelRequest(
                request_id=request.request_id,
                segments=request.segments,
                tools=request.tools,
                output_schema=request.output_schema,
                budget=replace(
                    request.budget,
                    max_structured_output_chars=_INTERNAL_TRANSLATED_OUTPUT_CHARS,
                ),
                schema_version=request.schema_version,
            )
            assert result.finish_reason is not None
            return normalize_response(
                internal_request,
                RawModelResponse(
                    result.finish_reason,
                    structured_output_json=translated,
                    usage=result.usage,
                    provider_request_id=result.provider_request_id,
                ),
                duration_seconds=result.duration_seconds,
            )
        except (KeyError, TypeError, ValueError, SourcePatchError) as exc:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.MALFORMED_OUTPUT,
                message=f"invalid repair source patch: {exc}",
                duration_seconds=result.duration_seconds,
                finish_reason=result.finish_reason,
                usage=result.usage,
                provider_request_id=result.provider_request_id,
            )


def _patch_request(request: ModelRequest) -> ModelRequest:
    segments = tuple(
        replace(item, content=f"{item.content}\n\n{_PATCH_POLICY}")
        if item.segment_id == "repair-policy"
        else item
        for item in request.segments
    )
    if segments == request.segments:
        raise ValueError("repair request lacks repair-policy segment")
    added_chars = sum(
        len(after.content) - len(before.content)
        for before, after in zip(request.segments, segments, strict=True)
    )
    largest = max(len(item.content) + len(item.provenance or "") for item in segments)
    budget = replace(
        request.budget,
        max_total_chars=request.budget.max_total_chars + added_chars,
        max_segment_chars=max(request.budget.max_segment_chars, largest),
        max_structured_output_chars=min(request.budget.max_structured_output_chars, 32_768),
    )
    return ModelRequest(
        request_id=request.request_id,
        segments=segments,
        tools=request.tools,
        output_schema=_corrective_patch_schema(),
        budget=budget,
        schema_version=request.schema_version,
    )


def _repair_sources(request: ModelRequest) -> dict[str, tuple[str, str]]:
    segment = next((item for item in request.segments if item.segment_id == "repair-state"), None)
    if segment is None:
        raise ValueError("repair request lacks repair-state segment")
    payload = json.loads(segment.content)
    if not isinstance(payload, dict):
        raise TypeError("repair-state payload must be an object")
    raw_sources = payload.get("source_context")
    if not isinstance(raw_sources, list):
        raise TypeError("repair-state source_context must be an array")
    result: dict[str, tuple[str, str]] = {}
    for item in raw_sources:
        if not isinstance(item, dict):
            raise TypeError("repair source_context item must be an object")
        if set(item) != {"path", "sha256", "content"}:
            raise ValueError("repair source_context item contains unexpected fields")
        path = item["path"]
        digest = item["sha256"]
        content = item["content"]
        if not isinstance(path, str) or not isinstance(digest, str) or not isinstance(content, str):
            raise TypeError("repair source_context path/sha256/content must be strings")
        canonical = SourcePath(path).value
        if canonical in result:
            raise ValueError("repair source_context contains duplicate paths")
        result[canonical] = (digest, content)
    return result


def _translate_patch_output(
    result: ModelTurnResult,
    sources: dict[str, tuple[str, str]],
) -> str:
    payload_json = result.structured_output_json
    if payload_json is None:
        raise ValueError("successful repair patch result lacks structured output")
    payload = json.loads(payload_json)
    if not isinstance(payload, dict):
        raise TypeError("repair patch output must be an object")
    raw_edits = payload.get("edits")
    if not isinstance(raw_edits, list):
        raise TypeError("repair patch edits must be an array")
    if len(raw_edits) > MAX_SOURCE_PATCHES:
        raise ValueError("repair patch output exceeds patch count bound")
    edits: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for item in raw_edits:
        patch = parse_source_patch(item)
        if patch.path.value in seen_paths:
            raise ValueError("repair patch output contains duplicate source paths")
        seen_paths.add(patch.path.value)
        source = sources.get(patch.path.value)
        if source is None:
            raise ValueError("repair patch is outside current plan-authorized source context")
        digest, content = source
        edit = materialize_source_patch(
            patch,
            current_sha256=digest,
            current_content=content,
        )
        edits.append(
            {
                "path": edit.path.value,
                "expected_sha256": edit.expected_sha256,
                "content": edit.content,
            }
        )
    legacy = dict(payload)
    legacy["edits"] = edits
    return json.dumps(legacy, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _corrective_patch_schema() -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "decision",
                JsonSchema(
                    JsonType.STRING,
                    enum_values=(
                        CorrectiveDecision.RETRY.value,
                        CorrectiveDecision.REPLAN.value,
                        CorrectiveDecision.NEEDS_HUMAN.value,
                        CorrectiveDecision.UNSUPPORTED.value,
                        CorrectiveDecision.STOP_FAILED.value,
                    ),
                ),
            ),
            JsonProperty("diagnosis", JsonSchema(JsonType.STRING, max_length=2000)),
            JsonProperty("justification", JsonSchema(JsonType.STRING, max_length=2000)),
            JsonProperty(
                "evidence_ids",
                JsonSchema(
                    JsonType.ARRAY,
                    items=JsonSchema(JsonType.STRING, max_length=256),
                    max_items=32,
                ),
            ),
            JsonProperty(
                "edits",
                JsonSchema(
                    JsonType.ARRAY,
                    items=source_patch_schema(),
                    max_items=MAX_SOURCE_PATCHES,
                ),
            ),
            JsonProperty("verification_only", JsonSchema(JsonType.BOOLEAN)),
        ),
    )


__all__ = ["RepairPatchModelGateway"]
