from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from agent._planner_types import PlanningResult
from agent.discovery import DiscoveryBundle
from agent.state import TaskState
from integrations.local_runtime import LocalRuntimeSession
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.workspace import WorkspacePath

_SAFE_STAGE_TOKEN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PROCESS_EXIT = re.compile(r"(?:^|\s)exit_code=(-?[0-9]+|none)(?:\s|$)")
_LUNA_MARKER = "[BenchmarkLunaBroken]"
_PLANNER_SEMANTIC_REASON_CLASSES = (
    ("semantic form intent must use a configuration-target resource", "form-resource-kind"),
    ("semantic form target must use either", "form-target-shape"),
    ("semantic form target object type", "form-object-type"),
    ("semantic form target markers must be", "form-target-markers"),
    ("invalid semantic form target", "form-target-invalid"),
    ("semantic form target is not canonical", "form-target-canonical"),
    ("semantic form plan requires configuration-change mutation class", "form-mutation-class"),
    ("semantic form plan requires exactly one mutating form target", "form-target-count"),
    ("semantic form plan cannot use generic write_text", "form-write-text"),
    ("form-only plan cannot pre-authorize updatedbcfg", "form-update-preauthorized"),
    ("semantic form plan requires one exact dump-backed authoring step", "form-dump-step"),
    ("semantic form plan requires one exact partial-load step", "form-partial-load-step"),
    ("form partial-load step must depend on", "form-load-dependency"),
    (
        "metadata/form change requires a required designer acceptance criterion",
        "form-designer-criterion",
    ),
    (
        "form/mixed change requires a required enterprise acceptance criterion",
        "form-enterprise-criterion",
    ),
    ("designer verification requires semantic capability", "designer-capability"),
    ("enterprise verification requires semantic capability", "enterprise-capability"),
    ("mutates flag contradicts", "step-effects"),
    ("does not accept resource kind", "resource-capability"),
    ("lacks matching verification", "criterion-verification-missing"),
    ("kind does not match", "criterion-verification-kind"),
    ("native provider/mcp tool", "native-tool-reference"),
    ("required_capabilities", "required-capabilities"),
    ("unknown evidence", "provenance-unknown-evidence"),
    ("not linked to its cited discovery evidence", "provenance-unlinked-evidence"),
    ("change_class", "change-class"),
    ("resource kind", "resource-kind"),
    ("resource ids must not contain duplicates", "duplicate-field"),
    ("plan resources must be within the bounded size", "plan-bounds"),
    ("resource discovery_step_id must reference a plan step", "step-binding"),
    ("step kind must be a planstepkind", "step-kind"),
    ("executable plan requires an implementation step", "missing-implementation"),
    ("replanning must preserve existing acceptance criterion ids", "replanning-criteria"),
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
    ("acceptance object target", "acceptance-object-grounding"),
    ("acceptance target", "acceptance-target-grounding"),
    ("acceptance expected value", "acceptance-expected-grounding"),
)


_SAFE_STAGE_REASON_PREFIXES = (
    ("initial authoring context unavailable", "authoring-context"),
    ("initial implementation model turn failed", "authoring-model-turn"),
    ("invalid initial implementation model output", "authoring-invalid-output"),
    ("initial implementation patch is outside", "authoring-path-boundary"),
    ("source patch expected_sha256 is stale or fabricated", "authoring-sha-boundary"),
    ("planner semantic validation failed", "planner-semantic-validation"),
    ("planner state validation failed", "planner-state-validation"),
    (
        "planner model-turn budget exhausted before a valid corrected plan",
        "planner-correction-budget",
    ),
    ("planner model-turn budget exhausted before final decision", "planner-turn-budget"),
    (
        "planner semantic correction requested additional follow-up tools",
        "planner-correction-follow-up",
    ),
    (
        "planner final decision turn requested additional follow-up tools",
        "planner-final-follow-up",
    ),
    ("planner source follow-up call budget exhausted", "planner-follow-up-budget"),
    ("planner source follow-up evidence budget exhausted", "planner-evidence-budget"),
    ("required semantic capabilities are unavailable", "capability-unavailable"),
    (
        "code-only executor does not support implementation capabilities",
        "executor-implementation-capability",
    ),
    ("code-only executor does not support extension source edits", "executor-extension-source"),
    ("code-only executor does not support", "executor-capability"),
    ("code-only executor requires", "executor-contract"),
    ("executor ", "executor-contract"),
    ("every mutating source resource requires", "executor-plan-contract"),
    ("partial load step must", "executor-plan-contract"),
    ("first-attempt source edits", "executor-edit-contract"),
    ("workspace baseline failed", "workspace-baseline"),
    ("attempt metadata is invalid", "attempt-metadata"),
    ("form attempt requires executing taskstate", "form-state"),
    ("executor requires a durable current plan revision", "executor-plan-revision"),
    ("executor plan is not the current taskstate plan", "executor-plan-current"),
    (
        "executor plan criteria contracts do not match current taskstate criteria",
        "executor-plan-criteria",
    ),
    (
        "current durable plan revision lacks one canonical executable-plan digest",
        "executor-plan-digest-missing",
    ),
    (
        "supplied executable plan does not match the durable plan revision digest",
        "executor-plan-digest-mismatch",
    ),
    ("form executor requires a semantic form plan", "form-plan"),
    ("form executor cannot run unresolved discovery steps", "form-unresolved-discovery"),
    ("form operation ", "form-operation"),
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
    planner_outcomes: list[str] = field(default_factory=list)
    authoring_outcomes: list[str] = field(default_factory=list)
    executor_outcomes: list[str] = field(default_factory=list)
    orchestrator_outcomes: list[str] = field(default_factory=list)
    write_proposal_outcomes: list[str] = field(default_factory=list)
    enterprise_backend_outcomes: list[str] = field(default_factory=list)
    final_review_candidates: list[str] = field(default_factory=list)
    final_review_turns: list[str] = field(default_factory=list)
    final_review_outcomes: list[str] = field(default_factory=list)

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
    semantic_prefix = "planner semantic validation failed:"
    if lowered.startswith(semantic_prefix):
        detail = lowered[len(semantic_prefix) :].strip()
        for marker, category in _PLANNER_SEMANTIC_REASON_CLASSES:
            if marker in detail:
                return f"planner-semantic-{category}"
        return "planner-semantic-other"
    for marker, category in _PLANNER_SEMANTIC_REASON_CLASSES:
        if marker in lowered:
            return f"executor-semantic-{category}"
    if lowered.startswith("failure_signature=") and "; final_review=" in lowered:
        final_review = lowered.split("; final_review=", 1)[1]
        if final_review.startswith("adversarial review candidate changed"):
            return "final-review-stale"
        if final_review.startswith("adversarial review context unavailable"):
            return "final-review-context"
        if final_review.startswith("adversarial development review"):
            return "final-review-precondition"
        if final_review.startswith("adversarial review round budget exhausted"):
            return "final-review-budget"
        if final_review.startswith(
            (
                "final review model did not return usable structured output",
                "invalid final review output",
            )
        ):
            return "final-review-model-output"
        return "final-review-blocked"
    for prefix, category in _SAFE_STAGE_REASON_PREFIXES:
        if lowered.startswith(prefix):
            return category
    digest = hashlib.sha256(reason.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"other-{digest}"


def _safe_review_path_shape(resource: object) -> str:
    if not isinstance(resource, str) or not resource.strip():
        return "unknown"
    parts = resource.replace("\\", "/").split("/")
    scope = parts[0] if parts and parts[0] in {"extension", "base_configuration"} else "workspace"
    start = 1 if scope != "workspace" else 0
    if len(parts) == start + 1 and parts[start] == "Configuration.xml":
        return f"{scope}/Configuration.xml"
    if len(parts) > start + 1 and parts[start] in {"Catalogs", "Documents"}:
        safe = list(parts[start:])
        safe[1] = "<object>.xml" if safe[1].casefold().endswith(".xml") else "<object>"
        if len(safe) > 3 and safe[2] == "Forms":
            safe[3] = "<form>.xml" if safe[3].casefold().endswith(".xml") else "<form>"
        return "/".join((scope, *safe))
    suffix = Path(parts[-1]).suffix.casefold() if parts else ""
    kind = {".xml": "other-xml", ".bsl": "other-bsl"}.get(suffix, "other")
    return f"{scope}/<{kind}>"


def _safe_review_path_shapes(resources: object) -> str:
    if not isinstance(resources, tuple):
        return "unknown"
    shapes = sorted({_safe_review_path_shape(item) for item in resources})
    return ",".join(shapes[:12]) if shapes else "none"


def _safe_final_review_reason(reason: object) -> str:
    if not isinstance(reason, str) or not reason.strip():
        return "none"
    lowered = reason.strip().casefold()
    markers = (
        ("truncat", "truncated-context"),
        ("materializer", "materializer"),
        ("provenance", "materializer"),
        ("adopt", "adoption"),
        ("scaffold", "adoption"),
        ("module", "adoption"),
        ("unrelated", "change-surface"),
        ("change-surface", "change-surface"),
        ("changed resource", "change-surface"),
        ("evidence", "evidence-gap"),
        ("insufficient", "evidence-gap"),
        ("missing", "evidence-gap"),
        ("cannot confirm", "evidence-gap"),
        ("cannot determine", "evidence-gap"),
        ("cannot verify", "evidence-gap"),
        ("unable to verify", "evidence-gap"),
        ("documentation", "documentation"),
        ("standard", "documentation"),
        ("verification", "verification"),
        ("runtime", "verification"),
        ("load", "verification"),
        ("designer", "verification"),
        ("form", "form-semantics"),
        ("control", "form-semantics"),
        ("attribute", "form-semantics"),
    )
    for marker, category in markers:
        if marker in lowered:
            return category
    digest = hashlib.sha256(reason.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"other-{digest}"


def _safe_stage_outcome(result: Any) -> str:
    decision = _safe_stage_token(getattr(result, "decision", None))
    reason_class = _safe_stage_reason(getattr(result, "reason", None))
    failure = getattr(result, "model_failure", None)
    failure_kind = (
        _safe_stage_token(getattr(failure, "kind", None)) if failure is not None else "none"
    )
    return f"{decision}:{reason_class}:model-{failure_kind}"


def _normalize_logical_text(text: str) -> str:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _classify_luna_write_proposal(before: str, proposed: str) -> str:
    current = _normalize_logical_text(before)
    candidate = _normalize_logical_text(proposed)
    if current.count(_LUNA_MARKER) != 1:
        return "marker-baseline-unavailable"
    expected = current.replace(_LUNA_MARKER, "", 1)
    if candidate == expected:
        return "exact-marker-removal"
    if _LUNA_MARKER in candidate:
        return "marker-still-present"
    return "marker-removed-with-other-changes"


def _safe_enterprise_process_status(result: Any) -> tuple[bool, str, bool]:
    process_status_present = False
    process_exit_code = "unavailable"
    stderr_present = False
    for diagnostic in getattr(result, "diagnostics", ()):
        code = getattr(diagnostic, "code", None)
        message = getattr(diagnostic, "message", None)
        if code != "enterprise.process-status" or not isinstance(message, str):
            continue
        process_status_present = True
        match = _PROCESS_EXIT.search(message)
        if match is not None:
            process_exit_code = match.group(1)
        stderr_present = "stderr_present=true" in message.casefold()
        break
    return process_status_present, process_exit_code, stderr_present


def _stage_outcomes(telemetry: DiscoveryTelemetry, stage: str) -> list[str]:
    if stage == "planner":
        return telemetry.planner_outcomes
    if stage == "authoring":
        return telemetry.authoring_outcomes
    if stage == "executor":
        return telemetry.executor_outcomes
    if stage == "orchestrator":
        return telemetry.orchestrator_outcomes
    raise ValueError("unsupported realistic diagnostic stage")


def _instrument_stage_method(
    telemetry: DiscoveryTelemetry,
    owner: Any,
    attribute: str,
    stage: str,
    *,
    task_id: str,
) -> None:
    original = getattr(owner, attribute, None) if owner is not None else None
    if not callable(original):
        print(
            f"Realistic stage instrumentation: task={task_id} stage={stage} unavailable",
            flush=True,
        )
        return

    async def observed(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await original(*args, **kwargs)
        except BaseException:
            outcome = "raised:exception:model-none"
            _stage_outcomes(telemetry, stage).append(outcome)
            print(
                f"Realistic stage result: task={task_id} stage={stage} outcome={outcome}",
                flush=True,
            )
            raise
        outcome = _safe_stage_outcome(result)
        _stage_outcomes(telemetry, stage).append(outcome)
        print(
            f"Realistic stage result: task={task_id} stage={stage} outcome={outcome}",
            flush=True,
        )
        return result

    setattr(owner, attribute, observed)


def _runtime_executor_candidates(orchestrator: Any) -> tuple[Any, ...]:
    pending = [orchestrator]
    owners_seen: set[int] = set()
    executors: list[Any] = []
    executors_seen: set[int] = set()

    while pending:
        owner = pending.pop()
        if owner is None or id(owner) in owners_seen:
            continue
        owners_seen.add(id(owner))

        for attribute in ("_executor", "_metadata_executor", "_form_executor"):
            executor = getattr(owner, attribute, None)
            if executor is None or id(executor) in executors_seen:
                continue
            executors_seen.add(id(executor))
            executors.append(executor)

        for attribute in ("_base", "_inner", "_extension"):
            nested = getattr(owner, attribute, None)
            if nested is not None:
                pending.append(nested)

    return tuple(executors)


def _runtime_reviewers(orchestrator: Any) -> tuple[Any, ...]:
    pending = [orchestrator]
    owners_seen: set[int] = set()
    reviewers: list[Any] = []
    reviewers_seen: set[int] = set()

    while pending:
        owner = pending.pop()
        if owner is None or id(owner) in owners_seen:
            continue
        owners_seen.add(id(owner))
        verifier = getattr(owner, "_verifier", None)
        gate = getattr(verifier, "_gate", None)
        reviewer = getattr(gate, "_reviewer", None)
        if reviewer is not None and id(reviewer) not in reviewers_seen:
            reviewers_seen.add(id(reviewer))
            reviewers.append(reviewer)
        for attribute in ("_base", "_inner", "_extension"):
            nested = getattr(owner, attribute, None)
            if nested is not None:
                pending.append(nested)

    return tuple(reviewers)


class _FinalReviewModelObserver:
    def __init__(self, inner: Any, telemetry: DiscoveryTelemetry, task_id: str) -> None:
        self._inner = inner
        self._telemetry = telemetry
        self._task_id = task_id

    async def invoke(
        self,
        request: Any,
        controls: Any = DEFAULT_MODEL_CONTROLS,
    ) -> Any:
        result = await self._inner.invoke(request, controls)
        if not bool(getattr(result, "succeeded", False)):
            failure = getattr(result, "failure", None)
            kind = _safe_stage_token(getattr(failure, "kind", None))
            outcome = f"failed:{kind}"
        else:
            tool_calls = tuple(getattr(result, "tool_calls", ()))
            if tool_calls:
                names = sorted(
                    {
                        _safe_stage_token(getattr(call, "name", None))
                        for call in tool_calls
                    }
                )
                outcome = "tools:" + ",".join(names[:3])
            else:
                payload = getattr(result, "structured_output_json", None)
                decision = "other"
                if isinstance(payload, str):
                    try:
                        decoded = json.loads(payload)
                    except json.JSONDecodeError:
                        decoded = None
                    if isinstance(decoded, dict):
                        value = decoded.get("decision")
                        if isinstance(value, str) and _SAFE_STAGE_TOKEN.fullmatch(value):
                            decision = value
                outcome = f"decision:{decision}"
        self._telemetry.final_review_turns.append(outcome)
        print(
            f"Realistic final review turn: task={self._task_id} outcome={outcome}",
            flush=True,
        )
        return result


def _instrument_final_review(
    telemetry: DiscoveryTelemetry,
    orchestrator: Any,
    *,
    task_id: str,
) -> None:
    reviewers = _runtime_reviewers(orchestrator)
    if not reviewers:
        print(
            f"Realistic final review instrumentation: task={task_id} unavailable",
            flush=True,
        )
        return

    for reviewer in reviewers:
        original = getattr(reviewer, "review", None)
        if not callable(original):
            continue
        model = getattr(reviewer, "_model", None)
        if model is not None and not isinstance(model, _FinalReviewModelObserver):
            reviewer._model = _FinalReviewModelObserver(model, telemetry, task_id)

        async def observed(
            candidate: Any,
            *args: Any,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            compact = False
            for evidence in getattr(candidate, "evidence", ()):
                if getattr(evidence, "evidence_id", None) != "final-review-diff":
                    continue
                try:
                    payload = json.loads(getattr(evidence, "content", ""))
                except (TypeError, json.JSONDecodeError):
                    break
                compact = payload.get("compact_form_review") is True
                break
            reasons = tuple(getattr(candidate, "truncation_reasons", ()))
            safe_reasons = ",".join(
                reason
                for reason in reasons
                if isinstance(reason, str) and _SAFE_STAGE_TOKEN.fullmatch(reason)
            )
            changed_resources = getattr(candidate, "changed_resources", ())
            candidate_outcome = (
                f"truncated={str(bool(getattr(candidate, 'truncated', False))).lower()};"
                f"reasons={safe_reasons or 'none'};"
                f"compact={str(compact).lower()};"
                f"evidence={len(getattr(candidate, 'evidence', ()))};"
                f"changed={len(changed_resources)};"
                f"path_shapes={_safe_review_path_shapes(changed_resources)}"
            )
            telemetry.final_review_candidates.append(candidate_outcome)
            print(
                f"Realistic final review candidate: task={task_id} {candidate_outcome}",
                flush=True,
            )
            invocation = await _original(candidate, *args, **kwargs)
            review_result = getattr(invocation, "result", None)
            decision = _safe_stage_token(getattr(review_result, "decision", None))
            reason_class = _safe_final_review_reason(getattr(review_result, "reason", None))
            outcome = f"{decision}:{reason_class}"
            telemetry.final_review_outcomes.append(outcome)
            print(
                f"Realistic final review result: task={task_id} outcome={outcome}",
                flush=True,
            )
            return invocation

        reviewer.review = observed


def _instrument_write_proposal(
    telemetry: DiscoveryTelemetry,
    session: LocalRuntimeSession,
    *,
    task_id: str,
) -> None:
    recovery = getattr(session, "recovery", None)
    tools = getattr(recovery, "_tools", None)
    original = getattr(tools, "write_text", None)
    workspace = getattr(session, "workspace", None)
    read_bytes = getattr(workspace, "read_bytes", None)
    if not callable(original) or not callable(read_bytes):
        return

    async def observed(path: Any, content: Any, *args: Any, **kwargs: Any) -> Any:
        outcome = "unavailable"
        path_value = getattr(path, "value", None)
        if isinstance(path_value, str) and isinstance(content, str):
            try:
                before = read_bytes(WorkspacePath(path_value)).decode("utf-8-sig")
            except (OSError, UnicodeError, ValueError):
                pass
            else:
                outcome = _classify_luna_write_proposal(before, content)
        telemetry.write_proposal_outcomes.append(outcome)
        print(
            f"Realistic write proposal: task={task_id} outcome={outcome}",
            flush=True,
        )
        return await original(path, content, *args, **kwargs)

    cast(Any, tools).write_text = observed


def _instrument_enterprise_backend(
    telemetry: DiscoveryTelemetry,
    session: LocalRuntimeSession,
    *,
    task_id: str,
) -> None:
    enterprise = getattr(session, "enterprise", None)
    backend = getattr(enterprise, "_backend", None)
    original = getattr(backend, "run", None)
    if not callable(original):
        return

    async def observed(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        outcome = _safe_stage_token(getattr(result, "outcome", None))
        telemetry.enterprise_backend_outcomes.append(outcome)
        process_status_present, process_exit_code, stderr_present = _safe_enterprise_process_status(
            result
        )
        print(
            "Realistic Enterprise backend result: "
            f"task={task_id} outcome={outcome} "
            f"process_status_present={str(process_status_present).lower()} "
            f"process_exit_code={process_exit_code} "
            f"stderr_present={str(stderr_present).lower()} "
            f"execution_started={str(bool(getattr(result, 'execution_started', False))).lower()} "
            f"cleanup_confirmed={str(bool(getattr(result, 'cleanup_confirmed', False))).lower()}",
            flush=True,
        )
        return result

    cast(Any, backend).run = observed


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
        try:
            result = cast(
                PlanningResult,
                await original(
                    state,
                    discovery,
                    now=now,
                    model_controls=model_controls,
                    operation_controls=operation_controls,
                ),
            )
        except BaseException:
            outcome = "raised:exception:model-none"
            telemetry.planner_outcomes.append(outcome)
            print(
                f"Realistic stage result: task={task_id} stage=planner outcome={outcome}",
                flush=True,
            )
            raise
        outcome = _safe_stage_outcome(result)
        telemetry.planner_outcomes.append(outcome)
        print(
            f"Realistic stage result: task={task_id} stage=planner outcome={outcome}",
            flush=True,
        )
        return result

    cast(Any, planner).plan = observed_plan

    authoring = getattr(session.runner, "_authoring", None)
    orchestrator = getattr(session.runner, "_orchestrator", None)
    executors = _runtime_executor_candidates(orchestrator)
    _instrument_stage_method(
        telemetry,
        authoring,
        "author",
        "authoring",
        task_id=task_id,
    )
    if executors:
        for executor in executors:
            _instrument_stage_method(
                telemetry,
                executor,
                "execute",
                "executor",
                task_id=task_id,
            )
    else:
        print(
            f"Realistic stage instrumentation: task={task_id} stage=executor unavailable",
            flush=True,
        )
    _instrument_stage_method(
        telemetry,
        orchestrator,
        "run",
        "orchestrator",
        task_id=task_id,
    )
    _instrument_final_review(telemetry, orchestrator, task_id=task_id)
    _instrument_write_proposal(telemetry, session, task_id=task_id)
    _instrument_enterprise_backend(telemetry, session, task_id=task_id)
    return telemetry


__all__ = ["DiscoveryTelemetry", "instrument_realistic_discovery"]
