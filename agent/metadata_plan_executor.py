from __future__ import annotations

from typing import cast

from tools.metadata import MetadataTools
from tools.onec import DEFAULT_CONTROLS, OneCTools, OperationControls
from tools.workspace import Workspace

from ._executor_ops import BeforeLoadReview
from ._executor_types import ExecutionResult
from ._planner_types import Plan
from .extension_metadata_attestation import (
    ExtensionMetadataInspectionWorkspace,
    IndependentlyInspectedExtensionMetadataTools,
)
from .metadata_executor import (
    InitialDumpAdditionalPaths,
    MetadataExecutor,
    _blocked_before_attempt,
)
from .state import TaskState


class MetadataPlanExecutor:
    """Product-level metadata executor bound exclusively to the durable plan intent."""

    def __init__(
        self,
        metadata_tools: MetadataTools,
        tools: OneCTools,
        workspace: Workspace,
        *,
        before_load_review: BeforeLoadReview | None = None,
        initial_dump_additional_paths: InitialDumpAdditionalPaths | None = None,
    ) -> None:
        inspection = getattr(workspace, "inspect_metadata", None)
        effective_metadata_tools = (
            IndependentlyInspectedExtensionMetadataTools(
                metadata_tools,
                cast(ExtensionMetadataInspectionWorkspace, workspace),
            )
            if callable(inspection)
            else metadata_tools
        )
        self._delegate = MetadataExecutor(
            effective_metadata_tools,
            tools,
            workspace,
            before_load_review=before_load_review,
            initial_dump_additional_paths=initial_dump_additional_paths,
        )

    async def execute(
        self,
        state: TaskState,
        plan: Plan,
        *,
        attempt_id: str,
        now: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExecutionResult:
        if len(plan.metadata_requests) != 1:
            return _blocked_before_attempt(
                state,
                "metadata plan executor requires exactly one digest-bound metadata request",
                now=now,
            )
        planned = plan.metadata_requests[0]
        return await self._delegate.execute(
            state,
            plan,
            planned.request,
            attempt_id=attempt_id,
            now=now,
            controls=controls,
        )


__all__ = ["MetadataPlanExecutor"]
