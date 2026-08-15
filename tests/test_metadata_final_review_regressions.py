from __future__ import annotations

import hashlib
from pathlib import Path
from typing import cast

import pytest

from agent._executor_types import ExecutionDecision
from agent.orchestrator import OrchestrationDecision, RepairOrchestrator
from agent.retry import RetryController
from integrations.cc_1c_skills.metadata import PinnedMetadataEditor
from integrations.llm import ScriptedModel
from integrations.onec_cli.process import ProcessOutcome
from tests.executor_test_support import NOW
from tests.test_cc_1c_metadata import (
    ScriptedRunner,
    _skills_root,
    _source_root,
    _with_string_attribute,
    _write_requested_xml,
)
from tests.test_cc_1c_metadata import (
    _request as editor_request,
)
from tests.test_metadata_executor import (
    EDITED_XML,
    PROVENANCE,
    SOURCE,
    SOURCE_WS,
    FakeMetadataTools,
    FakePlatformTools,
    MetadataWorkspace,
    _execute,
    _state_and_plan,
)
from tools.metadata import (
    AddAttributeRequest,
    MetadataAttestationResult,
    MetadataAttributeAttestation,
    MetadataEditResult,
    MetadataFailure,
    MetadataFailureKind,
    MetadataOperationName,
    MetadataTools,
)
from tools.onec import (
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationScope,
    OperationStatus,
    Retryability,
    SourcePath,
)
from tools.onec import (
    MutationState as ToolMutationState,
)


def _composite_string_boolean_attribute(name: str, length: int) -> str:
    return _with_string_attribute(name, length).replace(
        "<v8:Type>xs:string</v8:Type>",
        "<v8:Type>xs:string</v8:Type><v8:Type>xs:boolean</v8:Type>",
    )


def _attribute_with_collateral_change(name: str, length: int) -> str:
    return _with_string_attribute(name, length).replace(
        "<Properties><Name>GoldenItem</Name></Properties>",
        "<Properties><Name>GoldenItem</Name><Synonym>Changed</Synonym></Properties>",
    )


@pytest.mark.asyncio
async def test_editor_rejects_composite_type_that_contains_requested_scalar(tmp_path: Path) -> None:
    source = _source_root(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, 0, 0.01),
        lambda request: _write_requested_xml(
            request,
            _composite_string_boolean_attribute("НовыйРеквизит", 50),
        ),
    )
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(editor_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
    assert result.failure.mutation_state is ToolMutationState.MUTATED


@pytest.mark.asyncio
async def test_editor_rejects_same_file_collateral_metadata_churn(tmp_path: Path) -> None:
    source = _source_root(tmp_path)
    runner = ScriptedRunner(
        ProcessOutcome(True, 0, 0.01),
        lambda request: _write_requested_xml(
            request,
            _attribute_with_collateral_change("НовыйРеквизит", 50),
        ),
    )
    editor = PinnedMetadataEditor(source, _skills_root(tmp_path), runner)

    result = await editor.add_attribute(editor_request())

    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
    assert "outside the requested attribute addition" in result.failure.message


@pytest.mark.asyncio
async def test_editor_fails_closed_if_pinned_script_changes_after_construction(
    tmp_path: Path,
) -> None:
    source = _source_root(tmp_path)
    skills = _skills_root(tmp_path)
    runner = ScriptedRunner(ProcessOutcome(True, 0, 0.01))
    editor = PinnedMetadataEditor(source, skills, runner)
    script = skills / ".claude" / "skills" / "meta-edit" / "scripts" / "meta-edit.ps1"
    script.write_text("# tampered after attestation\n", encoding="utf-8")

    capability = editor.capabilities().get(MetadataOperationName.ADD_ATTRIBUTE)
    result = await editor.add_attribute(editor_request())

    assert capability is not None and not capability.available
    assert capability.unavailable_reason is not None
    assert result.status is OperationStatus.FAILED
    assert result.failure is not None
    assert result.failure.kind is MetadataFailureKind.SOURCE_VALIDATION
    assert runner.calls == []


class _NormalizingMetadata(FakeMetadataTools):
    async def attest_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataAttestationResult:
        del controls
        self.attest_calls += 1
        current = self.workspace.read_bytes(SOURCE_WS)
        return MetadataAttestationResult(
            MetadataOperationName.ADD_ATTRIBUTE,
            OperationStatus.SUCCEEDED,
            0.01,
            request,
            attestation=MetadataAttributeAttestation(
                request.target,
                request.attribute,
                SOURCE_WS,
                hashlib.sha256(current).hexdigest(),
                PROVENANCE.attestation_id,
            ),
        )


class _NormalizingPlatform(FakePlatformTools):
    normalized = EDITED_XML.replace(b"><", b">\n<")

    async def dump_objects(
        self,
        targets: tuple[ConfigurationTarget, ...],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        result = await super().dump_objects(targets, scope, controls)
        if self.dump_count == 2:
            self.workspace.write_bytes(SOURCE_WS, self.normalized)
        return result


@pytest.mark.asyncio
async def test_executor_returns_final_redump_diff_and_source_hash() -> None:
    workspace = MetadataWorkspace()
    metadata = _NormalizingMetadata(workspace)
    platform = _NormalizingPlatform(workspace)

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.SUCCEEDED
    assert result.diff is not None
    assert result.source_mutations
    final_sha = hashlib.sha256(platform.normalized).hexdigest()
    assert result.source_mutations[0].after_sha256 == final_sha
    assert workspace.read_bytes(SOURCE_WS) == platform.normalized
    assert result.state.attempts[-1].changed_resources == (SOURCE.value,)


@pytest.mark.asyncio
async def test_failed_post_update_semantic_attestation_blocks_acceptance() -> None:
    workspace = MetadataWorkspace()
    metadata = FakeMetadataTools(workspace, "attestation-failure")
    platform = FakePlatformTools(workspace)

    result = await _execute(metadata, platform, workspace)

    assert result.decision is ExecutionDecision.BLOCKED
    assert result.state.status.value == "blocked"
    assert "post-update typed metadata attestation failed" in result.reason


class _AlwaysStartupFailureMetadata(FakeMetadataTools):
    async def add_attribute(
        self,
        request: AddAttributeRequest,
        controls: OperationControls,
    ) -> MetadataEditResult:
        del controls
        self.calls += 1
        return MetadataEditResult(
            MetadataOperationName.ADD_ATTRIBUTE,
            OperationStatus.FAILED,
            0.01,
            request,
            failure=MetadataFailure(
                MetadataFailureKind.EDITOR_STARTUP,
                "transient pinned editor startup failure",
                Retryability.SAFE,
                ToolMutationState.NOT_MUTATED,
            ),
        )


@pytest.mark.asyncio
async def test_metadata_safe_startup_failure_routes_through_bounded_repair_retry() -> None:
    workspace = MetadataWorkspace()
    metadata = _AlwaysStartupFailureMetadata(workspace)
    platform = FakePlatformTools(workspace)
    state, plan = _state_and_plan()
    model = ScriptedModel(())
    orchestrator = RepairOrchestrator(
        cast(OneCTools, platform),
        workspace,
        RetryController(model),
        metadata_tools=cast(MetadataTools, metadata),
        max_repair_model_turns=2,
    )

    result = await orchestrator.run(state, plan, (), now=lambda: NOW)

    assert result.decision is OrchestrationDecision.FAILED
    assert "identical deterministic failure signature" in result.reason
    assert metadata.calls == 2
    assert len(result.state.attempts) == 2
    assert model.received_requests == ()
    first = result.state.attempts[0].tool_outcomes[-1]
    assert first.retryability is Retryability.SAFE
    assert first.mutation_state.value in {"not-run", "known-failed"}
