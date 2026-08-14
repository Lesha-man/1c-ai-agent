from __future__ import annotations

from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    ModelControls,
    ModelGateway,
)
from tools.onec import DEFAULT_CONTROLS, OneCTools, OperationControls

from ._planner_context import FollowUpEvidence, build_planner_request
from ._planner_decode import EvidenceRefs
from ._planner_parse import parse_planning_output
from ._planner_state import (
    apply_non_plan_decision,
    apply_plan,
    enter_planning,
)
from ._planner_tools import execute_follow_up
from ._planner_types import (
    PlannerAmbiguityError,
    PlannerBudget,
    PlannerUnsupportedError,
    PlannerValidationError,
    PlanningDecision,
    PlanningResult,
)
from .discovery import DiscoveryBundle
from .state import TaskState


class Planner:
    """Read-only LLM planner over repository-owned semantic contracts."""

    def __init__(
        self,
        model: ModelGateway,
        tools: OneCTools,
        *,
        budget: PlannerBudget = PlannerBudget(),
    ) -> None:
        self._model = model
        self._tools = tools
        self._budget = budget

    async def plan(
        self,
        state: TaskState,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult:
        planning_state = enter_planning(state, now=now)
        follow_up: list[FollowUpEvidence] = []
        follow_up_chars = 0
        follow_up_calls = 0
        seen_calls: set[tuple[object, ...]] = set()
        seen_call_ids: set[str] = set()
        available = frozenset(
            capability.name
            for capability in self._tools.capabilities().capabilities
            if capability.available
        )

        for turn in range(1, self._budget.max_model_turns + 1):
            request = build_planner_request(
                state=planning_state,
                discovery=discovery,
                tools=self._tools,
                follow_up=tuple(follow_up),
                turn=turn,
                budget=self._budget,
            )
            result = await self._model.invoke(request, model_controls)
            if not result.succeeded:
                failure = result.failure
                detail = "model planning failed"
                if failure is not None:
                    detail = (
                        f"model {failure.kind.value}: {failure.message}"
                    )
                return self._blocked_result(
                    planning_state,
                    detail,
                    now=now,
                    model_turns=turn,
                    follow_up_calls=follow_up_calls,
                )

            if result.tool_calls:
                if result.structured_output_json is not None:
                    return self._blocked_result(
                        planning_state,
                        "planner model mixed tool calls with final output",
                        now=now,
                        model_turns=turn,
                        follow_up_calls=follow_up_calls,
                    )
                if (
                    follow_up_calls + len(result.tool_calls)
                    > self._budget.max_follow_up_calls
                ):
                    return self._blocked_result(
                        planning_state,
                        "planner follow-up call budget exhausted",
                        now=now,
                        model_turns=turn,
                        follow_up_calls=follow_up_calls,
                    )
                for call in result.tool_calls:
                    signature = (call.name, call.arguments_json)
                    if (
                        signature in seen_calls
                        or call.call_id in seen_call_ids
                    ):
                        return self._blocked_result(
                            planning_state,
                            "planner rejected a duplicate follow-up call",
                            now=now,
                            model_turns=turn,
                            follow_up_calls=follow_up_calls,
                        )
                    seen_calls.add(signature)
                    seen_call_ids.add(call.call_id)
                    remaining = (
                        self._budget.max_follow_up_evidence_chars
                        - follow_up_chars
                    )
                    if remaining <= 0:
                        return self._blocked_result(
                            planning_state,
                            "planner follow-up evidence budget exhausted",
                            now=now,
                            model_turns=turn,
                            follow_up_calls=follow_up_calls,
                        )
                    try:
                        follow_up_result = await execute_follow_up(
                            self._tools,
                            call,
                            operation_controls,
                            max_chars=remaining,
                        )
                    except PlannerValidationError as exc:
                        return self._blocked_result(
                            planning_state,
                            str(exc),
                            now=now,
                            model_turns=turn,
                            follow_up_calls=follow_up_calls,
                        )
                    follow_up_calls += 1
                    follow_up_chars += follow_up_result.chars
                    follow_up.append(follow_up_result.evidence)
                    if follow_up_result.cancelled:
                        return self._blocked_result(
                            planning_state,
                            "planner follow-up discovery was cancelled",
                            now=now,
                            model_turns=turn,
                            follow_up_calls=follow_up_calls,
                        )
                continue

            payload = result.structured_output_json
            if payload is None:
                return self._blocked_result(
                    planning_state,
                    "planner model returned neither plan nor follow-up calls",
                    now=now,
                    model_turns=turn,
                    follow_up_calls=follow_up_calls,
                )
            follow_up_evidence: EvidenceRefs = {
                item.segment_id: frozenset(item.resource_refs)
                for item in follow_up
            }
            try:
                decision, reason, plan = parse_planning_output(
                    payload,
                    state=planning_state,
                    discovery=discovery,
                    available_capabilities=available,
                    follow_up_evidence=follow_up_evidence,
                )
            except PlannerUnsupportedError as exc:
                return self._non_plan_result(
                    planning_state,
                    PlanningDecision.UNSUPPORTED,
                    str(exc),
                    now=now,
                    model_turns=turn,
                    follow_up_calls=follow_up_calls,
                )
            except PlannerAmbiguityError as exc:
                return self._non_plan_result(
                    planning_state,
                    PlanningDecision.NEEDS_HUMAN,
                    str(exc),
                    now=now,
                    model_turns=turn,
                    follow_up_calls=follow_up_calls,
                )
            except (PlannerValidationError, TypeError, ValueError) as exc:
                return self._blocked_result(
                    planning_state,
                    f"planner semantic validation failed: {exc}",
                    now=now,
                    model_turns=turn,
                    follow_up_calls=follow_up_calls,
                )

            if decision is not PlanningDecision.PLAN:
                return self._non_plan_result(
                    planning_state,
                    decision,
                    reason,
                    now=now,
                    model_turns=turn,
                    follow_up_calls=follow_up_calls,
                )
            assert plan is not None
            next_state = apply_plan(planning_state, plan, now=now)
            return PlanningResult(
                PlanningDecision.PLAN,
                next_state,
                plan,
                turn,
                follow_up_calls,
                reason,
            )

        return self._blocked_result(
            planning_state,
            "planner model-turn budget exhausted before final decision",
            now=now,
            model_turns=self._budget.max_model_turns,
            follow_up_calls=follow_up_calls,
        )

    def _blocked_result(
        self,
        state: TaskState,
        reason: str,
        *,
        now: str,
        model_turns: int,
        follow_up_calls: int,
    ) -> PlanningResult:
        return self._non_plan_result(
            state,
            PlanningDecision.BLOCKED,
            reason,
            now=now,
            model_turns=model_turns,
            follow_up_calls=follow_up_calls,
        )

    def _non_plan_result(
        self,
        state: TaskState,
        decision: PlanningDecision,
        reason: str,
        *,
        now: str,
        model_turns: int,
        follow_up_calls: int,
    ) -> PlanningResult:
        next_state = apply_non_plan_decision(
            state,
            decision,
            reason,
            now=now,
        )
        return PlanningResult(
            decision,
            next_state,
            None,
            model_turns,
            follow_up_calls,
            reason,
        )
