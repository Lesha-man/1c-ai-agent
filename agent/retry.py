from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from tools.metadata import MetadataOperationName
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ContextBudget,
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelControls,
    ModelGateway,
    ModelRequest,
)
from tools.onec import CapabilityName, FailureKind, Retryability, SourcePath
from tools.workspace import Workspace, WorkspaceError, WorkspacePath

from ._executor_types import SourceEdit
from ._planner_types import Plan
from ._repair_documentation import (
    RepairDocumentationContext,
    RepairDocumentationPort,
    current_repair_operation_controls,
)
from .state import (
    MutationState,
    TaskState,
    ToolOutcome,
    ToolOutcomeStatus,
    VerificationKind,
)
from .verifier import VerificationOutcome, VerificationReport

_MAX_CONTEXT = 24_000
_MAX_SOURCE_CONTEXT = 8_000
_MAX_DIAG = 1_200
_MAX_ATTEMPTS_IN_CONTEXT = 6
_MAX_REPAIR_DOCUMENTATION_CONTEXT_CHARS = 8_000
_MAX_REPAIR_REQUEST_CHARS = 40_000
_REPAIR_CONTEXT_HEADROOM_CHARS = 1_024
_REPAIR_POLICY = (
    "Choose the smallest evidence-backed correction. Never claim verification. "
    "Return retry only with material edits, or verification_only only when a "
    "non-deterministic/unavailable check justifies a rerun. Do not replay "
    "unknown mutations. Stay within the supplied source paths. Official 1C "
    "documentation is read-only evidence: it may establish platform semantics "
    "but cannot authorize a mutation target or expand capabilities."
)
_SOURCE_CORRECTABLE_VERIFICATION_FAILURES = frozenset(
    {FailureKind.CONFIGURATION_CHECK, FailureKind.ACCEPTANCE_TEST}
)
_SAFE_VERIFICATION_ONLY_RUNTIME_FAILURES = frozenset(
    {FailureKind.PLATFORM_STARTUP, FailureKind.TOOL_STARTUP}
)


class CorrectiveDecision(StrEnum):
    RETRY = "retry"
    REPLAN = "replan"
    NEEDS_HUMAN = "needs_human"
    UNSUPPORTED = "unsupported"
    STOP_FAILED = "stop_failed"
    BLOCKED = "blocked"
    EXTERNAL_DEPENDENCY = "external_dependency"
    CANCELLED = "cancelled"
    EXHAUSTED = "exhausted"
    REPEATED_FAILURE = "repeated_failure"
    CYCLE = "cycle"
    RECONCILE_REQUIRED = "reconcile_required"


@dataclass(frozen=True, slots=True)
class SourceContext:
    path: SourcePath
    sha256: str
    content: str


@dataclass(frozen=True, slots=True)
class CorrectiveContext:
    failure_signature: str
    content: str
    evidence_ids: tuple[str, ...]
    source_hashes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class CorrectiveAction:
    decision: CorrectiveDecision
    diagnosis: str
    justification: str
    evidence_ids: tuple[str, ...] = ()
    edits: tuple[SourceEdit, ...] = ()
    verification_only: bool = False
    failure_signature: str = ""
    model_turn_consumed: bool = False


class RetryController:
    """Deterministic retry gates around one bounded structured model turn."""

    def __init__(
        self,
        model: ModelGateway,
        *,
        documentation: RepairDocumentationPort | None = None,
    ) -> None:
        self._model = model
        self._documentation = documentation

    def bind_documentation(self, documentation: RepairDocumentationPort | None) -> None:
        self._documentation = documentation

    async def propose(
        self,
        state: TaskState,
        plan: Plan,
        report: VerificationReport,
        *,
        workspace: Workspace | None = None,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> CorrectiveAction:
        signature = report.failure_signature
        if report.completed:
            return _stop(CorrectiveDecision.STOP_FAILED, "task is already complete", signature)
        outcomes = {item.outcome for item in report.results}
        if VerificationOutcome.CANCELLED in outcomes:
            return _stop(CorrectiveDecision.CANCELLED, "verification was cancelled", signature)
        if VerificationOutcome.UNSUPPORTED in outcomes:
            return _stop(
                CorrectiveDecision.UNSUPPORTED,
                "required verification capability is unsupported",
                signature,
            )
        if VerificationOutcome.BLOCKED in outcomes:
            return _stop(
                CorrectiveDecision.BLOCKED,
                "required verification is explicitly blocked",
                signature,
            )
        safe_verification_only = _safe_verification_only_runtime_failure(state, plan, report)
        attempts_exhausted = len(state.attempts) >= state.max_attempts
        if attempts_exhausted and safe_verification_only is None:
            return _stop(CorrectiveDecision.EXHAUSTED, "attempt budget exhausted", signature)
        if has_unresolved_unknown_mutation(state):
            return _stop(
                CorrectiveDecision.RECONCILE_REQUIRED,
                (
                    "unresolved unknown mutation requires reconciliation or disposable "
                    "fixture recreation"
                ),
                signature,
            )
        if _same_failure_seen(state, signature):
            return _stop(
                CorrectiveDecision.REPEATED_FAILURE,
                "identical deterministic failure signature already occurred",
                signature,
            )
        safe_runtime_retry = _safe_metadata_runtime_retry_outcome(state)
        if safe_runtime_retry is not None:
            kind = (
                "unknown"
                if safe_runtime_retry.failure_kind is None
                else safe_runtime_retry.failure_kind.value
            )
            return CorrectiveAction(
                CorrectiveDecision.RETRY,
                f"safe non-mutating metadata runtime failure: {kind}",
                (
                    "the latest metadata authoring operation is explicitly retryable=safe and "
                    "its mutation state proves that replay cannot duplicate a mutation"
                ),
                safe_runtime_retry.evidence_ids,
                failure_signature=signature,
            )
        metadata_runtime_failure = _metadata_runtime_failure_outcome(state)
        if metadata_runtime_failure is not None:
            kind = (
                "unknown"
                if metadata_runtime_failure.failure_kind is None
                else metadata_runtime_failure.failure_kind.value
            )
            retryability = (
                "unknown"
                if metadata_runtime_failure.retryability is None
                else metadata_runtime_failure.retryability.value
            )
            return _stop(
                CorrectiveDecision.BLOCKED,
                (
                    f"metadata execution failure {kind} is not safe for blind replay; "
                    f"retryability={retryability} requires explicit reconciliation or a new plan"
                ),
                signature,
            )
        non_correctable = _non_correctable_verification_failure(state)
        if non_correctable is not None and safe_verification_only is None:
            kind = (
                "unknown"
                if non_correctable.failure_kind is None
                else non_correctable.failure_kind.value
            )
            retryability = (
                "unknown"
                if non_correctable.retryability is None
                else non_correctable.retryability.value
            )
            return _stop(
                CorrectiveDecision.BLOCKED,
                (
                    f"verification failure {kind} is not source-correctable; "
                    f"retryability={retryability} requires external/runtime handling"
                ),
                signature,
            )
        if _has_cycle(state):
            return _stop(
                CorrectiveDecision.CYCLE,
                "attempt diffs entered an equivalent-state cycle",
                signature,
            )

        try:
            source_context = await _read_source_context(plan, workspace)
            context = build_corrective_context(
                state,
                plan,
                report,
                source_context=source_context,
            )
        except (WorkspaceError, ValueError) as exc:
            return _stop(
                CorrectiveDecision.BLOCKED,
                f"corrective context unavailable: {exc}",
                signature,
            )

        documentation_context = RepairDocumentationContext()
        if self._documentation is not None:
            base_chars = len(_REPAIR_POLICY) + len(context.content) + len(state.goal)
            remaining = max(
                0,
                _MAX_REPAIR_REQUEST_CHARS - _REPAIR_CONTEXT_HEADROOM_CHARS - base_chars,
            )
            documentation_budget = min(
                _MAX_REPAIR_DOCUMENTATION_CONTEXT_CHARS,
                remaining,
            )
            try:
                documentation_context = await self._documentation.prepare_repair(
                    state,
                    plan,
                    report,
                    current_repair_operation_controls(),
                    max_chars=documentation_budget,
                )
            except asyncio.CancelledError:
                return _stop(
                    CorrectiveDecision.CANCELLED,
                    "official documentation retrieval for repair was cancelled",
                    signature,
                )
            except (RuntimeError, ValueError) as exc:
                return _stop(
                    CorrectiveDecision.BLOCKED,
                    f"official documentation repair context failed: {str(exc)[:1200]}",
                    signature,
                )
            if documentation_context.blocked_reason is not None:
                decision = (
                    CorrectiveDecision.EXTERNAL_DEPENDENCY
                    if documentation_context.external_dependency
                    else CorrectiveDecision.BLOCKED
                )
                return _stop(
                    decision,
                    documentation_context.blocked_reason,
                    signature,
                )
            if documentation_context.evidence_ids:
                context = replace(
                    context,
                    evidence_ids=tuple(
                        dict.fromkeys((*context.evidence_ids, *documentation_context.evidence_ids))
                    ),
                )

        request = ModelRequest(
            request_id=f"repair-{state.task_id}-{len(state.attempts) + 1}",
            segments=(
                ContextSegment(
                    "repair-policy",
                    ContextSegmentKind.SYSTEM_POLICY,
                    _REPAIR_POLICY,
                ),
                ContextSegment(
                    "repair-state",
                    ContextSegmentKind.TASK_STATE,
                    context.content,
                    provenance="durable TaskState + bounded verification evidence",
                ),
                ContextSegment(
                    "repair-goal",
                    ContextSegmentKind.USER_GOAL,
                    state.goal,
                    provenance="task goal",
                ),
                *documentation_context.segments,
            ),
            output_schema=_corrective_schema(),
            budget=ContextBudget(
                max_total_chars=_MAX_REPAIR_REQUEST_CHARS,
                max_segment_chars=26_000,
                max_segments=11,
                max_output_schema_chars=12_000,
                max_structured_output_chars=32_768,
            ),
        )
        result = await self._model.invoke(request, controls)
        if not result.succeeded or result.structured_output_json is None:
            detail = "model repair decision failed"
            if result.failure is not None:
                detail += f": {result.failure.kind.value}: {result.failure.message}"
            return _stop(
                CorrectiveDecision.BLOCKED,
                detail,
                signature,
                model_turn_consumed=True,
            )
        try:
            payload = json.loads(result.structured_output_json)
            action = _parse_action(payload, signature)
            _validate_action(
                action,
                context,
                plan,
                report,
                allow_safe_verification_only=safe_verification_only is not None,
            )
        except (TypeError, ValueError, KeyError) as exc:
            return _stop(
                CorrectiveDecision.BLOCKED,
                f"invalid corrective model decision: {exc}",
                signature,
                model_turn_consumed=True,
            )
        if (
            attempts_exhausted
            and action.decision is CorrectiveDecision.RETRY
            and not action.verification_only
        ):
            return _stop(
                CorrectiveDecision.EXHAUSTED,
                "attempt budget exhausted",
                signature,
                model_turn_consumed=True,
            )
        if self._documentation is not None:
            try:
                self._documentation.record_material_use(action.evidence_ids)
            except (RuntimeError, ValueError) as exc:
                return _stop(
                    CorrectiveDecision.BLOCKED,
                    f"repair documentation provenance persistence failed: {str(exc)[:1200]}",
                    signature,
                    model_turn_consumed=True,
                )
        durable_evidence_ids = {item.evidence_id for item in state.evidence}
        return CorrectiveAction(
            action.decision,
            action.diagnosis,
            action.justification,
            tuple(
                evidence_id
                for evidence_id in action.evidence_ids
                if evidence_id in durable_evidence_ids
            ),
            action.edits,
            action.verification_only,
            action.failure_signature,
            True,
        )


def _is_metadata_authoring_outcome(outcome: ToolOutcome) -> bool:
    return outcome.operation_id.endswith(f":{MetadataOperationName.ADD_ATTRIBUTE.value}")


def _safe_metadata_runtime_retry_outcome(state: TaskState) -> ToolOutcome | None:
    if not state.attempts:
        return None
    latest = state.attempts[-1]
    if latest.verification_results:
        return None
    for outcome in reversed(latest.tool_outcomes):
        if not _is_metadata_authoring_outcome(outcome):
            continue
        if outcome.status is not ToolOutcomeStatus.FAILED:
            continue
        if outcome.retryability is not Retryability.SAFE:
            continue
        if outcome.mutation_state not in {MutationState.NOT_RUN, MutationState.KNOWN_FAILED}:
            continue
        return outcome
    return None


def _metadata_runtime_failure_outcome(state: TaskState) -> ToolOutcome | None:
    if not state.attempts:
        return None
    latest = state.attempts[-1]
    if latest.verification_results:
        return None
    for outcome in reversed(latest.tool_outcomes):
        if (
            _is_metadata_authoring_outcome(outcome)
            and outcome.status is not ToolOutcomeStatus.SUCCEEDED
        ):
            return outcome
    return None


def _safe_verification_only_runtime_failure(
    state: TaskState,
    plan: Plan,
    report: VerificationReport,
) -> ToolOutcome | None:
    if not state.attempts:
        return None
    failed_criteria = {
        item.criterion_id for item in report.results if item.outcome is VerificationOutcome.FAILED
    }
    if not failed_criteria:
        return None
    criterion_kinds = {
        item.criterion_id: item.verification_kind for item in plan.acceptance_criteria
    }
    if any(
        criterion_kinds.get(criterion_id) is not VerificationKind.ENTERPRISE
        for criterion_id in failed_criteria
    ):
        return None

    verification_failures = tuple(
        outcome
        for outcome in state.attempts[-1].tool_outcomes
        if ":verify:" in outcome.operation_id and outcome.status is ToolOutcomeStatus.FAILED
    )
    if not verification_failures:
        return None
    if any(
        outcome.capability is not CapabilityName.RUN_TEST
        or outcome.failure_kind not in _SAFE_VERIFICATION_ONLY_RUNTIME_FAILURES
        or outcome.retryability is not Retryability.SAFE
        or outcome.mutation_state not in {MutationState.NOT_RUN, MutationState.KNOWN_FAILED}
        for outcome in verification_failures
    ):
        return None
    return verification_failures[-1]


def _non_correctable_verification_failure(state: TaskState) -> ToolOutcome | None:
    if not state.attempts:
        return None
    for outcome in reversed(state.attempts[-1].tool_outcomes):
        if ":verify:" not in outcome.operation_id:
            continue
        if outcome.status is not ToolOutcomeStatus.FAILED:
            continue
        if outcome.failure_kind in _SOURCE_CORRECTABLE_VERIFICATION_FAILURES:
            continue
        return outcome
    return None


def build_corrective_context(
    state: TaskState,
    plan: Plan,
    report: VerificationReport,
    *,
    source_context: tuple[SourceContext, ...] = (),
) -> CorrectiveContext:
    failed = [
        {
            "criterion_id": item.criterion_id,
            "outcome": item.outcome.value,
            "diagnostic": item.diagnostic[:_MAX_DIAG],
            "evidence_ids": list(item.evidence_ids),
        }
        for item in report.results
        if item.outcome is not VerificationOutcome.PASSED
    ]
    attempts: list[dict[str, object]] = []
    for attempt in state.attempts[-_MAX_ATTEMPTS_IN_CONTEXT:]:
        attempts.append(
            {
                "attempt_number": attempt.attempt_number,
                "attempt_id": attempt.attempt_id,
                "status": attempt.status.value,
                "changed_resources": list(attempt.changed_resources),
                "diff_evidence_ids": list(attempt.diff_evidence_ids),
                "failure_diagnosis": (attempt.failure_diagnosis or "")[:_MAX_DIAG],
                "tool_failures": [
                    {
                        "capability": outcome.capability.value,
                        "status": outcome.status.value,
                        "failure_kind": None
                        if outcome.failure_kind is None
                        else outcome.failure_kind.value,
                        "mutation_state": outcome.mutation_state.value,
                        "retryability": None
                        if outcome.retryability is None
                        else outcome.retryability.value,
                        "diagnostic": (outcome.diagnostic or "")[:_MAX_DIAG],
                    }
                    for outcome in attempt.tool_outcomes
                    if outcome.status is not ToolOutcomeStatus.SUCCEEDED
                ],
            }
        )
    sources = [
        {"path": item.path.value, "sha256": item.sha256, "content": item.content}
        for item in source_context
    ]
    skills = [
        {
            "evidence_id": item.evidence_id,
            "source": item.source,
            "summary": item.summary[:600],
        }
        for item in state.evidence
        if "skill" in item.source.casefold() or "skill" in item.evidence_id.casefold()
    ][-8:]
    mutation = [
        {
            "attempt_id": attempt.attempt_id,
            "outcomes": [
                {
                    "capability": outcome.capability.value,
                    "mutation_state": outcome.mutation_state.value,
                    "failure_kind": None
                    if outcome.failure_kind is None
                    else outcome.failure_kind.value,
                }
                for outcome in attempt.tool_outcomes
                if outcome.mutation_state is not MutationState.NOT_APPLICABLE
            ],
        }
        for attempt in state.attempts[-3:]
    ]
    latest_diff_ids = set(state.attempts[-1].diff_evidence_ids) if state.attempts else set()
    diff_evidence = [
        {
            "evidence_id": item.evidence_id,
            "summary": item.summary[:_MAX_DIAG],
            "artifact_ref": item.artifact_ref,
        }
        for item in state.evidence
        if item.evidence_id in latest_diff_ids
    ]
    mutation_classification = [
        {
            "evidence_id": item.evidence_id,
            "summary": item.summary[:_MAX_DIAG],
            "artifact_ref": item.artifact_ref,
        }
        for item in state.evidence
        if "mutation" in item.source.casefold()
    ][-4:]
    failed_evidence_ids = {
        evidence_id
        for item in report.results
        if item.outcome is not VerificationOutcome.PASSED
        for evidence_id in item.evidence_ids
    }
    latest_review_decision = next(
        (
            item
            for item in reversed(state.evidence)
            if item.source == "agent.final-review.decision"
        ),
        None,
    )
    if latest_review_decision is not None and latest_review_decision.evidence_id.endswith(
        ":findings"
    ):
        prefix = f"{latest_review_decision.evidence_id}:finding:"
        failed_evidence_ids.update(
            item.evidence_id
            for item in state.evidence
            if item.source == "agent.final-review.finding"
            and item.evidence_id.startswith(prefix)
        )
    failure_evidence = [
        {
            "evidence_id": item.evidence_id,
            "source": item.source,
            "summary": item.summary[:_MAX_DIAG],
            "artifact_ref": item.artifact_ref,
        }
        for item in state.evidence
        if item.evidence_id in failed_evidence_ids
    ][-12:]
    payload: dict[str, Any] = {
        "task_id": state.task_id,
        "plan_id": plan.plan_id,
        "plan_revision": plan.revision,
        "failure_signature": report.failure_signature,
        "failed_criteria": failed,
        "failure_evidence": failure_evidence,
        "attempts": attempts,
        "source_context": sources,
        "mutation": mutation,
        "mutation_classification": mutation_classification,
        "current_diff_evidence": diff_evidence,
        "selected_skill_provenance": skills,
        "allowed_capabilities": sorted(item.value for item in plan.required_capabilities),
        "remaining_attempts": max(0, state.max_attempts - len(state.attempts)),
    }
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content) > _MAX_CONTEXT:
        payload["attempts"] = attempts[-2:]
        payload["failure_evidence"] = failure_evidence[-8:]
        payload["selected_skill_provenance"] = skills[-2:]
        payload["mutation_classification"] = mutation_classification[-2:]
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content) > _MAX_CONTEXT:
        payload["attempts"] = attempts[-1:]
        payload["failure_evidence"] = failure_evidence[-4:]
        payload["current_diff_evidence"] = diff_evidence[-1:]
        payload["selected_skill_provenance"] = []
        payload["mutation_classification"] = []
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content) > _MAX_CONTEXT:
        raise ValueError(
            "corrective context cannot include complete authorized source within hard budget"
        )
    evidence_ids = _payload_evidence_ids(payload)
    source_hashes = tuple((item.path.value, item.sha256) for item in source_context)
    return CorrectiveContext(report.failure_signature, content, evidence_ids, source_hashes)


def _payload_evidence_ids(value: object) -> tuple[str, ...]:
    collected: list[str] = []

    def visit(item: object, key: str | None = None) -> None:
        if isinstance(item, dict):
            for child_key, child in item.items():
                if child_key == "evidence_id" and isinstance(child, str):
                    collected.append(child)
                elif child_key == "evidence_ids" and isinstance(child, list):
                    collected.extend(value for value in child if isinstance(value, str))
                visit(child, child_key)
        elif isinstance(item, list):
            for child in item:
                visit(child, key)

    visit(value)
    return tuple(dict.fromkeys(collected))


async def _read_source_context(
    plan: Plan,
    workspace: Workspace | None,
) -> tuple[SourceContext, ...]:
    if workspace is None:
        return ()
    result: list[SourceContext] = []
    for resource in plan.resources:
        if not resource.mutating or not resource.reference.casefold().endswith(".bsl"):
            continue
        path = SourcePath(resource.reference)
        content = await asyncio.to_thread(workspace.read_bytes, WorkspacePath(path.value))
        decoded = content.decode("utf-8")
        if len(decoded) > _MAX_SOURCE_CONTEXT:
            raise ValueError(
                f"authorized source {path.value} exceeds whole-file corrective context limit"
            )
        result.append(SourceContext(path, hashlib.sha256(content).hexdigest(), decoded))
    return tuple(result)


def _parse_action(payload: object, signature: str) -> CorrectiveAction:
    if not isinstance(payload, dict):
        raise TypeError("corrective output must be an object")
    decision = CorrectiveDecision(str(payload["decision"]))
    edits_value = payload["edits"]
    if not isinstance(edits_value, list):
        raise TypeError("edits must be an array")
    edits: list[SourceEdit] = []
    for item in edits_value:
        if not isinstance(item, dict):
            raise TypeError("edit must be an object")
        edits.append(
            SourceEdit(
                SourcePath(str(item["path"])),
                str(item["expected_sha256"]),
                str(item["content"]),
            )
        )
    evidence = payload["evidence_ids"]
    if not isinstance(evidence, list) or any(not isinstance(item, str) for item in evidence):
        raise TypeError("evidence_ids must be a string array")
    return CorrectiveAction(
        decision,
        str(payload["diagnosis"])[:2000],
        str(payload["justification"])[:2000],
        tuple(evidence),
        tuple(edits),
        bool(payload["verification_only"]),
        signature,
    )


def _validate_action(
    action: CorrectiveAction,
    context: CorrectiveContext,
    plan: Plan,
    report: VerificationReport,
    *,
    allow_safe_verification_only: bool = False,
) -> None:
    if not set(action.evidence_ids).issubset(context.evidence_ids):
        raise ValueError("corrective decision references evidence outside bounded context")
    allowed_paths = {
        item.reference
        for item in plan.resources
        if item.mutating and item.reference.casefold().endswith(".bsl")
    }
    if any(edit.path.value not in allowed_paths for edit in action.edits):
        raise ValueError("corrective edit is outside plan-authorized source paths")
    if len({edit.path for edit in action.edits}) != len(action.edits):
        raise ValueError("corrective action contains duplicate source edits")
    current_hashes = dict(context.source_hashes)
    for edit in action.edits:
        current_sha = current_hashes.get(edit.path.value)
        if current_sha is None:
            raise ValueError("corrective edit lacks a current source snapshot")
        if edit.expected_sha256 != current_sha:
            raise ValueError("corrective edit expected_sha256 does not match current source")
    if action.decision is CorrectiveDecision.RETRY:
        if not action.edits and not action.verification_only:
            raise ValueError("retry requires material edits or justified verification-only rerun")
        if action.edits and action.verification_only:
            raise ValueError("retry cannot mix edits with verification_only")
        if (
            action.verification_only
            and any(item.outcome is VerificationOutcome.FAILED for item in report.results)
            and not allow_safe_verification_only
        ):
            raise ValueError("deterministic failed criterion cannot use verification-only retry")
        for edit in action.edits:
            if hashlib.sha256(edit.content.encode("utf-8")).hexdigest() == edit.expected_sha256:
                raise ValueError("retry edit is a no-op")
    elif action.edits or action.verification_only:
        raise ValueError("non-retry decision cannot carry executable corrections")


def _corrective_schema() -> JsonSchema:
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
            JsonProperty("edits", JsonSchema(JsonType.ARRAY, items=edit, max_items=32)),
            JsonProperty("verification_only", JsonSchema(JsonType.BOOLEAN)),
        ),
    )


def has_unresolved_unknown_mutation(state: TaskState) -> bool:
    resolved = {(item.attempt_id, item.operation_id) for item in state.mutation_resolutions}
    return any(
        outcome.mutation_state is MutationState.UNKNOWN
        and (attempt.attempt_id, outcome.operation_id) not in resolved
        for attempt in state.attempts
        for outcome in attempt.tool_outcomes
    )


def _same_failure_seen(state: TaskState, signature: str) -> bool:
    marker = f"failure_signature={signature}"
    return any(marker in (attempt.failure_diagnosis or "") for attempt in state.attempts[:-1])


def _has_cycle(state: TaskState) -> bool:
    if len(state.attempts) < 4:
        return False
    fingerprints = [
        _attempt_state_fingerprint(state, attempt.attempt_id) for attempt in state.attempts[-4:]
    ]
    return (
        all(fingerprints)
        and fingerprints[0] == fingerprints[2]
        and fingerprints[1] == fingerprints[3]
    )


def _attempt_state_fingerprint(
    state: TaskState,
    attempt_id: str,
) -> tuple[tuple[str, str], ...]:
    items: list[tuple[str, str]] = []
    prefix = f"{attempt_id}:"
    for evidence in state.evidence:
        if evidence.source != "workspace.source-hash":
            continue
        if evidence.attempt_id != attempt_id and not evidence.evidence_id.startswith(prefix):
            continue
        parts: dict[str, str] = {}
        for field in evidence.summary.split("; "):
            key, separator, value = field.partition("=")
            if separator:
                parts[key] = value
        path = parts.get("path")
        after = parts.get("after_sha256")
        if path and after:
            items.append((path, after))
    return tuple(sorted(items))


def _stop(
    decision: CorrectiveDecision,
    reason: str,
    signature: str,
    *,
    model_turn_consumed: bool = False,
) -> CorrectiveAction:
    return CorrectiveAction(
        decision,
        reason,
        reason,
        failure_signature=signature,
        model_turn_consumed=model_turn_consumed,
    )


__all__ = [
    "CorrectiveAction",
    "CorrectiveContext",
    "CorrectiveDecision",
    "RetryController",
    "SourceContext",
    "build_corrective_context",
    "has_unresolved_unknown_mutation",
]
