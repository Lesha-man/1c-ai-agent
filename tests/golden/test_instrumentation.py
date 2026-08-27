from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent._executor_types import SourceEdit
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.discovery import (
    DISCOVERY_SCHEMA_VERSION,
    DiscoveryBundle,
    DiscoveryProvenance,
    DiscoverySnippet,
    DiscoverySourceKind,
)
from integrations.llm import RuntimeModel
from integrations.model_profiles import ModelProfile, create_runtime_model_pool
from tests.golden.instrumentation import instrument_local_session
from tests.golden.paid_budget import PaidBudgetLedger, PaidModelBudget, activate_paid_budget
from tools.model import (
    MODEL_STAGES,
    ModelFailureKind,
    ModelFinishReason,
    ModelRequest,
    ModelStage,
    ModelTurnResult,
    ModelUsage,
)
from tools.onec import (
    CapabilityName,
    OperationResult,
    OperationScope,
    OperationStatus,
    SourcePath,
)


def _model_result(
    *,
    input_tokens: int = 10,
    output_tokens: int = 5,
    cached_input_tokens: int | None = 6,
    cache_write_tokens: int | None = 2,
    reasoning_output_tokens: int | None = 3,
) -> ModelTurnResult:
    return ModelTurnResult._succeeded(
        duration_seconds=0.25,
        finish_reason=ModelFinishReason.STOP,
        structured_output_json="{}",
        tool_calls=(),
        usage=ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_output_tokens=reasoning_output_tokens,
        ),
        provider_request_id="req-1",
    )


@dataclass(frozen=True)
class FakeModelSettings:
    max_transport_retries: int = 2


class FakeModel:
    def __init__(self) -> None:
        self.calls = 0
        self._settings = FakeModelSettings()
        self._client = SimpleNamespace(base_url="https://provider.invalid/")

    async def invoke(self, request: ModelRequest, controls: Any) -> ModelTurnResult:
        del request, controls
        self.calls += 1
        return _model_result()

    def provenance(self) -> Any:
        return SimpleNamespace(provider="openai-responses", model="fake", sdk_version="test")

    async def close(self) -> None:
        return None


class FakeTools:
    async def dump_objects(
        self, *args: Any, **kwargs: Any
    ) -> OperationResult[tuple[SourcePath, ...]]:
        del args, kwargs
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            0.4,
            OperationScope.full(),
            value=(SourcePath("x.bsl"),),
        )

    async def load_changes(self, *args: Any, **kwargs: Any) -> OperationResult[None]:
        del args, kwargs
        raise AssertionError("not called")

    async def check_configuration(self, *args: Any, **kwargs: Any) -> OperationResult[None]:
        del args, kwargs
        raise AssertionError("not called")

    async def update_database(self, *args: Any, **kwargs: Any) -> OperationResult[None]:
        del args, kwargs
        raise AssertionError("not called")

    async def run_test(self, *args: Any, **kwargs: Any) -> OperationResult[Any]:
        del args, kwargs
        raise AssertionError("not called")


@dataclass
class FakePlan:
    plan_id: str
    provenance_ids: tuple[str, ...]


class FakePlanner:
    async def plan(self, state: Any, discovery: DiscoveryBundle, **kwargs: Any) -> Any:
        del state, kwargs
        plan = FakePlan("plan-1", (discovery.snippets[0].snippet_id,))
        return SimpleNamespace(model_turns=2, plan=plan)


class FakeAuthor:
    async def author(self, state: Any, plan: Any, **kwargs: Any) -> InitialAuthoringResult:
        del state, plan, kwargs
        return InitialAuthoringResult(
            InitialAuthoringDecision.SUCCEEDED,
            (
                SourceEdit(
                    SourcePath("CommonModules/М/Ext/Module.bsl"),
                    "a" * 64,
                    "Функция Тест() Экспорт\nКонецФункции\n",
                ),
            ),
            "ok",
        )


def _session() -> Any:
    tools = FakeTools()
    runner = SimpleNamespace(_planner=FakePlanner(), _authoring=FakeAuthor())
    return SimpleNamespace(
        model=FakeModel(),
        runner=runner,
        recovery=SimpleNamespace(_tools=tools),
    )


def _stage_session() -> tuple[Any, dict[str, FakeModel]]:
    tools = FakeTools()
    runner = SimpleNamespace(_planner=FakePlanner(), _authoring=FakeAuthor())
    profiles = {
        stage: ModelProfile(
            "openai",
            f"{stage.value}-model",
            "OPENAI_API_KEY",
            "high" if stage is not ModelStage.FINAL_REVIEW else "max",
        )
        for stage in MODEL_STAGES
    }
    created: dict[str, FakeModel] = {}

    def factory(
        provider: str,
        model: str,
        *,
        api_key_env: str,
        reasoning_effort: str | None,
        environ: Mapping[str, str] | None = None,
    ) -> RuntimeModel:
        del provider, api_key_env, reasoning_effort, environ
        runtime = FakeModel()
        created[model] = runtime
        return cast(RuntimeModel, runtime)

    pool = create_runtime_model_pool(
        profiles,
        environ={"OPENAI_API_KEY": "secret"},
        factory=factory,
    )
    return (
        SimpleNamespace(
            model=pool.model(ModelStage.PLANNING),
            models=pool,
            runner=runner,
            recovery=SimpleNamespace(_tools=tools),
        ),
        created,
    )


def _ledger(*, turns: int = 4) -> PaidBudgetLedger:
    return PaidBudgetLedger(
        PaidModelBudget(
            max_model_turns=turns,
            max_input_tokens=80,
            max_output_tokens=40,
            input_token_allowance_per_call=20,
            output_token_allowance_per_call=10,
        )
    )


def _discovery() -> DiscoveryBundle:
    provenance = DiscoveryProvenance(
        "official-docs:its.1c.ru",
        "1c-platform-8.3.27",
        "https://its.1c.ru/db/v8327doc/bookmark/dev#section",
        "b" * 64,
    )
    snippet = DiscoverySnippet(
        "doc-snippet",
        DiscoverySourceKind.PLATFORM_HELP,
        "СтрНайти",
        provenance,
        "official docs",
    )
    return DiscoveryBundle(
        DISCOVERY_SCHEMA_VERSION,
        "goal",
        ("goal",),
        (),
        (snippet,),
        (),
        (),
        (),
        8,
        2,
        False,
        (),
    )


@pytest.mark.asyncio
async def test_instrumentation_records_model_tool_and_consumed_documentation() -> None:
    session = _session()
    ledger = _ledger()
    with activate_paid_budget(ledger, "golden-test"):
        telemetry = instrument_local_session(session)
        await session.model.invoke(cast(Any, None), cast(Any, None))
        await session.recovery._tools.dump_objects()
        await session.runner._planner.plan(
            None,
            _discovery(),
            now="2026-08-16T00:00:00Z",
            operation_controls=cast(Any, None),
        )

    assert telemetry.model.turns == 1
    assert telemetry.model.usage() == (10, 5, 15, None)
    assert telemetry.model.payload()["cached_input_tokens"] == 6
    assert telemetry.model.payload()["cache_write_tokens"] == 2
    assert telemetry.model.payload()["cache_read_ratio"] == 0.6
    assert telemetry.model.payload()["reasoning_output_tokens"] == 3
    assert ledger.dispatched_calls == 1
    assert ledger.charged_input_tokens == 10
    assert ledger.charged_output_tokens == 5
    assert session.model._settings.max_transport_retries == 0
    assert telemetry.tools.count(CapabilityName.DUMP_OBJECTS) == 1
    assert telemetry.tools.full_count(CapabilityName.DUMP_OBJECTS) == 1
    assert telemetry.tools.duration(CapabilityName.DUMP_OBJECTS) == 0.4
    assert telemetry.tools.full_configuration_round_trips == 1
    assert telemetry.planner_model_turns == 2
    assert telemetry.documentation_consumption("b" * 64) == ("plan:plan-1",)


@pytest.mark.asyncio
async def test_legacy_unbudgeted_instrumentation_remains_observational() -> None:
    session = _session()
    telemetry = instrument_local_session(session)

    result = await session.model.invoke(cast(Any, None), cast(Any, None))

    assert result.succeeded
    assert session.model.calls == 1
    assert session.model._settings.max_transport_retries == 2
    assert telemetry.model.turns == 1


@pytest.mark.asyncio
async def test_paid_budget_refusal_happens_before_provider_dispatch() -> None:
    session = _session()
    ledger = _ledger(turns=1)
    with activate_paid_budget(ledger, "golden-test"):
        telemetry = instrument_local_session(session)
        first = await session.model.invoke(cast(Any, None), cast(Any, None))
        second = await session.model.invoke(cast(Any, None), cast(Any, None))

    assert first.succeeded
    assert second.failure is not None
    assert second.failure.kind is ModelFailureKind.CONFIGURATION
    assert session.model.calls == 1
    assert telemetry.model.turns == 1
    assert ledger.dispatched_calls == 1
    assert ledger.prevented_calls == 1
    assert ledger.stop_reason == "max-model-turns"


@pytest.mark.asyncio
async def test_paid_budget_is_shared_across_stage_profiles() -> None:
    session, created = _stage_session()
    ledger = _ledger(turns=1)
    with activate_paid_budget(ledger, "golden-test"):
        telemetry = instrument_local_session(session)
        first = await session.models.model(ModelStage.PLANNING).invoke(
            cast(Any, None), cast(Any, None)
        )
        second = await session.models.model(ModelStage.FINAL_REVIEW).invoke(
            cast(Any, None), cast(Any, None)
        )

    assert first.succeeded
    assert second.failure is not None
    assert second.failure.kind is ModelFailureKind.CONFIGURATION
    assert created["planning-model"].calls == 1
    assert created["final_review-model"].calls == 0
    assert telemetry.model.turns == 1
    stages = telemetry.model_stage_payload()
    assert stages["planning"]["turns"] == 1
    assert stages["planning"]["cached_input_tokens"] == 6
    assert stages["planning"]["cache_read_ratio"] == 0.6
    assert stages["final_review"]["turns"] == 0
    assert ledger.dispatched_calls == 1
    assert ledger.prevented_calls == 1
    assert ledger.stop_reason == "max-model-turns"


def test_paid_instrumentation_routes_supported_provider_to_loopback_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    monkeypatch.setenv("ONEC_PAID_MODEL_BROKER_URL", "http://127.0.0.1:43123")

    with activate_paid_budget(_ledger(), "golden-test"):
        instrument_local_session(session)

    assert session.model._settings.max_transport_retries == 0
    assert session.model._client.base_url == "http://127.0.0.1:43123/openai/v1/"


def test_paid_instrumentation_rejects_non_loopback_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    monkeypatch.setenv("ONEC_PAID_MODEL_BROKER_URL", "https://example.com/proxy")

    with (
        activate_paid_budget(_ledger(), "golden-test"),
        pytest.raises(ValueError, match="loopback"),
    ):
        instrument_local_session(session)


@pytest.mark.asyncio
async def test_declared_designer_fault_corrupts_only_first_initial_authoring() -> None:
    session = _session()
    with activate_paid_budget(_ledger(), "golden-test"):
        telemetry = instrument_local_session(
            session,
            fault_profile="first-attempt-syntax-error",
        )
        first = await session.runner._authoring.author(None, None)
        second = await session.runner._authoring.author(None, None)

    assert telemetry.fault_injected
    assert first.edits[0].content.endswith("Если Тогда\n")
    assert not second.edits[0].content.endswith("Если Тогда\n")


def test_model_telemetry_does_not_report_partial_cache_totals() -> None:
    telemetry = instrument_local_session(_session())
    telemetry.model.record(_model_result())
    telemetry.model.record(
        _model_result(
            cached_input_tokens=None,
            cache_write_tokens=None,
            reasoning_output_tokens=None,
        )
    )

    payload = telemetry.model.payload()

    assert payload["input_tokens"] == 20
    assert payload["cached_input_tokens"] is None
    assert payload["cache_write_tokens"] is None
    assert payload["cache_read_ratio"] is None
    assert payload["reasoning_output_tokens"] is None

