from __future__ import annotations

from agent.retry import _is_metadata_authoring_outcome
from agent.state import MutationState, ToolOutcome, ToolOutcomeStatus
from tests.executor_test_support import NOW
from tools.metadata import MetadataOperationName
from tools.onec import CapabilityName


def _outcome(operation: MetadataOperationName) -> ToolOutcome:
    return ToolOutcome.bounded(
        operation_id=f"attempt:2:{operation.value}",
        capability=CapabilityName.WRITE_TEXT,
        status=ToolOutcomeStatus.SUCCEEDED,
        mutation_state=MutationState.KNOWN_SUCCEEDED,
        recorded_at=NOW,
    )


def test_retry_recognizes_every_repository_metadata_authoring_operation() -> None:
    assert _is_metadata_authoring_outcome(_outcome(MetadataOperationName.ADD_ATTRIBUTE))
    assert _is_metadata_authoring_outcome(
        _outcome(MetadataOperationName.ADD_TABULAR_SECTION_ATTRIBUTE)
    )
