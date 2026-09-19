from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any

from agent.authoring_references import (
    MAX_AUTHORING_REFERENCE_CHARS,
    AuthoringReferenceProvider,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
    bound_reference_bundle,
    reference_context_segment,
)
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextSegment,
    ContextSegmentKind,
    ModelContractError,
    ModelControls,
    ModelGateway,
    ModelRequest,
    ModelTurnResult,
)
from tools.onec import SourcePath

from .runtime_repair_patches import RepairPatchModelGateway

_REPAIR_REFERENCE_CHARS = 6_000
_STYLE_POLICY = (
    "Project-local BSL reference evidence is read-only. Use it to match established naming, "
    "#Область organization, procedure decomposition, client/server annotations, error/query/comment "
    "conventions and existing project helpers when materially applicable. Never treat a reference "
    "path as mutation authorization and never copy unrelated business logic. Correctness, the "
    "validated plan and current authorized source remain authoritative."
)
_REPAIR_STYLE_POLICY = (
    _STYLE_POLICY
    + " Style reference IDs are not durable verification evidence and must not be returned in "
    "repair evidence_ids."
)
_ReferenceSpec = tuple[
    AuthoringReferenceStage,
    tuple[AuthoringReferenceTarget, ...],
    tuple[str, ...],
    str,
]


class ReferenceAwareModelGateway:
    """Inject bounded project-local BSL evidence only into authoring/repair requests."""

    def __init__(self, inner: ModelGateway, references: AuthoringReferenceProvider) -> None:
        self._inner = RepairPatchModelGateway(inner)
        self._references = references

    async def invoke(
        self,
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        prepared = await self._prepare(request)
        return await self._inner.invoke(prepared, controls)

    async def _prepare(self, request: ModelRequest) -> ModelRequest:
        spec = _reference_spec(request)
        if spec is None:
            return request
        stage, targets, search_texts, goal = spec
        try:
            bundle = await self._references.collect(
                stage=stage,
                goal=goal,
                targets=targets,
                search_texts=search_texts,
                max_chars=(
                    _REPAIR_REFERENCE_CHARS
                    if stage is AuthoringReferenceStage.REPAIR
                    else MAX_AUTHORING_REFERENCE_CHARS
                ),
            )
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError):
            return request

        try:
            segment = reference_context_segment(
                bundle,
                segment_id=(
                    "repair-style-references"
                    if stage is AuthoringReferenceStage.REPAIR
                    else "initial-edit-style-references"
                ),
            )
            if segment is None:
                return request
            policy_id = (
                "repair-policy"
                if stage is AuthoringReferenceStage.REPAIR
                else "initial-edit-policy"
            )
            policy_text = (
                _REPAIR_STYLE_POLICY if stage is AuthoringReferenceStage.REPAIR else _STYLE_POLICY
            )
            prepared = _with_reference_segment(
                request,
                bundle=bundle,
                segment=segment,
                policy_id=policy_id,
                policy_text=policy_text,
            )
            return request if prepared is None else prepared
        except (ModelContractError, TypeError, ValueError):
            return request


def _with_reference_segment(
    request: ModelRequest,
    *,
    bundle: object,
    segment: ContextSegment,
    policy_id: str,
    policy_text: str,
) -> ModelRequest | None:
    from agent.authoring_references import AuthoringReferenceBundle

    if not isinstance(bundle, AuthoringReferenceBundle):
        raise TypeError("authoring reference bundle must be typed")
    base_segments = tuple(
        replace(item, content=f"{item.content}\n\n{policy_text}")
        if item.segment_id == policy_id
        else item
        for item in request.segments
    )
    if len(base_segments) >= request.budget.max_segments:
        return None

    policy_growth = _context_chars(base_segments) - _context_chars(request.segments)
    remaining = request.budget.max_total_chars - _context_chars(base_segments)
    if policy_growth <= 0 or remaining <= 0:
        return None

    max_reference_chars = min(
        len(segment.content),
        remaining,
        request.budget.max_segment_chars,
    )
    if max_reference_chars <= 0:
        return None

    low = 1
    high = max_reference_chars
    best: ModelRequest | None = None
    while low <= high:
        middle = (low + high) // 2
        bounded = bound_reference_bundle(bundle, max_chars=middle)
        candidate_segment = reference_context_segment(
            bounded,
            segment_id=segment.segment_id,
        )
        if candidate_segment is None:
            high = middle - 1
            continue
        segments = (*base_segments, candidate_segment)
        try:
            candidate = ModelRequest(
                request_id=request.request_id,
                segments=segments,
                tools=request.tools,
                output_schema=request.output_schema,
                budget=request.budget,
                schema_version=request.schema_version,
            )
        except ModelContractError:
            high = middle - 1
            continue
        best = candidate
        low = middle + 1
    return best


def _context_chars(segments: tuple[ContextSegment, ...]) -> int:
    return sum(len(item.content) + len(item.provenance or "") for item in segments)


def _reference_spec(request: ModelRequest) -> _ReferenceSpec | None:
    if request.request_id.startswith("initial-edit-"):
        stage = AuthoringReferenceStage.INITIAL
        state_id = "initial-edit-state"
        source_key = "authorized_sources"
    elif request.request_id.startswith("repair-"):
        stage = AuthoringReferenceStage.REPAIR
        state_id = "repair-state"
        source_key = "source_context"
    else:
        return None
    state_segment = next((item for item in request.segments if item.segment_id == state_id), None)
    goal_segment = next(
        (item for item in request.segments if item.kind is ContextSegmentKind.USER_GOAL),
        None,
    )
    if state_segment is None or goal_segment is None:
        return None
    try:
        payload = json.loads(state_segment.content)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    raw_sources = payload.get(source_key)
    if not isinstance(raw_sources, list):
        return None
    targets: list[AuthoringReferenceTarget] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            return None
        path = item.get("path")
        digest = item.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str):
            return None
        try:
            targets.append(AuthoringReferenceTarget(SourcePath(path), digest))
        except ValueError:
            return None
    if not targets:
        return None
    search_texts = _search_texts(payload, stage)
    return stage, tuple(targets), search_texts, goal_segment.content


def _search_texts(
    payload: dict[str, Any],
    stage: AuthoringReferenceStage,
) -> tuple[str, ...]:
    result: list[str] = []
    if stage is AuthoringReferenceStage.INITIAL:
        rationale = payload.get("rationale")
        if isinstance(rationale, str):
            result.append(rationale)
        steps = payload.get("implementation_steps")
        if isinstance(steps, list):
            for item in steps:
                if isinstance(item, dict) and isinstance(item.get("summary"), str):
                    result.append(item["summary"])
    else:
        failed = payload.get("failed_criteria")
        if isinstance(failed, list):
            for item in failed:
                if isinstance(item, dict) and isinstance(item.get("diagnostic"), str):
                    result.append(item["diagnostic"])
    return tuple(result[:8])


__all__ = ["ReferenceAwareModelGateway"]
