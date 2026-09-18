from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast

import pytest

from integrations.runtime_tools import ProductOneCTools
from tests.executor_test_support import ORIGINAL, PATH, UPDATED, FakeWorkspace
from tools.backends import (
    BackendSelectionPolicy,
    BackendTrust,
    OneCToolBackend,
    ToolBackendIdentity,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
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
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
)
from tools.runtime_diagnostics import (
    EventLogFilter,
    EventLogRequest,
    EventLogResult,
    QueryCell,
    QueryColumn,
    QueryRow,
    QueryValueKind,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
    repository_runtime_diagnostics_identity,
    runtime_diagnostic_capabilities,
)
from tools.workspace import Workspace, WorkspacePath

_EFFECTS = {
    CapabilityName.SEARCH_CODE: MutationEffect.READ_ONLY,
    CapabilityName.READ_TEXT: MutationEffect.READ_ONLY,
    CapabilityName.WRITE_TEXT: MutationEffect.WORKSPACE,
    CapabilityName.DUMP_OBJECTS: MutationEffect.WORKSPACE,
    CapabilityName.LOAD_CHANGES: MutationEffect.INFOBASE,
    CapabilityName.CHECK_CONFIGURATION: MutationEffect.READ_ONLY,
    CapabilityName.UPDATE_DATABASE: MutationEffect.INFOBASE,
    CapabilityName.RUN_TEST: MutationEffect.INFOBASE,
}


class _Delegate:
    def __init__(self, owner: str) -> None:
        self.owner = owner
        self.calls: list[str] = []

    def capabilities(self) -> CapabilityManifest:
        return CapabilityManifest(
            tuple(
                Capability(
                    name,
                    True,
                    effect,
                    True,
                    effect is not MutationEffect.READ_ONLY,
                    True,
                    limitations=(self.owner,),
                )
                for name, effect in _EFFECTS.items()
            )
        )

    async def search_code(
        self, query: str, controls: OperationControls
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        del query, controls
        self.calls.append("search_code")
        return cast(
            OperationResult[tuple[SearchMatch, ...]],
            _unavailable(CapabilityName.SEARCH_CODE),
        )

    async def read_text(
        self, path: SourcePath, controls: OperationControls
    ) -> OperationResult[TextSnapshot]:
        del path, controls
        self.calls.append("read_text")
        return cast(OperationResult[TextSnapshot], _unavailable(CapabilityName.READ_TEXT))

    async def write_text(
        self, path: SourcePath, content: str, controls: OperationControls
    ) -> OperationResult[None]:
        del path, content, controls
        self.calls.append("write_text")
        return cast(OperationResult[None], _unavailable(CapabilityName.WRITE_TEXT))

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del targets, scope, controls
        self.calls.append("dump_objects")
        return cast(
            OperationResult[tuple[SourcePath, ...]],
            _unavailable(CapabilityName.DUMP_OBJECTS),
        )

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls,
    ) -> OperationResult[None]:
        del paths, scope, controls
        self.calls.append("load_changes")
        return cast(OperationResult[None], _unavailable(CapabilityName.LOAD_CHANGES))

    async def check_configuration(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        self.calls.append("check_configuration")
        return cast(OperationResult[None], _unavailable(CapabilityName.CHECK_CONFIGURATION))

    async def update_database(self, controls: OperationControls) -> OperationResult[None]:
        del controls
        self.calls.append("update_database")
        return cast(OperationResult[None], _unavailable(CapabilityName.UPDATE_DATABASE))

    async def run_test(
        self, scenario: TestScenarioId, controls: OperationControls
    ) -> OperationResult[TestObservation]:
        del controls
        self.calls.append("run_test")
        return OperationResult(
            CapabilityName.RUN_TEST,
            OperationStatus.SUCCEEDED,
            0.0,
            OperationScope.full(),
            value=TestObservation(scenario, True, f"{self.owner} semantic pass"),
        )


def _unavailable(name: CapabilityName) -> OperationResult[object]:
    return OperationResult(
        name,
        OperationStatus.UNAVAILABLE,
        0.0,
        OperationScope.full(),
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            "unavailable in delegate test",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


class _Cancelled:
    @property
    def is_cancelled(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_product_tools_route_each_capability_to_its_semantic_owner() -> None:
    mcp = _Delegate("mcp")
    cli = _Delegate("cli")
    enterprise = _Delegate("enterprise")
    workspace = FakeWorkspace()
    tools = ProductOneCTools(
        mcp=cast(OneCTools, mcp),
        cli=cast(OneCTools, cli),
        workspace=cast(Workspace, workspace),
        enterprise=cast(OneCTools, enterprise),
    )

    manifest = tools.capabilities()
    search = manifest.get(CapabilityName.SEARCH_CODE)
    check = manifest.get(CapabilityName.CHECK_CONFIGURATION)
    run_test = manifest.get(CapabilityName.RUN_TEST)
    write = manifest.get(CapabilityName.WRITE_TEXT)
    assert search is not None and search.limitations == ("mcp",)
    assert check is not None and check.limitations == ("cli",)
    assert run_test is not None and run_test.limitations == ("enterprise",)
    assert write is not None and write.available

    await tools.search_code("Calculation")
    await tools.read_text(PATH)
    target = ConfigurationTarget("CommonModule", "Calculation")
    scope = OperationScope.partial((ResourceRef.from_target(target),))
    await tools.dump_objects((target,), scope)
    await tools.load_changes((PATH,), scope)
    await tools.check_configuration()
    await tools.update_database()
    await tools.run_test(TestScenarioId("smoke"))

    assert mcp.calls == ["search_code", "read_text", "dump_objects", "load_changes"]
    assert cli.calls == ["check_configuration", "update_database"]
    assert enterprise.calls == ["run_test"]


@pytest.mark.asyncio
async def test_product_tools_write_text_is_workspace_backed_and_readback_attested() -> None:
    delegate = _Delegate("delegate")
    workspace = FakeWorkspace()
    tools = ProductOneCTools(
        mcp=cast(OneCTools, delegate),
        cli=cast(OneCTools, delegate),
        workspace=cast(Workspace, workspace),
    )

    result = await tools.write_text(PATH, UPDATED)

    assert result.succeeded
    assert result.affected_resources == (ResourceRef.from_source_path(PATH),)
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == UPDATED.encode("utf-8")
    assert delegate.calls == []


@pytest.mark.asyncio
async def test_product_tools_cancelled_write_does_not_mutate_workspace() -> None:
    delegate = _Delegate("delegate")
    workspace = FakeWorkspace()
    tools = ProductOneCTools(
        mcp=cast(OneCTools, delegate),
        cli=cast(OneCTools, delegate),
        workspace=cast(Workspace, workspace),
    )

    result = await tools.write_text(
        PATH,
        UPDATED,
        OperationControls(timeout_seconds=30, cancellation=_Cancelled()),
    )

    assert result.status is OperationStatus.CANCELLED
    assert workspace.read_bytes(WorkspacePath(PATH.value)) == ORIGINAL


def test_product_tools_explicitly_report_missing_enterprise_capability() -> None:
    delegate = _Delegate("delegate")
    tools = ProductOneCTools(
        mcp=cast(OneCTools, delegate),
        cli=cast(OneCTools, delegate),
        workspace=cast(Workspace, FakeWorkspace()),
    )

    capability = tools.capabilities().get(CapabilityName.RUN_TEST)

    assert capability is not None
    assert not capability.available
    assert "not configured" in (capability.unavailable_reason or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preferred", "expected_owner"),
    (("web", "web"), ("official", "official")),
)
async def test_product_tools_select_interchangeable_enterprise_backends_before_execution(
    preferred: str,
    expected_owner: str,
) -> None:
    delegate = _Delegate("shared")
    web = _Delegate("web")
    official = _Delegate("official")

    def backend(backend_id: str, implementation: _Delegate) -> OneCToolBackend:
        return OneCToolBackend(
            cast(OneCTools, implementation),
            ToolBackendIdentity(
                backend_id,
                f"{backend_id} provider",
                "1",
                f"{backend_id} adapter",
                (BackendTrust.REPOSITORY if backend_id == "web" else BackendTrust.OFFICIAL),
            ),
        )

    tools = ProductOneCTools(
        mcp=cast(OneCTools, delegate),
        cli=cast(OneCTools, delegate),
        workspace=cast(Workspace, FakeWorkspace()),
        enterprise_backends=(backend("web", web), backend("official", official)),
        enterprise_selection_policy=BackendSelectionPolicy(preferred_backend_ids=(preferred,)),
    )

    result = await tools.run_test(TestScenarioId("same-semantic-scenario"))

    assert result.succeeded
    assert result.value is not None
    assert result.value.scenario == TestScenarioId("same-semantic-scenario")
    assert web.calls == (["run_test"] if expected_owner == "web" else [])
    assert official.calls == (["run_test"] if expected_owner == "official" else [])
    selected = tools.backend_selection().get(CapabilityName.RUN_TEST)
    assert selected is not None
    assert selected.backend.identity.backend_id == expected_owner


def test_product_tools_reject_ambiguous_enterprise_backends_without_fallback() -> None:
    delegate = _Delegate("shared")

    def backend(backend_id: str) -> OneCToolBackend:
        implementation = _Delegate(backend_id)
        return OneCToolBackend(
            cast(OneCTools, implementation),
            ToolBackendIdentity(
                backend_id,
                "provider",
                "1",
                "adapter",
                BackendTrust.REPOSITORY,
            ),
        )

    with pytest.raises(ValueError, match="ambiguous"):
        ProductOneCTools(
            mcp=cast(OneCTools, delegate),
            cli=cast(OneCTools, delegate),
            workspace=cast(Workspace, FakeWorkspace()),
            enterprise_backends=(backend("first"), backend("second")),
        )


class _Diagnostics:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self._identity = repository_runtime_diagnostics_identity("8.3.27.1644")

    @property
    def backend_identity(self) -> ToolBackendIdentity:
        return self._identity

    def capabilities(self) -> CapabilityManifest:
        return runtime_diagnostic_capabilities()

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[ReadOnlyQueryResult]:
        del request, controls
        self.calls.append("query")
        return OperationResult(
            CapabilityName.READ_ONLY_QUERY,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            value=ReadOnlyQueryResult(
                self._identity,
                (QueryColumn("Probe"),),
                (QueryRow((QueryCell(QueryValueKind.INTEGER, "1"),)),),
            ),
        )

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[EventLogResult]:
        del request, controls
        self.calls.append("event_log")
        return OperationResult(
            CapabilityName.READ_EVENT_LOG,
            OperationStatus.SUCCEEDED,
            0.01,
            OperationScope.full(),
            value=EventLogResult(self._identity, ()),
        )


@pytest.mark.asyncio
async def test_product_tools_route_runtime_diagnostics_and_bind_backend_provenance() -> None:
    delegate = _Delegate("delegate")
    diagnostics = _Diagnostics()
    tools = ProductOneCTools(
        mcp=cast(OneCTools, delegate),
        cli=cast(OneCTools, delegate),
        workspace=cast(Workspace, FakeWorkspace()),
        runtime_diagnostics=diagnostics,
    )

    manifest = tools.capabilities()
    assert manifest.require(CapabilityName.READ_ONLY_QUERY).available
    assert manifest.require(CapabilityName.READ_EVENT_LOG).available
    selected = tools.backend_selection()
    assert selected.get(CapabilityName.READ_ONLY_QUERY) is not None
    assert selected.get(CapabilityName.READ_EVENT_LOG) is not None

    query = await tools.read_only_query(ReadOnlyQueryRequest("SELECT 1 AS Probe"))
    events = await tools.read_event_log(
        EventLogRequest(EventLogFilter(datetime(2026, 9, 18, tzinfo=UTC)))
    )
    assert query.succeeded
    assert events.succeeded
    assert diagnostics.calls == ["query", "event_log"]
