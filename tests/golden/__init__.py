from __future__ import annotations

import os
import sys
from time import perf_counter
from typing import Any

_LUNA_PLANNER_ENTRYPOINTS = frozenset(
    {"run_realistic_luna_canary.py", "run_realistic_form_canary.py"}
)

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
    (
        (
            "managed-form acceptance",
            "managed-form field",
            "model-planned acceptance",
            "model-planned enterprise verification requires structured acceptance",
            "structured acceptance",
            "acceptance object target",
            "acceptance target",
            "acceptance expected value",
        ),
        "form-acceptance",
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

_FORM_ACCEPTANCE_REASON_DETAILS = (
    (
        "planned enterprise verification requires structured acceptance",
        "acceptance-structured",
    ),
    (
        "model-planned enterprise verification requires structured acceptance",
        "acceptance-structured",
    ),
    (
        "model-planned acceptance requires explicit disposable test preconditions",
        "acceptance-preconditions",
    ),
    (
        "model-planned acceptance requires at least one independent semantic assertion",
        "acceptance-assertion-missing",
    ),
    (
        "model-planned field input currently requires validated managed-form intent",
        "form-intent-missing",
    ),
    (
        "managed-form acceptance must open the validated target object form",
        "form-acceptance-open",
    ),
    (
        "managed-form acceptance object target must match the validated form intent",
        "form-acceptance-object",
    ),
    (
        "managed-form field interaction requires the current validated target form context",
        "form-acceptance-context",
    ),
    (
        "managed-form field input target must match the validated changed control identity",
        "form-acceptance-input",
    ),
    (
        "managed-form acceptance must assert the validated changed control identity",
        "form-acceptance-assert",
    ),
    (
        "acceptance object target",
        "acceptance-object-grounding",
    ),
    (
        "acceptance target",
        "acceptance-target-grounding",
    ),
    (
        "acceptance expected value",
        "acceptance-expected-grounding",
    ),
)


_VERIFICATION_REASON_DETAILS = (
    ("lacks matching verification", "criterion-verification-missing"),
    ("kind does not match", "criterion-verification-kind"),
    (
        "metadata/form change requires a required designer acceptance criterion",
        "designer-criterion-missing",
    ),
    (
        "form/mixed change requires a required enterprise acceptance criterion",
        "enterprise-criterion-missing",
    ),
    ("designer verification requires semantic capability", "designer-capability"),
    ("database verification requires semantic capability", "database-capability"),
    ("enterprise verification requires semantic capability", "enterprise-capability"),
    ("static verification cannot use", "static-capability"),
    ("source verification cannot use", "source-capability"),
)

_GENERAL_REASON_DETAILS = (
    ("must not contain duplicates", "duplicate-field"),
    ("within the bounded size", "plan-bounds"),
    ("exceed the plan bound", "plan-bounds"),
    ("exceeds the plan bound", "plan-bounds"),
    ("must be a non-empty string", "invalid-text"),
    ("must not contain whitespace", "invalid-id"),
    ("resource kind must be a plannedresourcekind", "resource-kind"),
    ("resource mutating must be a boolean", "resource-shape"),
    ("step kind must be a planstepkind", "step-kind"),
    ("step mutates must be a boolean", "step-shape"),
    ("mutates flag contradicts", "step-effects"),
    ("does not accept resource kind", "resource-capability"),
    ("native provider/mcp tool", "native-tool-reference"),
    ("discovery_step_id", "step-binding"),
    ("executable plan requires an implementation step", "missing-implementation"),
    ("expected_mutation must be an expectedmutationclass", "mutation-class"),
    ("metadata_requests must contain typed metadata requests", "metadata-request-type"),
    ("replanning must preserve existing acceptance criterion ids", "replanning-criteria"),
    ("plan revision must be positive", "plan-identity"),
    ("resource evidence_ids exceed", "plan-bounds"),
    ("plan provenance_ids exceed", "plan-bounds"),
)

_SAFE_DIAGNOSTIC_ENUM_VALUES = frozenset(
    {
        "succeeded",
        "failed",
        "unavailable",
        "cancelled",
        "unknown",
        "invalid_request",
        "target_not_found",
        "duplicate_attribute",
        "source_validation",
        "editor_startup",
        "editor_failed",
        "timeout",
        "unknown_state",
        "not_mutated",
        "mutated",
        "never",
        "safe",
        "after_reconciliation",
        "in-progress",
        "blocked",
        "not-applicable",
        "not-run",
        "known-succeeded",
        "known-failed",
        "search_code",
        "read_text",
        "inspect_metadata",
        "write_text",
        "dump_objects",
        "load_changes",
        "check_configuration",
        "update_database",
        "run_test",
        "invalid_input",
        "capability_unavailable",
        "platform_startup",
        "tool_startup",
        "lock_conflict",
        "session_conflict",
        "dump",
        "load",
        "configuration_check",
        "database_update",
        "acceptance_test",
        "internal",
    }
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
    for marker, label in _FORM_ACCEPTANCE_REASON_DETAILS:
        if marker in detail:
            return label
    for marker, label in _VERIFICATION_REASON_DETAILS:
        if marker in detail:
            return label
    for marker, label in _GENERAL_REASON_DETAILS:
        if marker in detail:
            return label
    return "none"


def _safe_diagnostic_enum_value(value: object) -> str:
    if value is None:
        return "none"
    raw = getattr(value, "value", None)
    if not isinstance(raw, str) or raw not in _SAFE_DIAGNOSTIC_ENUM_VALUES:
        return "other"
    return raw


def _install_luna_planner_observer() -> None:
    if os.path.basename(sys.argv[0]).casefold() not in _LUNA_PLANNER_ENTRYPOINTS:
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


def _install_luna_metadata_observer() -> None:
    if os.path.basename(sys.argv[0]).casefold() != "run_realistic_luna_canary.py":
        return

    from agent.metadata_executor import MetadataExecutor
    from integrations.cc_1c_skills.metadata import PinnedMetadataEditor

    original_add_attribute = PinnedMetadataEditor.add_attribute

    async def observed_add_attribute(self: Any, *args: Any, **kwargs: Any) -> Any:
        started = perf_counter()
        result = await original_add_attribute(self, *args, **kwargs)
        failure = getattr(result, "failure", None)
        print(
            "Luna metadata authoring result: "
            f"status={_safe_diagnostic_enum_value(getattr(result, 'status', None))} "
            f"failure_kind={_safe_diagnostic_enum_value(getattr(failure, 'kind', None))} "
            "failure_mutation_state="
            f"{_safe_diagnostic_enum_value(getattr(failure, 'mutation_state', None))} "
            f"retryability={_safe_diagnostic_enum_value(getattr(failure, 'retryability', None))} "
            f"elapsed_seconds={max(0.0, perf_counter() - started):.3f}",
            flush=True,
        )
        return result

    PinnedMetadataEditor.add_attribute = observed_add_attribute  # type: ignore[method-assign]

    original_execute = MetadataExecutor.execute

    async def observed_execute(self: Any, *args: Any, **kwargs: Any) -> Any:
        started = perf_counter()
        result = await original_execute(self, *args, **kwargs)
        state = getattr(result, "state", None)
        attempts = getattr(state, "attempts", ())
        attempt = attempts[-1] if attempts else None
        outcomes = () if attempt is None else getattr(attempt, "tool_outcomes", ())
        last = outcomes[-1] if outcomes else None
        changed = () if attempt is None else getattr(attempt, "changed_resources", ())
        diff_evidence = () if attempt is None else getattr(attempt, "diff_evidence_ids", ())
        print(
            "Luna metadata executor result: "
            f"attempt_status={_safe_diagnostic_enum_value(getattr(attempt, 'status', None))} "
            f"tool_outcomes={len(outcomes)} "
            f"last_capability={_safe_diagnostic_enum_value(getattr(last, 'capability', None))} "
            f"last_status={_safe_diagnostic_enum_value(getattr(last, 'status', None))} "
            f"last_failure_kind={_safe_diagnostic_enum_value(getattr(last, 'failure_kind', None))} "
            "last_mutation_state="
            f"{_safe_diagnostic_enum_value(getattr(last, 'mutation_state', None))} "
            f"last_retryability={_safe_diagnostic_enum_value(getattr(last, 'retryability', None))} "
            f"changed_resources={len(changed)} diff_evidence={len(diff_evidence)} "
            f"elapsed_seconds={max(0.0, perf_counter() - started):.3f}",
            flush=True,
        )
        return result

    MetadataExecutor.execute = observed_execute  # type: ignore[method-assign]


_install_luna_planner_observer()
_install_luna_metadata_observer()
