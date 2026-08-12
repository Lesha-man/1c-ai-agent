from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

import tools.onec as onec_tools
from tools.onec import (
    DEFAULT_CONTROLS,
    DEFAULT_OPERATION_TIMEOUT_SECONDS,
    MAX_DIAGNOSTIC_MESSAGE_CHARS,
    MAX_DIAGNOSTIC_RAW_CHARS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    CapabilityUnavailableError,
    ConfigurationTarget,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    ScopeKind,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)


def _full_result(
    *,
    status: OperationStatus,
    failure: OperationFailure | None = None,
) -> OperationResult[None]:
    evidence = (
        (
            EvidenceRef(
                evidence_id="configuration-check",
                kind=EvidenceKind.NATIVE_RESULT,
                location="artifacts/configuration-check.json",
            ),
        )
        if status is OperationStatus.SUCCEEDED
        else ()
    )
    return OperationResult(
        operation=CapabilityName.CHECK_CONFIGURATION,
        status=status,
        duration_seconds=0.01,
        scope=OperationScope.full(),
        evidence=evidence,
        failure=failure,
    )


class ScriptedOneCTools:
    """Minimal deterministic protocol fake used to prove orchestration-facing outcomes."""

    def __init__(
        self,
        check_results: Sequence[OperationResult[None]],
        load_results: Sequence[OperationResult[None]] = (),
    ) -> None:
        self._check_results = list(check_results)
        self._load_results = list(load_results)

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            (
                Capability(
                    name=CapabilityName.CHECK_CONFIGURATION,
                    available=True,
                    mutation_effect=MutationEffect.READ_ONLY,
                    supports_partial=False,
                    requires_baseline=False,
                    supports_cancellation=True,
                ),
                Capability(
                    name=CapabilityName.LOAD_CHANGES,
                    available=True,
                    mutation_effect=MutationEffect.INFOBASE,
                    supports_partial=True,
                    requires_baseline=True,
                    supports_cancellation=True,
                ),
            )
        )

    async def search_code(
        self, query: str, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        raise AssertionError("unexpected search_code call")

    async def read_text(
        self, path: SourcePath, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[TextSnapshot]:
        raise AssertionError("unexpected read_text call")

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        raise AssertionError("unexpected write_text call")

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        raise AssertionError("unexpected dump_objects call")

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if not self._load_results:
            raise AssertionError("scripted load results exhausted")
        return self._load_results.pop(0)

    async def check_configuration(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]:
        if not self._check_results:
            raise AssertionError("scripted check results exhausted")
        return self._check_results.pop(0)

    async def update_database(
        self, controls: OperationControls = DEFAULT_CONTROLS
    ) -> OperationResult[None]:
        raise AssertionError("unexpected update_database call")

    async def run_test(
        self,
        scenario: onec_tools.TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[onec_tools.TestObservation]:
        raise AssertionError("unexpected run_test call")


def test_source_path_is_canonical_and_safe() -> None:
    assert SourcePath(r"CommonModules\М\Ext\Module.bsl").value == "CommonModules/М/Ext/Module.bsl"

    for invalid in ("", ".", "../secret", "/absolute/path"):
        with pytest.raises(ValueError):
            SourcePath(invalid)


def test_configuration_target_and_resource_reference_are_semantic() -> None:
    target = ConfigurationTarget(" Document ", " Order ", (" Form ", " Main "))
    assert target.reference == "Document.Order.Form.Main"
    assert ResourceRef.from_target(target).identifier == target.reference

    with pytest.raises(ValueError):
        ConfigurationTarget("Document.Order", "Main")


def test_partial_and_full_scopes_cannot_be_ambiguous() -> None:
    resource = ResourceRef.from_source_path(SourcePath("src/module.bsl"))
    partial = OperationScope.partial((resource,))
    assert partial.kind is ScopeKind.PARTIAL
    assert partial.resources == (resource,)
    assert OperationScope.full().kind is ScopeKind.FULL

    with pytest.raises(ValueError):
        OperationScope.partial(())
    with pytest.raises(ValueError):
        OperationScope(ScopeKind.FULL, (resource,))


def test_diagnostic_bounded_truncates_native_output() -> None:
    diagnostic = Diagnostic.bounded(
        "native.stderr",
        "m" * (MAX_DIAGNOSTIC_MESSAGE_CHARS + 10),
        "r" * (MAX_DIAGNOSTIC_RAW_CHARS + 10),
    )
    assert len(diagnostic.message) == MAX_DIAGNOSTIC_MESSAGE_CHARS
    assert len(diagnostic.raw_excerpt) == MAX_DIAGNOSTIC_RAW_CHARS
    assert diagnostic.truncated


def test_manifest_reports_unavailable_capability_explicitly() -> None:
    manifest = CapabilityManifest(
        (
            Capability(
                name=CapabilityName.LOAD_CHANGES,
                available=False,
                mutation_effect=MutationEffect.INFOBASE,
                supports_partial=False,
                requires_baseline=True,
                supports_cancellation=False,
                limitations=("partial load unavailable",),
                unavailable_reason="1C_mcp is not configured",
            ),
        )
    )

    capability = manifest.get(CapabilityName.LOAD_CHANGES)
    assert capability is not None
    assert not capability.available
    assert capability.unavailable_reason == "1C_mcp is not configured"
    with pytest.raises(CapabilityUnavailableError):
        manifest.require(CapabilityName.LOAD_CHANGES)


def test_manifest_rejects_duplicates_and_invalid_baseline_policy() -> None:
    capability = Capability(
        name=CapabilityName.SEARCH_CODE,
        available=True,
        mutation_effect=MutationEffect.READ_ONLY,
        supports_partial=True,
        requires_baseline=False,
        supports_cancellation=True,
    )
    with pytest.raises(ValueError):
        CapabilityManifest((capability, capability))

    with pytest.raises(ValueError):
        Capability(
            name=CapabilityName.READ_TEXT,
            available=True,
            mutation_effect=MutationEffect.READ_ONLY,
            supports_partial=True,
            requires_baseline=True,
            supports_cancellation=False,
        )


def test_operation_controls_validate_timeout_and_deadline() -> None:
    controls = OperationControls(
        timeout_seconds=30,
        deadline=datetime(2026, 8, 11, 12, 0, tzinfo=UTC),
    )
    assert controls.timeout_seconds == 30
    assert DEFAULT_CONTROLS.timeout_seconds == DEFAULT_OPERATION_TIMEOUT_SECONDS

    with pytest.raises(ValueError):
        OperationControls(timeout_seconds=0)
    with pytest.raises(ValueError):
        OperationControls(deadline=datetime.fromisoformat("2026-08-11T12:00:00"))


def test_operation_result_enforces_structured_failure_invariants() -> None:
    success = _full_result(status=OperationStatus.SUCCEEDED)
    assert success.succeeded

    failure = OperationFailure(
        FailureKind.INVALID_INPUT,
        "invalid target",
        Retryability.NEVER,
    )
    failed = _full_result(status=OperationStatus.FAILED, failure=failure)
    assert not failed.succeeded

    with pytest.raises(ValueError):
        _full_result(status=OperationStatus.FAILED)
    with pytest.raises(ValueError):
        _full_result(status=OperationStatus.SUCCEEDED, failure=failure)
    with pytest.raises(ValueError):
        OperationResult(
            operation=CapabilityName.READ_TEXT,
            status=OperationStatus.FAILED,
            duration_seconds=0,
            scope=OperationScope.full(),
            value=TextSnapshot(SourcePath("module.bsl"), "stale"),
            failure=failure,
        )
    with pytest.raises(ValueError):
        OperationFailure(
            FailureKind.UNKNOWN_STATE,
            "mutation may have completed",
            Retryability.AFTER_RECONCILIATION,
            MutationState.NOT_MUTATED,
        )


@pytest.mark.asyncio
async def test_protocol_fake_exercises_all_required_failure_classes() -> None:
    scripted_check_results = [
        _full_result(status=OperationStatus.SUCCEEDED),
        _full_result(
            status=OperationStatus.FAILED,
            failure=OperationFailure(
                FailureKind.LOCK_CONFLICT,
                "fixture is locked",
                Retryability.SAFE,
            ),
        ),
        _full_result(
            status=OperationStatus.FAILED,
            failure=OperationFailure(
                FailureKind.INVALID_INPUT,
                "unsupported target",
                Retryability.NEVER,
            ),
        ),
        _full_result(
            status=OperationStatus.FAILED,
            failure=OperationFailure(
                FailureKind.TIMEOUT,
                "check timed out before mutation",
                Retryability.SAFE,
            ),
        ),
    ]
    unknown_load_result = OperationResult[None](
        operation=CapabilityName.LOAD_CHANGES,
        status=OperationStatus.UNKNOWN,
        duration_seconds=0.01,
        scope=OperationScope.full(),
        failure=OperationFailure(
            FailureKind.UNKNOWN_STATE,
            "tool response was lost after mutation started",
            Retryability.AFTER_RECONCILIATION,
            MutationState.UNKNOWN,
        ),
    )
    fake: OneCTools = ScriptedOneCTools(
        scripted_check_results,
        load_results=(unknown_load_result,),
    )

    outcomes = [await fake.check_configuration() for _ in scripted_check_results]
    outcomes.append(await fake.load_changes((SourcePath("module.bsl"),), OperationScope.full()))
    assert [result.status for result in outcomes] == [
        OperationStatus.SUCCEEDED,
        OperationStatus.FAILED,
        OperationStatus.FAILED,
        OperationStatus.FAILED,
        OperationStatus.UNKNOWN,
    ]
    assert outcomes[1].failure is not None
    assert outcomes[1].failure.retryability is Retryability.SAFE
    assert outcomes[2].failure is not None
    assert outcomes[2].failure.retryability is Retryability.NEVER
    assert outcomes[3].failure is not None
    assert outcomes[3].failure.kind is FailureKind.TIMEOUT
    assert outcomes[4].failure is not None
    assert outcomes[4].failure.mutation_state is MutationState.UNKNOWN


def test_protocol_has_no_generic_provider_escape_hatch() -> None:
    assert "call_tool" not in OneCTools.__dict__
    assert "call_mcp" not in OneCTools.__dict__
    assert "run_command" not in OneCTools.__dict__
