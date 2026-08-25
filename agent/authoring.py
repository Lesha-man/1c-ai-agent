from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelControls,
    ModelFailure,
    ModelFailureKind,
    ModelGateway,
    ModelRequest,
)
from tools.onec import SourcePath
from tools.workspace import Workspace, WorkspaceError, WorkspacePath

from ._executor_types import SourceEdit
from ._planner_types import Plan, PlanChangeClass, PlannedResourceKind
from .state import TaskState, TaskStatus

_MAX_SOURCE_CHARS = 16_000
_MAX_CONTEXT_CHARS = 48_000
_MAX_EDITS = 12
_EDIT_KEYS = frozenset({"path", "expected_sha256", "content"})


@runtime_checkable
class _LogicalSourceReader(Protocol):
    def read_logical_bytes(self, path: WorkspacePath) -> bytes | None: ...


class InitialAuthoringDecision(StrEnum):
    SUCCEEDED = "succeeded"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class InitialAuthoringResult:
    decision: InitialAuthoringDecision
    edits: tuple[SourceEdit, ...]
    reason: str
    model_failure: ModelFailure | None = None


@dataclass(frozen=True, slots=True)
class _CurrentSource:
    path: SourcePath
    sha256: str
    content: str
    logical_base_sha256: str | None = None
    logical_base_content: str | None = None


class InitialEditAuthor:
    """Author the first concrete BSL edit from a validated provider-neutral plan."""

    def __init__(self, model: ModelGateway, workspace: Workspace) -> None:
        self._model = model
        self._workspace = workspace

    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        if state.status is not TaskStatus.EXECUTING:
            return _blocked("initial authoring requires executing TaskState")
        if state.task_id != plan.task_id or state.goal != plan.task_goal:
            return _blocked("TaskState and plan binding changed before initial authoring")
        if plan.change_class is PlanChangeClass.METADATA:
            return InitialAuthoringResult(
                InitialAuthoringDecision.SUCCEEDED,
                (),
                "typed metadata plans are authored by the injected MetadataTools executor",
            )
        if plan.change_class is PlanChangeClass.FORM:
            return InitialAuthoringResult(
                InitialAuthoringDecision.SUCCEEDED,
                (),
                "semantic form plans are authored by the injected FormTools executor",
            )
        if plan.change_class is not PlanChangeClass.CODE_ONLY:
            return _blocked(
                f"initial source authoring does not support {plan.change_class.value} plans"
            )
        try:
            sources = await self._read_sources(plan)
            context = _authoring_context(state, plan, sources)
            request = ModelRequest(
                request_id=f"initial-edit-{state.task_id}-{plan.revision}",
                segments=(
                    ContextSegment(
                        "initial-edit-policy",
                        ContextSegmentKind.SYSTEM_POLICY,
                        (
                            "Return the smallest complete implementation for the validated plan. "
                            "Edit only the supplied authorized BSL paths. Preserve unrelated code "
                            "and formatting. expected_sha256 must match the supplied current hash. "
                            "When logical_base_content is present it is read-only context only; "
                            "never use logical_base_sha256 as writable authorization. Do not invent "
                            "files, paths, verification results, tool results, or capabilities. "
                            "Return at least one material non-noop edit."
                        ),
                    ),
                    ContextSegment(
                        "initial-edit-state",
                        ContextSegmentKind.TASK_STATE,
                        context,
                        provenance="validated plan + current authorized workspace sources",
                    ),
                    ContextSegment(
                        "initial-edit-goal",
                        ContextSegmentKind.USER_GOAL,
                        state.goal,
                        provenance="durable task goal",
                    ),
                ),
                output_schema=_edit_schema(),
                budget=ContextBudget(
                    max_total_chars=64_000,
                    max_segment_chars=50_000,
                    max_segments=8,
                    max_output_schema_chars=12_000,
                    max_structured_output_chars=262_144,
                ),
            )
        except (UnicodeDecodeError, WorkspaceError, ValueError) as exc:
            return _blocked(f"initial authoring context unavailable: {exc}")

        result = await self._model.invoke(request, controls)
        if not result.succeeded or result.structured_output_json is None:
            failure = result.failure
            reason = "initial implementation model turn failed"
            if failure is not None:
                reason += f": {failure.kind.value}: {failure.message}"
                if failure.kind is ModelFailureKind.CANCELLED:
                    return InitialAuthoringResult(
                        InitialAuthoringDecision.CANCELLED,
                        (),
                        reason,
                        failure,
                    )
            return InitialAuthoringResult(
                InitialAuthoringDecision.BLOCKED,
                (),
                reason,
                failure,
            )
        try:
            payload = json.loads(result.structured_output_json)
            edits = _parse_edits(payload)
            _validate_edits(edits, sources)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            return _blocked(f"invalid initial implementation model output: {exc}")
        return InitialAuthoringResult(
            InitialAuthoringDecision.SUCCEEDED,
            edits,
            "initial implementation edits validated against current authorized sources",
        )

    async def _read_sources(self, plan: Plan) -> tuple[_CurrentSource, ...]:
        resources = tuple(
            item
            for item in plan.resources
            if item.mutating
            and item.kind is PlannedResourceKind.SOURCE_PATH
            and item.reference.casefold().endswith(".bsl")
        )
        if not resources:
            raise ValueError("code-only plan has no mutating BSL source resources")
        if len(resources) > _MAX_EDITS:
            raise ValueError("code-only plan exceeds initial authoring source bound")
        logical_reader = (
            self._workspace if isinstance(self._workspace, _LogicalSourceReader) else None
        )
        result: list[_CurrentSource] = []
        total_chars = 0
        for resource in resources:
            path = SourcePath(resource.reference)
            workspace_path = WorkspacePath(path.value)
            raw = await asyncio.to_thread(self._workspace.read_bytes, workspace_path)
            content = raw.decode("utf-8")
            if len(content) > _MAX_SOURCE_CHARS:
                raise ValueError(f"authorized source {path.value} exceeds authoring file bound")
            logical_raw = (
                None
                if logical_reader is None
                else await asyncio.to_thread(logical_reader.read_logical_bytes, workspace_path)
            )
            logical_content: str | None = None
            logical_sha256: str | None = None
            if logical_raw is not None and logical_raw != raw:
                logical_content = logical_raw.decode("utf-8")
                if len(logical_content) > _MAX_SOURCE_CHARS:
                    raise ValueError(
                        f"logical base source {path.value} exceeds authoring file bound"
                    )
                logical_sha256 = hashlib.sha256(logical_raw).hexdigest()
            total_chars += len(content) + (0 if logical_content is None else len(logical_content))
            if total_chars > _MAX_CONTEXT_CHARS:
                raise ValueError("authorized source set exceeds initial authoring context bound")
            result.append(
                _CurrentSource(
                    path,
                    hashlib.sha256(raw).hexdigest(),
                    content,
                    logical_sha256,
                    logical_content,
                )
            )
        return tuple(result)


def _authoring_context(
    state: TaskState,
    plan: Plan,
    sources: tuple[_CurrentSource, ...],
) -> str:
    provenance_ids = set(plan.provenance_ids)
    relevant_evidence = [
        {
            "evidence_id": item.evidence_id,
            "source": item.source,
            "summary": item.summary[:800],
            "artifact_ref": item.artifact_ref,
        }
        for item in state.evidence
        if item.evidence_id in provenance_ids
        or "skill" in item.source.casefold()
        or "skill" in item.evidence_id.casefold()
    ][-16:]
    payload = {
        "task_id": state.task_id,
        "plan_id": plan.plan_id,
        "plan_revision": plan.revision,
        "rationale": plan.rationale,
        "preconditions": list(plan.preconditions),
        "risks": list(plan.risks),
        "unknowns": list(plan.unknowns),
        "implementation_steps": [
            {
                "step_id": item.step_id,
                "summary": item.summary,
                "resource_ids": list(item.resource_ids),
                "capabilities": [capability.value for capability in item.capabilities],
            }
            for item in plan.implementation_steps
        ],
        "acceptance_criteria": [
            {
                "criterion_id": item.criterion_id,
                "requirement": item.requirement,
                "verification_kind": item.verification_kind.value,
            }
            for item in plan.acceptance_criteria
        ],
        "selected_provenance": relevant_evidence,
        "authorized_sources": [_source_context(item) for item in sources],
    }
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content) > _MAX_CONTEXT_CHARS + 12_000:
        raise ValueError("initial authoring context exceeds hard bound")
    return content


def _source_context(source: _CurrentSource) -> dict[str, str]:
    payload = {
        "path": source.path.value,
        "sha256": source.sha256,
        "content": source.content,
    }
    if source.logical_base_content is not None and source.logical_base_sha256 is not None:
        payload.update(
            {
                "logical_base_sha256": source.logical_base_sha256,
                "logical_base_content": source.logical_base_content,
            }
        )
    return payload


def _parse_edits(payload: object) -> tuple[SourceEdit, ...]:
    if not isinstance(payload, dict):
        raise TypeError("initial implementation output must be an object")
    if set(payload) != {"edits"}:
        raise ValueError("initial implementation output contains unexpected fields")
    raw_edits = payload["edits"]
    if not isinstance(raw_edits, list):
        raise TypeError("edits must be an array")
    if not raw_edits:
        raise ValueError("initial implementation requires at least one edit")
    edits: list[SourceEdit] = []
    for value in raw_edits:
        if not isinstance(value, dict):
            raise TypeError("edit must be an object")
        if set(value) != _EDIT_KEYS:
            raise ValueError("edit contains unexpected or missing fields")
        path = value["path"]
        expected_sha256 = value["expected_sha256"]
        content = value["content"]
        if not isinstance(path, str):
            raise TypeError("edit path must be a string")
        if not isinstance(expected_sha256, str):
            raise TypeError("edit expected_sha256 must be a string")
        if not isinstance(content, str):
            raise TypeError("edit content must be a string")
        edits.append(SourceEdit(SourcePath(path), expected_sha256, content))
    return tuple(edits)


def _validate_edits(
    edits: tuple[SourceEdit, ...],
    sources: tuple[_CurrentSource, ...],
) -> None:
    if len(edits) > _MAX_EDITS:
        raise ValueError("initial implementation exceeds edit count bound")
    by_path = {item.path.value: item for item in sources}
    if len({item.path.value for item in edits}) != len(edits):
        raise ValueError("initial implementation contains duplicate source edits")
    for edit in edits:
        source = by_path.get(edit.path.value)
        if source is None:
            raise ValueError("initial implementation edit is outside plan-authorized source paths")
        if edit.expected_sha256 != source.sha256:
            raise ValueError("initial implementation expected_sha256 is stale or fabricated")
        if hashlib.sha256(edit.content.encode("utf-8")).hexdigest() == source.sha256:
            raise ValueError("initial implementation edit is a no-op")


def _edit_schema() -> JsonSchema:
    edit = JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty("path", JsonSchema(JsonType.STRING, max_length=1024)),
            JsonProperty("expected_sha256", JsonSchema(JsonType.STRING, max_length=64)),
            JsonProperty("content", JsonSchema(JsonType.STRING, max_length=500_000)),
        ),
    )
    return JsonSchema(
        JsonType.OBJECT,
        properties=(
            JsonProperty(
                "edits",
                JsonSchema(JsonType.ARRAY, items=edit, max_items=_MAX_EDITS),
            ),
        ),
    )


def _blocked(reason: str) -> InitialAuthoringResult:
    return InitialAuthoringResult(InitialAuthoringDecision.BLOCKED, (), reason[:4096])


__all__ = [
    "InitialAuthoringDecision",
    "InitialAuthoringResult",
    "InitialEditAuthor",
]
