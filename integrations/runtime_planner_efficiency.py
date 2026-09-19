from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from agent._planner_types import PlanningResult
from agent.discovery import DiscoveryBundle
from agent.planner import Planner
from agent.state import TaskState
from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionRequest,
    MetadataInspectionTools,
)
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    OneCTools,
    OperationControls,
    OperationResult,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)
from tools.onec_standards import (
    OfficialStandardsProvider,
    StandardsReadRequest,
    StandardsResult,
    StandardsSearchRequest,
)
from tools.runtime_diagnostics import (
    EventLogRequest,
    EventLogResult,
    OneCRuntimeDiagnostics,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
)

_SCHEMA_VERSION = 1
_PLANNER_READ_CAPABILITIES = (
    CapabilityName.SEARCH_CODE,
    CapabilityName.READ_TEXT,
    CapabilityName.INSPECT_METADATA,
    CapabilityName.READ_ONLY_QUERY,
    CapabilityName.READ_EVENT_LOG,
)


@dataclass(slots=True)
class PlannerEfficiencyTelemetry:
    model_turns: int = 0
    follow_up_calls: int = 0
    documentation_follow_up_calls: int = 0
    standards_calls: int = 0
    standards_search_calls: int = 0
    standards_read_calls: int = 0
    standards_prefetch_calls: int = 0
    source_follow_up_by_capability: dict[CapabilityName, int] = field(default_factory=dict)

    def record_source_call(self, capability: CapabilityName) -> None:
        if capability not in _PLANNER_READ_CAPABILITIES:
            raise ValueError(f"unsupported planner telemetry capability: {capability.value}")
        self.source_follow_up_by_capability[capability] = (
            self.source_follow_up_by_capability.get(capability, 0) + 1
        )

    def record_standards_call(self, operation: str, *, prefetch: bool = False) -> None:
        if operation not in {"search", "read"}:
            raise ValueError("unsupported standards telemetry operation")
        self.standards_calls += 1
        if operation == "search":
            self.standards_search_calls += 1
        else:
            self.standards_read_calls += 1
        if prefetch:
            if operation != "search":
                raise ValueError("standards prefetch must be a search")
            self.standards_prefetch_calls += 1

    @property
    def source_follow_up_calls(self) -> int:
        return sum(self.source_follow_up_by_capability.values())

    def record_plan_result(
        self,
        result: PlanningResult,
        *,
        source_calls_before: int,
        standards_calls_before: int,
    ) -> None:
        source_delta = self.source_follow_up_calls - source_calls_before
        standards_delta = self.standards_calls - standards_calls_before
        if source_delta < 0 or standards_delta < 0:
            raise RuntimeError("planner telemetry counter moved backwards")
        reported_source_calls = min(source_delta, result.follow_up_calls)
        remaining_reported = result.follow_up_calls - reported_source_calls
        reported_standards_calls = min(standards_delta, remaining_reported)
        unreported_calls = (
            source_delta - reported_source_calls + standards_delta - reported_standards_calls
        )
        self.model_turns += result.model_turns
        self.follow_up_calls += result.follow_up_calls + unreported_calls
        self.documentation_follow_up_calls += remaining_reported - reported_standards_calls

    def payload(self) -> dict[str, object]:
        source = {
            capability.value: self.source_follow_up_by_capability.get(capability, 0)
            for capability in _PLANNER_READ_CAPABILITIES
        }
        return {
            "schema_version": _SCHEMA_VERSION,
            "model_turns": self.model_turns,
            "follow_up_calls": self.follow_up_calls,
            "source_follow_up_calls": self.source_follow_up_calls,
            "source_follow_up_by_capability": source,
            "documentation_follow_up_calls": self.documentation_follow_up_calls,
            "standards_calls": self.standards_calls,
            "standards_search_calls": self.standards_search_calls,
            "standards_read_calls": self.standards_read_calls,
            "standards_prefetch_calls": self.standards_prefetch_calls,
        }


class _PlannerStandardsTelemetryProvider:
    def __init__(
        self,
        inner: OfficialStandardsProvider,
        telemetry: PlannerEfficiencyTelemetry,
    ) -> None:
        self._inner = inner
        self._telemetry = telemetry
        self._prefetch_pending = False

    def begin_plan(self) -> None:
        self._prefetch_pending = True

    async def search(self, request: StandardsSearchRequest) -> StandardsResult:
        prefetch = self._prefetch_pending
        self._prefetch_pending = False
        self._telemetry.record_standards_call("search", prefetch=prefetch)
        return await self._inner.search(request)

    async def read(self, request: StandardsReadRequest) -> StandardsResult:
        self._prefetch_pending = False
        self._telemetry.record_standards_call("read")
        return await self._inner.read(request)


class _PlannerReadTelemetryTools:
    def __init__(self, inner: OneCTools, telemetry: PlannerEfficiencyTelemetry) -> None:
        self._inner = inner
        self._telemetry = telemetry

    def capabilities(self) -> CapabilityManifest:
        return self._inner.capabilities()

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        result = await self._inner.search_code(query, controls)
        self._telemetry.record_source_call(CapabilityName.SEARCH_CODE)
        return result

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        result = await self._inner.read_text(path, controls)
        self._telemetry.record_source_call(CapabilityName.READ_TEXT)
        return result

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]:
        result = await cast(MetadataInspectionTools, self._inner).inspect_metadata(
            request, controls
        )
        self._telemetry.record_source_call(CapabilityName.INSPECT_METADATA)
        return result

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[ReadOnlyQueryResult]:
        result = await cast(OneCRuntimeDiagnostics, self._inner).read_only_query(request, controls)
        self._telemetry.record_source_call(CapabilityName.READ_ONLY_QUERY)
        return result

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[EventLogResult]:
        result = await cast(OneCRuntimeDiagnostics, self._inner).read_event_log(request, controls)
        self._telemetry.record_source_call(CapabilityName.READ_EVENT_LOG)
        return result


class RuntimePlannerEfficiency(Planner):
    """Observe planner-only read calls without changing planner authority or TaskState."""

    def __init__(self, planner: Planner) -> None:
        self._inner = planner
        self.telemetry = PlannerEfficiencyTelemetry()
        self._standards_provider: _PlannerStandardsTelemetryProvider | None = None
        planner._tools = cast(
            OneCTools,
            _PlannerReadTelemetryTools(planner._tools, self.telemetry),
        )
        if planner._standards is not None:
            self._standards_provider = _PlannerStandardsTelemetryProvider(
                planner._standards,
                self.telemetry,
            )
            planner._standards = self._standards_provider

    async def plan(
        self,
        state: TaskState,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult:
        source_before = self.telemetry.source_follow_up_calls
        standards_before = self.telemetry.standards_calls
        if self._standards_provider is not None:
            self._standards_provider.begin_plan()
        result = await self._inner.plan(
            state,
            discovery,
            now=now,
            model_controls=model_controls,
            operation_controls=operation_controls,
        )
        self.telemetry.record_plan_result(
            result,
            source_calls_before=source_before,
            standards_calls_before=standards_before,
        )
        return result

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def instrument_runtime_planner_efficiency(planner: Planner) -> RuntimePlannerEfficiency:
    if isinstance(planner, RuntimePlannerEfficiency):
        return planner
    return RuntimePlannerEfficiency(planner)


def planner_efficiency_report_payload(planner: object) -> dict[str, object] | None:
    if not isinstance(planner, RuntimePlannerEfficiency):
        return None
    return planner.telemetry.payload()


__all__ = [
    "PlannerEfficiencyTelemetry",
    "RuntimePlannerEfficiency",
    "instrument_runtime_planner_efficiency",
    "planner_efficiency_report_payload",
]
