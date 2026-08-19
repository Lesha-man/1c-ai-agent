from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

from agent._planner_documentation import documentation_follow_up_evidence
from agent._planner_types import PlanningResult
from agent.discovery import DiscoveryBundle
from agent.state import TaskState
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.onec_docs import DocumentationResult, DocumentationSnippet

_MAX_DIAGNOSTIC_CHARS = 2048


@dataclass(slots=True)
class DocumentationRuntimeTelemetry:
    lookup_attempts: int = 0
    results: list[DocumentationResult] = field(default_factory=list)
    evidence_by_id: dict[str, DocumentationSnippet] = field(default_factory=dict)
    consumed_by_sha256: dict[str, set[str]] = field(default_factory=dict)
    last_exception: str | None = None

    def record_result(self, result: DocumentationResult) -> None:
        self.results.append(result)
        self.last_exception = None
        for snippet in result.snippets:
            evidence_id = documentation_follow_up_evidence((snippet,))[0].segment_id
            self.evidence_by_id[evidence_id] = snippet

    def record_exception(self, exc: Exception) -> None:
        message = " ".join(str(exc).split())
        self.last_exception = f"{type(exc).__name__}: {message}"[:_MAX_DIAGNOSTIC_CHARS]

    def record_plan(self, result: PlanningResult) -> None:
        if result.plan is None:
            return
        for evidence_id in result.plan.provenance_ids:
            snippet = self.evidence_by_id.get(evidence_id)
            if snippet is None:
                continue
            self.consumed_by_sha256.setdefault(snippet.content_sha256, set()).add(
                f"plan:{result.plan.plan_id}"
            )

    def record_repair_from_report(self, report: dict[str, object]) -> None:
        documentation = report.get("official_documentation")
        if not isinstance(documentation, dict):
            return
        repair = documentation.get("repair")
        if not isinstance(repair, dict):
            return
        raw = repair.get("materially_used_evidence_ids")
        if not isinstance(raw, list):
            return
        for evidence_id in raw:
            if not isinstance(evidence_id, str):
                continue
            snippet = self.evidence_by_id.get(evidence_id)
            if snippet is None:
                continue
            self.consumed_by_sha256.setdefault(snippet.content_sha256, set()).add(
                "repair:corrective"
            )

    def consumption(self, content_sha256: str) -> tuple[str, ...]:
        return tuple(sorted(self.consumed_by_sha256.get(content_sha256, set())))


def instrument_runtime_documentation(session: object) -> DocumentationRuntimeTelemetry:
    """Observe normal runtime docs retrieval without injecting benchmark context."""

    telemetry = DocumentationRuntimeTelemetry()
    runner = getattr(session, "runner", None)
    planner = getattr(runner, "_planner", None)
    documentation = getattr(planner, "_documentation", None)
    lookup = getattr(documentation, "lookup", None)
    plan = getattr(planner, "plan", None)
    if documentation is None or lookup is None or planner is None or plan is None:
        raise TypeError("Golden session does not expose normal runtime documentation seams")

    async def observed_lookup(
        request: Any,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> DocumentationResult:
        telemetry.lookup_attempts += 1
        try:
            result = cast(DocumentationResult, await lookup(request, controls))
        except Exception as exc:
            telemetry.record_exception(exc)
            raise
        telemetry.record_result(result)
        return result

    async def observed_plan(
        state: TaskState,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult:
        result = cast(
            PlanningResult,
            await plan(
                state,
                discovery,
                now=now,
                model_controls=model_controls,
                operation_controls=operation_controls,
            ),
        )
        telemetry.record_plan(result)
        return result

    cast(Any, documentation).lookup = observed_lookup
    cast(Any, planner).plan = observed_plan
    return telemetry


__all__ = ["DocumentationRuntimeTelemetry", "instrument_runtime_documentation"]
