from __future__ import annotations

from typing import Any, cast

from agent.change_policy import MutationTarget
from agent.final_review_followup import ReadOnlyFinalReviewer
from agent.final_review_runtime import FinalReviewAcceptanceVerifier, FinalReviewGate
from agent.orchestrator import RepairOrchestrator
from tools.model import ModelGateway
from tools.onec import OneCTools
from tools.workspace import Workspace


class RuntimeFinalReviewError(RuntimeError):
    pass


def attach_runtime_final_review(
    orchestrator: object,
    workspace: Workspace,
    model: ModelGateway,
) -> None:
    """Install final review on the concrete repair orchestrator(s) before wrappers are added."""

    if isinstance(orchestrator, RepairOrchestrator):
        _attach(
            orchestrator,
            workspace,
            model,
            MutationTarget.BASE_CONFIGURATION.value,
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
    )
    _attach(
        extension,
        workspace,
        model,
        MutationTarget.EXTENSION.value,
    )


def _attach(
    orchestrator: RepairOrchestrator,
    workspace: Workspace,
    model: ModelGateway,
    mutation_target: str,
) -> None:
    current = getattr(orchestrator, "_verifier", None)
    if isinstance(current, FinalReviewAcceptanceVerifier):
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
    reviewer = ReadOnlyFinalReviewer(model, cast(OneCTools, tools))
    gate = FinalReviewGate(
        workspace,
        reviewer,
        mutation_target=mutation_target,
    )
    cast(Any, orchestrator)._verifier = FinalReviewAcceptanceVerifier(current, gate)


__all__ = [
    "RuntimeFinalReviewError",
    "attach_runtime_final_review",
]
