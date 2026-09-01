from __future__ import annotations

import os
import sys
from typing import Any

_SEMANTIC_REASON_CLASSES = (
    (("schema version", "plan_id", "plan revision", "task identity"), "plan-identity"),
    (("canonical portable form", "configuration target reference"), "resource-reference"),
    (("unknown evidence", "not linked to its cited discovery evidence"), "provenance"),
    (
        (
            "change_class",
            "mutating resource",
            "broad/full configuration",
            "code-only plan",
            "metadata/form plan",
        ),
        "scope",
    ),
    (("mutates flag", "mutation-effect contract"), "step-effects"),
    (("does not accept resource kind",), "resource-capability"),
    (("verification", "acceptance criterion"), "verification"),
    (
        ("source-edit plan requires", "platform verification after source edits"),
        "source-edit-sequence",
    ),
    (("native provider/mcp tool",), "native-tool-reference"),
    (("typed metadata", "metadata request"), "metadata-request"),
    (
        ("step references unknown resources", "step dependencies", "discovery step"),
        "step-binding",
    ),
    (("required_capabilities", "semantic capability"), "capability-set"),
    (
        ("planning decision", "non-plan decision", "plan decision requires"),
        "decision-shape",
    ),
    (
        ("implementation tautology", "executable repository verification kind"),
        "criterion-quality",
    ),
)

_METADATA_REASON_DETAILS = (
    (
        "metadata change_class requires exactly one typed metadata request",
        "metadata-request-count",
    ),
    ("typed metadata requests require metadata change_class", "metadata-change-class"),
    (
        "typed metadata request requires configuration-change mutation class",
        "metadata-mutation-class",
    ),
    (
        "typed metadata request must exactly match one mutating configuration target",
        "metadata-target-binding",
    ),
    (
        "typed metadata target must be resolved to durable discovery evidence before execution",
        "metadata-target-evidence",
    ),
    (
        "typed metadata request requires one exact dump-backed authoring step",
        "metadata-dump-step",
    ),
    (
        "typed metadata request requires one exact partial-load implementation step",
        "metadata-partial-load-step",
    ),
    (
        "metadata partial-load step must depend on the dump-backed authoring step",
        "metadata-load-dependency",
    ),
    (
        "typed metadata request requires designer and database acceptance criteria",
        "metadata-acceptance-criteria",
    ),
    ("metadata plan operation must be repository-owned", "metadata-operation"),
    ("metadata plan request must be a typed addattributerequest", "metadata-request-type"),
    ("unsupported metadata plan operation", "metadata-operation"),
)


def _planner_reason_class(reason: object) -> str:
    if not isinstance(reason, str):
        return "unknown"
    prefixes = (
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
    semantic_prefix = "planner semantic validation failed:"
    if reason.startswith(semantic_prefix):
        detail = reason[len(semantic_prefix) :].casefold()
        for markers, label in _SEMANTIC_REASON_CLASSES:
            if any(marker in detail for marker in markers):
                return f"semantic-{label}"
        return "semantic-other"
    return "model-decision-or-other"


def _planner_reason_detail_class(reason: object) -> str:
    if not isinstance(reason, str):
        return "none"
    semantic_prefix = "planner semantic validation failed:"
    if not reason.startswith(semantic_prefix):
        return "none"
    detail = reason[len(semantic_prefix) :].casefold()
    if "unknown evidence" in detail:
        return "provenance-unknown-evidence"
    if "not linked to its cited discovery evidence" in detail:
        return "provenance-unlinked-evidence"
    for marker, label in _METADATA_REASON_DETAILS:
        if marker in detail:
            return label
    return "none"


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
        reason = getattr(result, "reason", None)
        print(
            "Luna planner result: "
            f"decision={decision} "
            f"model_turns={getattr(result, 'model_turns', -1)} "
            f"follow_up_calls={getattr(result, 'follow_up_calls', -1)} "
            f"reason_class={_planner_reason_class(reason)} "
            f"reason_detail={_planner_reason_detail_class(reason)} "
            f"model_failure={failure_kind}",
            flush=True,
        )
        return result

    Planner.plan = observed  # type: ignore[method-assign]


_install_luna_planner_observer()
