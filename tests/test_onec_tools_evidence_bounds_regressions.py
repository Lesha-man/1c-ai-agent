from __future__ import annotations

import pytest

from tools.onec import (
    MAX_TEST_SUMMARY_CHARS,
    CapabilityName,
    EvidenceKind,
    EvidenceRef,
    OperationResult,
    OperationScope,
    OperationStatus,
)
from tools.onec import TestObservation as Observation
from tools.onec import TestScenarioId as ScenarioId


def _native_result() -> EvidenceRef:
    return EvidenceRef(
        evidence_id="native-result",
        kind=EvidenceKind.NATIVE_RESULT,
        location="artifacts/update-db-result.xml",
    )


def test_update_database_success_requires_authoritative_evidence() -> None:
    with pytest.raises(ValueError, match="update_database requires authoritative"):
        OperationResult[None](
            operation=CapabilityName.UPDATE_DATABASE,
            status=OperationStatus.SUCCEEDED,
            duration_seconds=0.1,
            scope=OperationScope.full(),
        )

    result = OperationResult[None](
        operation=CapabilityName.UPDATE_DATABASE,
        status=OperationStatus.SUCCEEDED,
        duration_seconds=0.1,
        scope=OperationScope.full(),
        evidence=(_native_result(),),
    )
    assert result.succeeded


def test_test_observation_summary_is_bounded() -> None:
    scenario = ScenarioId("fixture.acceptance")
    observation = Observation(
        scenario=scenario,
        passed=True,
        summary="x" * MAX_TEST_SUMMARY_CHARS,
    )
    assert len(observation.summary) == MAX_TEST_SUMMARY_CHARS

    with pytest.raises(ValueError, match="summary exceeds the contract bound"):
        Observation(
            scenario=scenario,
            passed=False,
            summary="x" * (MAX_TEST_SUMMARY_CHARS + 1),
        )


def test_public_contract_types_remain_owned_by_tools_onec() -> None:
    assert CapabilityName.__module__ == "tools.onec"
    assert EvidenceRef.__module__ == "tools.onec"
    assert OperationScope.__module__ == "tools.onec"
    assert OperationResult.__module__ == "tools.onec"
    assert Observation.__module__ == "tools.onec"
