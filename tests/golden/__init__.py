from __future__ import annotations

import os
import sys
from typing import Any


def _planner_reason_class(reason: object) -> str:
    if not isinstance(reason, str):
        return "unknown"
    prefixes = (
        ("planner semantic validation failed:", "semantic-validation"),
        ("planner state validation failed:", "state-validation"),
        ("planner context/schema budget failed:", "context-schema-budget"),
        ("model ", "model-failure"),
        ("planner model returned neither plan nor follow-up calls", "missing-output"),
        ("planner model mixed tool calls with final output", "mixed-output"),
        ("planner rejected a duplicate follow-up call", "duplicate-follow-up"),
        ("planner source follow-up call budget exhausted", "follow-up-call-budget"),
        ("planner source follow-up evidence budget exhausted", "follow-up-evidence-budget"),
        ("planner model-turn budget exhausted before final decision", "model-turn-budget"),
        ("planner documentation", "documentation"),
        ("official documentation", "documentation"),
        ("required exact-version official 1C documentation", "documentation"),
    )
    for prefix, label in prefixes:
        if reason.startswith(prefix):
            return label
    return "model-decision-or-other"


def _install_luna_planner_observer() -> None:
    if os.path.basename(sys.argv[0]).casefold() != "run_realistic_luna_canary.py":
        return

    from agent.planner import Planner

    original_plan = Planner.plan

    async def observed(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = await original_plan(self, *args, **kwargs)
        decision = getattr(getattr(result, "decision", None), "value", "unknown")
        failure = getattr(result, "model_failure", None)
        failure_kind = getattr(getattr(failure, "kind", None), "value", "none")
        print(
            "Luna planner result: "
            f"decision={decision} "
            f"model_turns={getattr(result, 'model_turns', -1)} "
            f"follow_up_calls={getattr(result, 'follow_up_calls', -1)} "
            f"reason_class={_planner_reason_class(getattr(result, 'reason', None))} "
            f"model_failure={failure_kind}",
            flush=True,
        )
        return result

    Planner.plan = observed  # type: ignore[assignment]


_install_luna_planner_observer()
