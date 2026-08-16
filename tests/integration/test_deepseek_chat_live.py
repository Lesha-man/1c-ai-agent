from __future__ import annotations

import json
import os

import pytest

from integrations.llm.deepseek import DeepSeekChatModel, DeepSeekChatSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelRequest,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_deepseek_structured_output_live_smoke() -> None:
    if os.environ.get("RUN_LIVE_DEEPSEEK_SMOKE") != "1":
        pytest.skip("set RUN_LIVE_DEEPSEEK_SMOKE=1 for the paid live DeepSeek smoke")
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        pytest.skip("DEEPSEEK_API_KEY is required for the paid live DeepSeek smoke")

    request = ModelRequest(
        request_id="deepseek-live-smoke",
        segments=(
            ContextSegment(
                "goal",
                ContextSegmentKind.USER_GOAL,
                "Return JSON with ok set to true.",
            ),
        ),
        output_schema=JsonSchema(
            JsonType.OBJECT,
            properties=(JsonProperty("ok", JsonSchema(JsonType.BOOLEAN)),),
            max_properties=1,
        ),
    )
    model = DeepSeekChatModel(
        DeepSeekChatSettings(
            os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash"),
            reasoning_effort="none",
            max_tokens=64,
            max_transport_retries=0,
        )
    )
    try:
        result = await model.invoke(request)
    finally:
        await model.close()

    assert result.succeeded, result.failure
    assert result.structured_output_json is not None
    assert json.loads(result.structured_output_json) == {"ok": True}
