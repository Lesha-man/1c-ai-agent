from __future__ import annotations

import os

import pytest

from integrations.llm.openai import OpenAIResponsesModel, OpenAIResponsesSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelFailureKind,
    ModelRequest,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_openai_responses_live_structured_smoke_is_explicit_opt_in() -> None:
    if os.environ.get("OPENAI_LIVE_SMOKE") != "1":
        pytest.skip("set OPENAI_LIVE_SMOKE=1 for the paid provider smoke")
    model_id = os.environ.get("OPENAI_MODEL", "").strip()
    if not model_id:
        pytest.fail("OPENAI_MODEL is required when OPENAI_LIVE_SMOKE=1")
    schema = JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("ok", JsonSchema(JsonType.BOOLEAN)),),
        max_properties=1,
    )
    request = ModelRequest(
        request_id="openai-live-smoke",
        segments=(
            ContextSegment(
                "policy",
                ContextSegmentKind.SYSTEM_POLICY,
                "Return only the requested structured output. Do not call external tools.",
            ),
            ContextSegment(
                "goal",
                ContextSegmentKind.USER_GOAL,
                "Return an object with ok=true.",
            ),
        ),
        output_schema=schema,
    )
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings(
            model_id,
            store=False,
            max_output_tokens=128,
            max_transport_retries=1,
        )
    )
    try:
        result = await model.invoke(request)
    finally:
        await model.close()

    if result.failure is not None:
        assert result.failure.kind is not ModelFailureKind.AUTHENTICATION, result.failure.message
    assert result.succeeded
    assert result.structured_output_json == '{"ok":true}'
