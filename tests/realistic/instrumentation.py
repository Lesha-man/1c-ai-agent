from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, cast

from agent._planner_types import PlanningResult
from agent.discovery import DiscoveryBundle
from agent.state import TaskState
from integrations.local_runtime import LocalRuntimeSession
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import DEFAULT_CONTROLS, OperationControls

_SAFE_STAGE_TOKEN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SAFE_STAGE_REASON_PREFIXES = (
    ("initial authoring context unavailable", "authoring-context"),
    ("initial implementation model turn failed", "authoring-model-turn"),
    ("invalid initial implementation model output", "authoring-invalid-output"),
    ("initial implementation patch is outside", "authoring-path-boundary"),
    ("source patch expected_sha256 is stale or fabricated", "authoring-sha-boundary"),
    ("required semantic capabilities are unavailable", "capability-unavailable"),
    ("code-only executor does not support", "executor-capability"),
    ("code-only executor requires", "executor-contract"),
    ("executor ", "executor-contract"),
    ("every mutating source resource requires", "executor-plan-contract"),
    ("partial load step must", "executor-plan-contract"),
    ("first-attempt source edits", "executor-edit-contract"),
    ("workspace baseline failed", "workspace-baseline"),
    ("attempt metadata is invalid", "attempt-metadata"),
    ("execution received a plan with unresolved discovery steps", "unresolved-discovery"),
    ("unsupported code-only implementation capability", "implementation-capability"),
    ("code-only attempt reached verification", "load-missing"),
    (
        "multiple distinct mutating enterprise verification scenarios",
        "enterprise-scenario-boundary",
    ),
    ("attempt budget exhausted", "attempt-budget"),
    ("repair loop time budget exhausted", "repair-time-budget"),
    ("repair model-turn budget exhausted", "repair-model-budget"),
)


@dataclass(slots=True)
class DiscoveryTelemetry:
    planner_calls: int = 0
    candidate_count: int = 0
    snippet_count: int = 0
    context_bytes: int = 0
    estimated_context_tokens: int = 0
    truncated: bool = False
    authoring_outcomes: list[str] = field(default_factory=list)
    executor_outcomes: list[str] = field(default_factory=list)
    orchestrator_outcomes: list[str] = field(default_factory=list)

    def record(self, discovery: DiscoveryBundle) -> None:
        self.planner_calls += 1
        self.candidate_count = max(self.candidate_count, len(discovery.candidates))
        self.snippet_count = max(self.snippet_count, len(discovery.snippets))
        self.context_bytes = max(self.context_bytes, discovery.context_bytes)
        self.estimated_context_tokens = max(
            self.estimated_context_tokens,
            discovery.estimated_context_tokens,
        )
        self.truncated = self.truncated or discovery.truncated


def _safe_stage_token(value: object) -> str:
    token = getattr(value, "value", value)
    if isinstance(token, str):
        normalized = token.strip().casefold()
        if _SAFE_STAGE_TOKEN.fullmatch(normalized) is not None:
            return normalized
    return "unknown"


def _safe_stage_reason(reason: object) -> str:
    if not isinstance(reason, str) or not reason.strip():
        return "none"
    lowered = reason.strip().casefold()
    for prefix, category in _SAFE_STAGE_REASON_PREFIXES:
        if lowered.startswith(prefix):
            return category
    digest = hashlib.sha256(reason.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"other-{digest}"


def _safe_stage_outcome(result: Any) -> str:
    decision = _safe_stage_token(getattr(result, "decision", None))
    reason_class = _safe_stage_reason(getattr(result, "reason", None))
    failure = getattr(result, "model_failure", None)
    failure_kind = (
        _safe_stage_token(getattr(failure, "kind", None))
        if failure is not None
        else "none"
    )
    return f"{decision}:{reason_class}:model-{failure_kind}"


def _record_stage_result(
    telemetry: DiscoveryTelemetry,
    stage: str,
    result: Any,
    *,
    task_id: str,
) -> None:
    outcome = _safe_stage_outcome(result)
    if stage == "authoring":
        telemetry.authoring_outcomes.append(outcome)
    elif stage == "executor":
        telemetry.executor_outcomes.append(outcome)
    elif stage == "orchestrator":
        telemetry.orchestrator_outcomes.append(outcome)
    else:
        raise ValueError("unsupported realistic diagnostic stage")
    print(
        f"Realistic stage result: task={task_id} stage={stage} outcome={outcome}",
        flush=True,
    )


def _record_stage_exception(
    telemetry: DiscoveryTelemetry,
    stage: str,
    *,
    task_id: str,
) -> None:
    outcome = "raised:exception:model-none"
    if stage == "authoring":
        telemetry.authoring_outcomes.append(outcome)
    elif stage == "executor":
        telemetry.executor_outcomes.append(outcome)
    elif stage == "orchestrator":
        telemetry.orchestrator_outcomes.append(outcome)
    else:
        raise ValueError("unsupported realistic diagnostic stage")
    print(
        f"Realistic stage result: task={task_id} stage={stage} outcome={outcome}",
        flush=True,
    )


def instrument_realistic_discovery(session: LocalRuntimeSession) -> DiscoveryTelemetry:
    telemetry = DiscoveryTelemetry()
    task_id = str(getattr(session, "task_id", "unknown"))
    planner = getattr(session.runner, "_planner", None)
    original = getattr(planner, "plan", None)
    if planner is None or original is None:
        raise TypeError("realistic benchmark session does not expose the composed planner")

    async def observed_plan(
        state: TaskState,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult:
        telemetry.record(discovery)
        return cast(
            PlanningResult,
            await original(
                state,
                discovery,
                now=now,
                model_controls=model_controls,
                operation_controls=operation_controls,
            ),
        )

    cast(Any, planner).plan = observed_plan

    authoring = getattr(session.runner, "_authoring", None)
    original_author = getattr(authoring, "author", None)
    orchestrator = getattr(session.runner, "_orchestrator", None)
    original_orchestrator = getattr(orchestrator, "run", None)
    executor = getattr(orchestrator, "_executor", None)
    original_executor = getattr(executor, "execute", None)
    if not all(
        callable(item)
        for item in (original_author, original_executor, original_orchestrator)
    ):
        raise TypeError("realistic benchmark session does not expose executable agent stages")

    async def observed_author(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await original_author(*args, **kwargs)
        except BaseException:
            _record_stage_exception(telemetry, "authoring", task_id=task_id)
            raise
        _record_stage_result(telemetry, "authoring", result, task_id=task_id)
        return result

    async def observed_executor(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await original_executor(*args, **kwargs)
        except BaseException:
            _record_stage_exception(telemetry, "executor", task_id=task_id)
            raise
        _record_stage_result(telemetry, "executor", result, task_id=task_id)
        return result

    async def observed_orchestrator(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await original_orchestrator(*args, **kwargs)
        except BaseException:
            _record_stage_exception(telemetry, "orchestrator", task_id=task_id)
            raise
        _record_stage_result(telemetry, "orchestrator", result, task_id=task_id)
        return result

    cast(Any, authoring).author = observed_author
    cast(Any, executor).execute = observed_executor
    cast(Any, orchestrator).run = observed_orchestrator
    return telemetry


__all__ = ["DiscoveryTelemetry", "instrument_realistic_discovery"]
