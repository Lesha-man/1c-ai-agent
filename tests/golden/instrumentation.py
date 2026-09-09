from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, cast
from urllib.parse import urlsplit

from agent._executor_types import SourceEdit
from agent._planner_types import PlanningResult
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.discovery import DiscoveryBundle, DiscoverySourceKind
from integrations.model_profiles import RuntimeModelPool, StageModelGateway
from tools.model import (
    DEFAULT_MODEL_CONTROLS,
    MODEL_STAGES,
    ModelControls,
    ModelFailureKind,
    ModelRequest,
    ModelStage,
    ModelTurnResult,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityName,
    Diagnostic,
    FailureKind,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationStatus,
    Retryability,
    ScopeKind,
)

from .paid_budget import (
    _BUDGET_DENIAL_MESSAGE,
    PaidBudgetContext,
    current_paid_budget_context,
)

_TOOL_METHODS: Mapping[str, CapabilityName] = {
    "dump_objects": CapabilityName.DUMP_OBJECTS,
    "load_changes": CapabilityName.LOAD_CHANGES,
    "check_configuration": CapabilityName.CHECK_CONFIGURATION,
    "update_database": CapabilityName.UPDATE_DATABASE,
    "run_test": CapabilityName.RUN_TEST,
}
_DESIGNER_FAULT = "first-attempt-syntax-error"
_ENTERPRISE_FAULT = "first-attempt-enterprise-assertion-failure"
_SYNTAX_FAULT_SUFFIX = "\nЕсли Тогда\n"
_ENTERPRISE_FAULT_DIAGNOSTIC = "benchmark.injected-enterprise-assertion"
_PAID_BROKER_ENV = "ONEC_PAID_MODEL_BROKER_URL"
_PAID_BROKER_PROVIDER_PATHS = {
    "openai-responses": "/openai/v1/",
    "deepseek-chat-completions": "/deepseek/",
}


@dataclass(slots=True)
class ModelTelemetry:
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_output_tokens: int = 0
    input_tokens_observed: bool = False
    output_tokens_observed: bool = False
    total_tokens_observed: bool = False
    cost_observed: bool = False
    cached_input_tokens_observed: bool = False
    cache_write_tokens_observed: bool = False
    reasoning_output_tokens_observed: bool = False
    input_tokens_complete: bool = True
    cached_input_tokens_complete: bool = True
    cache_write_tokens_complete: bool = True
    reasoning_output_tokens_complete: bool = True
    duration_seconds: float = 0.0

    def record_missing_result(self) -> None:
        self.turns += 1
        self.input_tokens_complete = False
        self.cached_input_tokens_complete = False
        self.cache_write_tokens_complete = False
        self.reasoning_output_tokens_complete = False

    def record(self, result: ModelTurnResult) -> None:
        self.turns += 1
        self.duration_seconds += result.duration_seconds
        usage = result.usage
        if usage is None:
            self.input_tokens_complete = False
            self.cached_input_tokens_complete = False
            self.cache_write_tokens_complete = False
            self.reasoning_output_tokens_complete = False
            return
        if usage.input_tokens is None:
            self.input_tokens_complete = False
        else:
            self.input_tokens += usage.input_tokens
            self.input_tokens_observed = True
        if usage.output_tokens is not None:
            self.output_tokens += usage.output_tokens
            self.output_tokens_observed = True
        if usage.total_tokens is not None:
            self.total_tokens += usage.total_tokens
            self.total_tokens_observed = True
        if usage.cost_usd is not None:
            self.cost_usd += usage.cost_usd
            self.cost_observed = True
        if usage.cached_input_tokens is None:
            self.cached_input_tokens_complete = False
        else:
            self.cached_input_tokens += usage.cached_input_tokens
            self.cached_input_tokens_observed = True
        if usage.cache_write_tokens is None:
            self.cache_write_tokens_complete = False
        else:
            self.cache_write_tokens += usage.cache_write_tokens
            self.cache_write_tokens_observed = True
        if usage.reasoning_output_tokens is None:
            self.reasoning_output_tokens_complete = False
        else:
            self.reasoning_output_tokens += usage.reasoning_output_tokens
            self.reasoning_output_tokens_observed = True

    def usage(self) -> tuple[int | None, int | None, int | None, float | None]:
        return (
            self.input_tokens if self.input_tokens_observed else None,
            self.output_tokens if self.output_tokens_observed else None,
            self.total_tokens if self.total_tokens_observed else None,
            self.cost_usd if self.cost_observed else None,
        )

    def cache_usage(self) -> tuple[int | None, int | None, int | None]:
        return (
            (
                self.cached_input_tokens
                if (self.cached_input_tokens_observed and self.cached_input_tokens_complete)
                else None
            ),
            (
                self.cache_write_tokens
                if self.cache_write_tokens_observed and self.cache_write_tokens_complete
                else None
            ),
            (
                self.reasoning_output_tokens
                if self.reasoning_output_tokens_observed and self.reasoning_output_tokens_complete
                else None
            ),
        )

    def payload(self) -> dict[str, object]:
        input_tokens, output_tokens, total_tokens, cost_usd = self.usage()
        (
            cached_input_tokens,
            cache_write_tokens,
            reasoning_output_tokens,
        ) = self.cache_usage()
        cache_read_ratio = (
            cached_input_tokens / input_tokens
            if cached_input_tokens is not None
            and input_tokens is not None
            and self.input_tokens_complete
            and input_tokens > 0
            else None
        )
        return {
            "turns": self.turns,
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "cache_write_tokens": cache_write_tokens,
            "cache_read_ratio": cache_read_ratio,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": reasoning_output_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost_usd,
            "duration_seconds": self.duration_seconds,
        }


@dataclass(slots=True)
class ToolTelemetry:
    counts: dict[CapabilityName, int] = field(default_factory=dict)
    full_counts: dict[CapabilityName, int] = field(default_factory=dict)
    durations: dict[CapabilityName, float] = field(default_factory=dict)

    def record(self, result: OperationResult[Any]) -> None:
        capability = result.operation
        self.counts[capability] = self.counts.get(capability, 0) + 1
        self.durations[capability] = self.durations.get(capability, 0.0) + result.duration_seconds
        if (
            capability in {CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES}
            and result.scope.kind is ScopeKind.FULL
        ):
            self.full_counts[capability] = self.full_counts.get(capability, 0) + 1

    def count(self, capability: CapabilityName) -> int:
        return self.counts.get(capability, 0)

    def full_count(self, capability: CapabilityName) -> int:
        return self.full_counts.get(capability, 0)

    def duration(self, capability: CapabilityName) -> float:
        return self.durations.get(capability, 0.0)

    @property
    def full_configuration_round_trips(self) -> int:
        return self.full_count(CapabilityName.DUMP_OBJECTS) + self.full_count(
            CapabilityName.LOAD_CHANGES
        )


@dataclass(slots=True)
class SessionTelemetry:
    model: ModelTelemetry = field(default_factory=ModelTelemetry)
    model_stages: dict[ModelStage, ModelTelemetry] = field(default_factory=dict)
    tools: ToolTelemetry = field(default_factory=ToolTelemetry)
    planner_model_turns: int = 0
    documentation_consumed_by_sha256: dict[str, set[str]] = field(default_factory=dict)
    fault_profile: str | None = None
    fault_injected: bool = False

    def documentation_consumption(self, content_sha256: str) -> tuple[str, ...]:
        values = self.documentation_consumed_by_sha256.get(content_sha256, set())
        return tuple(sorted(values))

    def model_stage_payload(self) -> dict[str, Mapping[str, object]]:
        return {
            stage.value: self.model_stages.get(stage, ModelTelemetry()).payload()
            for stage in MODEL_STAGES
        }


def instrument_local_session(
    session: object,
    *,
    fault_profile: str | None = None,
) -> SessionTelemetry:
    """Observe one already-composed live session and enforce paid-call allowance when active.

    The legacy owner-controlled full benchmark remains observational when no paid-budget
    context is active. The budgeted runner activates an external allowance before every
    task; in that mode transport retries are disabled so one reservation covers exactly one
    provider transport attempt. Stage-profile sessions reserve from the same ledger for every
    stage gateway. Declared Golden fault profiles remain the only product-semantic exception.
    """

    budget_context = current_paid_budget_context()
    telemetry = SessionTelemetry(fault_profile=fault_profile)
    _instrument_model(session, telemetry, budget_context)
    _instrument_planner(session, telemetry)
    _instrument_tools(session, telemetry)
    if fault_profile == _DESIGNER_FAULT:
        _instrument_designer_fault(session, telemetry)
    elif fault_profile not in {None, _ENTERPRISE_FAULT}:
        raise ValueError(f"unsupported benchmark fault profile: {fault_profile}")
    return telemetry


def _instrument_model(
    session: object,
    telemetry: SessionTelemetry,
    budget_context: PaidBudgetContext | None,
) -> None:
    model_pool = getattr(session, "models", None)
    if model_pool is not None:
        if not isinstance(model_pool, RuntimeModelPool):
            raise TypeError("local benchmark session exposes an invalid stage model pool")
        for gateway in model_pool.stage_gateways():
            _instrument_stage_gateway(gateway, telemetry, budget_context)
        return

    model = getattr(session, "model", None)
    original = getattr(model, "invoke", None)
    if model is None or original is None:
        raise TypeError("local benchmark session does not expose a model gateway")
    if budget_context is not None:
        _prepare_paid_transport(model)

    async def observed_invoke(
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        if budget_context is None:
            try:
                result = cast(ModelTurnResult, await original(request, controls))
            except asyncio.CancelledError:
                telemetry.model.record_missing_result()
                raise
            except Exception:
                telemetry.model.record_missing_result()
                raise
            telemetry.model.record(result)
            return result
        reservation = budget_context.ledger.reserve(budget_context.task_id)
        if reservation is None:
            return ModelTurnResult.failed(
                kind=ModelFailureKind.CONFIGURATION,
                message=_BUDGET_DENIAL_MESSAGE,
                duration_seconds=0.0,
            )
        try:
            result = cast(ModelTurnResult, await original(request, controls))
        except asyncio.CancelledError:
            telemetry.model.record_missing_result()
            budget_context.ledger.settle_unknown(reservation)
            raise
        except Exception:
            telemetry.model.record_missing_result()
            budget_context.ledger.settle_unknown(reservation)
            raise
        budget_context.ledger.settle(reservation, result)
        telemetry.model.record(result)
        return result

    cast(Any, model).invoke = observed_invoke


def _instrument_stage_gateway(
    gateway: StageModelGateway,
    telemetry: SessionTelemetry,
    budget_context: PaidBudgetContext | None,
) -> None:
    original = gateway.invoke
    stage_telemetry = telemetry.model_stages.setdefault(gateway.stage, ModelTelemetry())

    async def observed_invoke(
        request: ModelRequest,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> ModelTurnResult:
        if budget_context is not None:
            runtime_model = gateway._pool.runtime_model(gateway.stage)
            _prepare_paid_transport(runtime_model)
            reservation = budget_context.ledger.reserve(budget_context.task_id)
            if reservation is None:
                return ModelTurnResult.failed(
                    kind=ModelFailureKind.CONFIGURATION,
                    message=_BUDGET_DENIAL_MESSAGE,
                    duration_seconds=0.0,
                )
            try:
                result = await original(request, controls)
            except asyncio.CancelledError:
                telemetry.model.record_missing_result()
                stage_telemetry.record_missing_result()
                budget_context.ledger.settle_unknown(reservation)
                raise
            except Exception:
                telemetry.model.record_missing_result()
                stage_telemetry.record_missing_result()
                budget_context.ledger.settle_unknown(reservation)
                raise
            budget_context.ledger.settle(reservation, result)
        else:
            try:
                result = await original(request, controls)
            except asyncio.CancelledError:
                telemetry.model.record_missing_result()
                stage_telemetry.record_missing_result()
                raise
            except Exception:
                telemetry.model.record_missing_result()
                stage_telemetry.record_missing_result()
                raise
        telemetry.model.record(result)
        stage_telemetry.record(result)
        return result

    cast(Any, gateway).invoke = observed_invoke


def _prepare_paid_transport(model: object) -> None:
    settings = getattr(model, "_settings", None)
    if settings is None:
        raise TypeError("paid benchmark model must expose integer transport retry settings")
    retries = getattr(settings, "max_transport_retries", None)
    if isinstance(retries, bool) or not isinstance(retries, int):
        raise TypeError("paid benchmark model must expose integer transport retry settings")
    if retries:
        try:
            updated = replace(settings, max_transport_retries=0)
        except (TypeError, ValueError):
            raise TypeError(
                "paid benchmark model transport retry policy is not replaceable"
            ) from None
        cast(Any, model)._settings = updated

    broker = os.environ.get(_PAID_BROKER_ENV, "").strip()
    if not broker:
        return
    base = _validated_loopback_broker_url(broker)
    provenance_method = getattr(model, "provenance", None)
    if provenance_method is None:
        raise TypeError("paid benchmark model does not expose provider provenance")
    provenance = provenance_method()
    provider = getattr(provenance, "provider", None)
    if not isinstance(provider, str):
        raise TypeError("paid benchmark model provider provenance is invalid")
    suffix = _PAID_BROKER_PROVIDER_PATHS.get(provider)
    if suffix is None:
        raise ValueError(f"paid budget broker does not support provider: {provider}")
    client = getattr(model, "_client", None)
    if client is None or not hasattr(client, "base_url"):
        raise TypeError("paid benchmark model client does not expose a routable base URL")
    cast(Any, client).base_url = base + suffix.lstrip("/")


def _validated_loopback_broker_url(value: str) -> str:
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("paid budget broker URL contains an invalid port") from None
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("paid budget broker must be an authenticated loopback HTTP endpoint")
    return f"http://127.0.0.1:{port}/"


def _instrument_planner(session: object, telemetry: SessionTelemetry) -> None:
    runner = getattr(session, "runner", None)
    planner = getattr(runner, "_planner", None)
    original = getattr(planner, "plan", None)
    if planner is None or original is None:
        raise TypeError("local benchmark session does not expose the composed planner")

    async def observed_plan(
        state: Any,
        discovery: DiscoveryBundle,
        *,
        now: str,
        model_controls: ModelControls = DEFAULT_MODEL_CONTROLS,
        operation_controls: OperationControls = DEFAULT_CONTROLS,
    ) -> PlanningResult:
        result = cast(
            PlanningResult,
            await original(
                state,
                discovery,
                now=now,
                model_controls=model_controls,
                operation_controls=operation_controls,
            ),
        )
        telemetry.planner_model_turns += result.model_turns
        if result.plan is not None:
            provenance_ids = set(result.plan.provenance_ids)
            for snippet in discovery.snippets:
                if (
                    snippet.kind is DiscoverySourceKind.PLATFORM_HELP
                    and snippet.provenance.sha256 is not None
                    and snippet.snippet_id in provenance_ids
                ):
                    telemetry.documentation_consumed_by_sha256.setdefault(
                        snippet.provenance.sha256, set()
                    ).add(f"plan:{result.plan.plan_id}")
        return result

    cast(Any, planner).plan = observed_plan


def _instrument_tools(session: object, telemetry: SessionTelemetry) -> None:
    tools = _semantic_tools(session)
    for method_name, capability in _TOOL_METHODS.items():
        original = getattr(tools, method_name, None)
        if original is None:
            raise TypeError(f"local benchmark session misses semantic tool method {method_name}")

        async def observed_tool(
            *args: Any,
            _original: Any = original,
            _capability: CapabilityName = capability,
            _method_name: str = method_name,
            **kwargs: Any,
        ) -> OperationResult[Any]:
            result = cast(OperationResult[Any], await _original(*args, **kwargs))
            if result.operation is not _capability:
                raise RuntimeError(
                    f"semantic tool {_method_name} returned {result.operation.value}"
                )
            if (
                telemetry.fault_profile == _ENTERPRISE_FAULT
                and _capability is CapabilityName.RUN_TEST
                and not telemetry.fault_injected
                and result.succeeded
            ):
                telemetry.fault_injected = True
                result = _enterprise_failure(result)
            telemetry.tools.record(result)
            return result

        setattr(tools, method_name, observed_tool)


def _instrument_designer_fault(session: object, telemetry: SessionTelemetry) -> None:
    runner = getattr(session, "runner", None)
    authoring = getattr(runner, "_authoring", None)
    original = getattr(authoring, "author", None)
    if authoring is None or original is None:
        raise TypeError("local benchmark session does not expose initial authoring")

    async def faulted_author(
        state: Any,
        plan: Any,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        result = cast(
            InitialAuthoringResult,
            await original(state, plan, controls=controls),
        )
        if (
            telemetry.fault_injected
            or result.decision is not InitialAuthoringDecision.SUCCEEDED
            or not result.edits
        ):
            return result
        first, *rest = result.edits
        corrupted = SourceEdit(
            first.path,
            first.expected_sha256,
            first.content + _SYNTAX_FAULT_SUFFIX,
        )
        telemetry.fault_injected = True
        return replace(result, edits=(corrupted, *rest))

    cast(Any, authoring).author = faulted_author


def _semantic_tools(session: object) -> object:
    recovery = getattr(session, "recovery", None)
    tools = getattr(recovery, "_tools", None)
    if tools is None:
        tools = getattr(session, "semantic_tools", None)
    if tools is None:
        raise TypeError("local benchmark session does not expose composed semantic tools")
    return tools


def _enterprise_failure(result: OperationResult[Any]) -> OperationResult[Any]:
    # This is synthetic benchmark evidence. Never retain a real successful
    # TestObservation, success evidence, or success diagnostics on the injected
    # failure because downstream reports must not mistake them for an actual
    # Enterprise assertion failure.
    return OperationResult(
        CapabilityName.RUN_TEST,
        OperationStatus.FAILED,
        result.duration_seconds,
        result.scope,
        affected_resources=result.affected_resources,
        diagnostics=(
            Diagnostic.bounded(
                _ENTERPRISE_FAULT_DIAGNOSTIC,
                "declared benchmark fault: first Enterprise assertion fails",
            ),
        ),
        failure=OperationFailure(
            FailureKind.ACCEPTANCE_TEST,
            "declared benchmark fault: first Enterprise assertion fails",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


__all__ = [
    "ModelTelemetry",
    "SessionTelemetry",
    "ToolTelemetry",
    "instrument_local_session",
]
