from __future__ import annotations

from typing import Any, cast

import pytest

from tests.golden.instrumentation import instrument_local_session
from tests.golden.paid_budget import activate_paid_budget
from tests.golden.test_instrumentation import _ledger, _session, _stage_session
from tools.model import ModelStage


@pytest.mark.asyncio
async def test_legacy_instrumentation_marks_provider_exception_usage_unknown() -> None:
    session = _session()
    original = session.model.invoke
    calls = 0

    async def flaky_invoke(request: Any, controls: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return await original(request, controls)
        raise RuntimeError("provider transport exploded")

    session.model.invoke = flaky_invoke
    telemetry = instrument_local_session(session)

    first = await session.model.invoke(cast(Any, None), cast(Any, None))
    assert first.succeeded
    with pytest.raises(RuntimeError, match="transport exploded"):
        await session.model.invoke(cast(Any, None), cast(Any, None))

    assert telemetry.model.turns == 2
    assert telemetry.model.usage() == (10, 5, 15, None)
    assert telemetry.model.cache_usage() == (None, None, None)
    assert telemetry.model.payload()["cache_read_ratio"] is None


@pytest.mark.asyncio
async def test_stage_instrumentation_marks_dispatched_exception_usage_unknown() -> None:
    session, created = _stage_session()
    ledger = _ledger(turns=2)

    with activate_paid_budget(ledger, "golden-test"):
        telemetry = instrument_local_session(session)
        first = await session.models.model(ModelStage.PLANNING).invoke(
            cast(Any, None), cast(Any, None)
        )
        assert first.succeeded

        runtime = created["planning-model"]

        async def explode(request: Any, controls: Any) -> Any:
            del request, controls
            runtime.calls += 1
            raise RuntimeError("provider transport exploded")

        cast(Any, runtime).invoke = explode
        with pytest.raises(RuntimeError, match="transport exploded"):
            await session.models.model(ModelStage.PLANNING).invoke(
                cast(Any, None), cast(Any, None)
            )

    assert telemetry.model.turns == 2
    assert telemetry.model.cache_usage() == (None, None, None)
    planning = telemetry.model_stage_payload()["planning"]
    assert planning["turns"] == 2
    assert planning["cached_input_tokens"] is None
    assert planning["cache_write_tokens"] is None
    assert planning["reasoning_output_tokens"] is None
    assert planning["cache_read_ratio"] is None
    assert ledger.dispatched_calls == 2
