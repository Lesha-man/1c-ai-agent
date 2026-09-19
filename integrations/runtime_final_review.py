from __future__ import annotations

from typing import Any, cast

from agent._final_review_documentation import DocumentationSupplier
from agent._planner_documentation import PlannerDocumentationPort
from agent._repair_documentation import current_repair_operation_controls
from agent.change_policy import MutationTarget
from agent.final_review_documentation import DocumentationFinalReviewer
from agent.final_review_runtime import FinalReviewAcceptanceVerifier, FinalReviewGate
from agent.knowledge_context import KnowledgeTelemetry
from agent.orchestrator import RepairOrchestrator
from tools.model import ModelGateway
from tools.onec import OneCTools
from tools.onec_standards import OfficialStandardsProvider
from tools.workspace import Workspace


class RuntimeFinalReviewError(RuntimeError):
    pass


def attach_runtime_final_review(
    orchestrator: object,
    workspace: Workspace,
    model: ModelGateway,
    standards_provider: OfficialStandardsProvider | None = None,
    knowledge_telemetry: KnowledgeTelemetry | None = None,
) -> None:
    """Install one review gate before executor load and deterministic completion."""

    if isinstance(orchestrator, RepairOrchestrator):
        _attach(
            orchestrator,
            workspace,
            model,
            MutationTarget.BASE_CONFIGURATION.value,
            standards_provider,
            knowledge_telemetry,
        )
        return

    base = getattr(orchestrator, "_base", None)
    extension = getattr(orchestrator, "_extension", None)
    if not isinstance(base, RepairOrchestrator) or not isinstance(
        extension,
        RepairOrchestrator,
    ):
        raise RuntimeFinalReviewError(
            "configured orchestrator does not expose the final-review verifier seam"
        )
    _attach(
        base,
        workspace,
        model,
        MutationTarget.BASE_CONFIGURATION.value,
        standards_provider,
        knowledge_telemetry,
    )
    _attach(
        extension,
        workspace,
        model,
        MutationTarget.EXTENSION.value,
        standards_provider,
        knowledge_telemetry,
    )


def _attach(
    orchestrator: RepairOrchestrator,
    workspace: Workspace,
    model: ModelGateway,
    mutation_target: str,
    standards_provider: OfficialStandardsProvider | None,
    knowledge_telemetry: KnowledgeTelemetry | None,
) -> None:
    current = getattr(orchestrator, "_verifier", None)
    if isinstance(current, FinalReviewAcceptanceVerifier):
        orchestrator.bind_before_load_review(current._gate.run_before_load)
        return
    from agent.verifier import AcceptanceVerifier

    if not isinstance(current, AcceptanceVerifier):
        raise RuntimeFinalReviewError(
            "configured repair orchestrator does not expose the canonical verifier"
        )
    tools = getattr(current, "_tools", None)
    if tools is None or not hasattr(tools, "capabilities"):
        raise RuntimeFinalReviewError(
            "configured canonical verifier does not expose repository-owned semantic tools"
        )
    reviewer = DocumentationFinalReviewer(
        model,
        cast(OneCTools, tools),
        documentation_supplier=_documentation_supplier(orchestrator),
        standards_provider=standards_provider,
        knowledge_telemetry=knowledge_telemetry,
        operation_controls_supplier=lambda _controls: current_repair_operation_controls(),
    )
    gate = FinalReviewGate(
        workspace,
        reviewer,
        mutation_target=mutation_target,
    )
    orchestrator.bind_before_load_review(gate.run_before_load)
    cast(Any, orchestrator)._verifier = FinalReviewAcceptanceVerifier(current, gate)


def _documentation_supplier(orchestrator: RepairOrchestrator) -> DocumentationSupplier:
    def supply() -> PlannerDocumentationPort | None:
        repair_documentation = getattr(orchestrator._retry, "_documentation", None)
        service = getattr(repair_documentation, "_documentation", None)
        if service is None:
            return None
        if not callable(getattr(service, "cached", None)) or not callable(
            getattr(service, "lookup", None)
        ):
            raise RuntimeFinalReviewError(
                "configured repair documentation does not expose the official-docs port"
            )
        return cast(PlannerDocumentationPort, service)

    return supply


__all__ = [
    "RuntimeFinalReviewError",
    "attach_runtime_final_review",
]
