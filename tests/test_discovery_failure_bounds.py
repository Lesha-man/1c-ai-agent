from agent.discovery import DiscoveryFailure
from tools.onec import CapabilityName, FailureKind, OperationStatus, Retryability


def test_failure_evidence_is_bounded() -> None:
    item = DiscoveryFailure.bounded(
        CapabilityName.SEARCH_CODE,
        "subject" * 1000,
        OperationStatus.FAILED,
        FailureKind.TIMEOUT,
        Retryability.SAFE,
        "message" * 2000,
    )
    assert item.truncated
    assert len(item.subject) <= 512
    assert len(item.message) <= 2048
