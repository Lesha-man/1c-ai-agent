from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from agent._planner_types import PlanningResult
from agent.discovery import DiscoveryBundle
from agent.state import TaskState
from integrations.local_runtime import LocalRuntimeSession
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import DEFAULT_CONTROLS, OperationControls


@dataclass(slots=True)
class DiscoveryTelemetry:
    planner_calls: int = 0
    candidate_count: int = 0
    snippet_count: int = 0
    context_bytes: int = 0
    estimated_context_tokens: int = 0
    truncated: bool = False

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


def instrument_realistic_discovery(session: LocalRuntimeSession) -> DiscoveryTelemetry:
    telemetry = DiscoveryTelemetry()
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
    return telemetry


__all__ = ["DiscoveryTelemetry", "instrument_realistic_discovery"]
