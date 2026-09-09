from __future__ import annotations

import re

import pytest

import integrations.llm.openai.adapter as adapter_module
from integrations.llm.openai import OpenAIResponsesSettings
from tools.model import (
    ContextSegment,
    ContextSegmentKind,
    JsonProperty,
    JsonSchema,
    JsonType,
    ModelRequest,
    ModelUsage,
)


def _output_schema(*, max_length: int = 32) -> JsonSchema:
    return JsonSchema(
        JsonType.OBJECT,
        properties=(JsonProperty("decision", JsonSchema(JsonType.STRING, max_length=max_length)),),
        max_properties=1,
    )


def _request(
    *,
    request_id: str = "cache-request",
    policy: str = "Use only declared tools.",
    skill: str = "Inspect the smallest relevant source.",
    goal: str = "Inspect Catalog.Items",
    schema: JsonSchema | None = None,
) -> ModelRequest:
    return ModelRequest(
        request_id=request_id,
        segments=(
            ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, policy),
            ContextSegment(
                "skill",
                ContextSegmentKind.SELECTED_SKILL,
                skill,
                provenance="cc-1c-skills@pinned",
            ),
            ContextSegment("goal", ContextSegmentKind.USER_GOAL, goal),
        ),
        output_schema=schema or _output_schema(),
    )


def _request_with_tool_evidence(
    *,
    stable_contract: str,
    dynamic_evidence: str,
) -> ModelRequest:
    return ModelRequest(
        request_id="tool-evidence-cache-request",
        segments=(
            ContextSegment("policy", ContextSegmentKind.SYSTEM_POLICY, "stable policy"),
            ContextSegment(
                "capability-contract",
                ContextSegmentKind.TOOL_EVIDENCE,
                stable_contract,
                provenance="repository capability manifest",
                cache_stable=True,
            ),
            ContextSegment(
                "dynamic-evidence",
                ContextSegmentKind.TOOL_EVIDENCE,
                dynamic_evidence,
                provenance="task evidence",
            ),
            ContextSegment("goal", ContextSegmentKind.USER_GOAL, "dynamic goal"),
        ),
        output_schema=_output_schema(),
    )


def _cache_key(request: ModelRequest, settings: OpenAIResponsesSettings) -> str:
    payload = adapter_module._build_request_payload(request, settings)
    value = payload["prompt_cache_key"]
    assert isinstance(value, str)
    return value


def test_model_usage_cache_details_are_optional_and_bounded() -> None:
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=20,
        total_tokens=120,
        cached_input_tokens=60,
        cache_write_tokens=30,
        reasoning_output_tokens=12,
    )

    assert usage.cached_input_tokens == 60
    assert usage.cache_write_tokens == 30
    assert usage.reasoning_output_tokens == 12

    with pytest.raises(ValueError, match="cached_input_tokens"):
        ModelUsage(input_tokens=10, cached_input_tokens=11)
    with pytest.raises(ValueError, match="cache_write_tokens"):
        ModelUsage(input_tokens=10, cache_write_tokens=11)
    with pytest.raises(ValueError, match="reasoning_output_tokens"):
        ModelUsage(output_tokens=10, reasoning_output_tokens=11)


def test_openai_usage_normalization_preserves_cache_and_reasoning_details() -> None:
    usage = adapter_module._normalize_usage(
        {
            "input_tokens": 1000,
            "input_tokens_details": {
                "cached_tokens": 640,
                "cache_write_tokens": 256,
            },
            "output_tokens": 120,
            "output_tokens_details": {"reasoning_tokens": 80},
            "total_tokens": 1120,
        }
    )

    assert usage is not None
    assert usage.input_tokens == 1000
    assert usage.cached_input_tokens == 640
    assert usage.cache_write_tokens == 256
    assert usage.output_tokens == 120
    assert usage.reasoning_output_tokens == 80
    assert usage.total_tokens == 1120


def test_openai_usage_absent_cache_details_remain_unknown() -> None:
    usage = adapter_module._normalize_usage(
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    )

    assert usage is not None
    assert usage.cached_input_tokens is None
    assert usage.cache_write_tokens is None
    assert usage.reasoning_output_tokens is None


def test_openai_usage_invalid_optional_detail_fails_closed() -> None:
    with pytest.raises(ValueError, match="usage shape"):
        adapter_module._normalize_usage(
            {
                "input_tokens": 10,
                "input_tokens_details": {"cached_tokens": True},
                "output_tokens": 5,
                "total_tokens": 15,
            }
        )


def test_prompt_cache_key_is_stable_bounded_and_excludes_dynamic_goal() -> None:
    settings = OpenAIResponsesSettings(
        "gpt-5.6-terra",
        reasoning_effort="high",
        max_transport_retries=0,
    )
    first = _cache_key(_request(), settings)
    same_semantics = _cache_key(_request(request_id="another-request"), settings)
    changed_dynamic_goal = _cache_key(_request(goal="Inspect Document.Sales"), settings)

    assert first == same_semantics == changed_dynamic_goal
    assert len(first) == 64
    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert "Catalog.Items" not in first


def test_prompt_cache_key_invalidates_on_profile_or_stable_prefix_change() -> None:
    base_settings = OpenAIResponsesSettings(
        "gpt-5.6-terra",
        reasoning_effort="high",
        max_transport_retries=0,
    )
    baseline = _cache_key(_request(), base_settings)

    assert (
        _cache_key(
            _request(),
            OpenAIResponsesSettings(
                "gpt-5.6-terra-alt",
                reasoning_effort="high",
                max_transport_retries=0,
            ),
        )
        != baseline
    )
    assert (
        _cache_key(
            _request(),
            OpenAIResponsesSettings(
                "gpt-5.6-terra",
                reasoning_effort="medium",
                max_transport_retries=0,
            ),
        )
        != baseline
    )
    assert _cache_key(_request(policy="Different stable policy."), base_settings) != baseline
    assert _cache_key(_request(skill="Different selected skill."), base_settings) != baseline
    assert _cache_key(_request(schema=_output_schema(max_length=64)), base_settings) != baseline
    assert (
        _cache_key(
            _request(),
            OpenAIResponsesSettings(
                "gpt-5.6-terra",
                reasoning_effort="high",
                store=True,
                max_transport_retries=0,
            ),
        )
        != baseline
    )
    assert (
        _cache_key(
            _request(),
            OpenAIResponsesSettings(
                "gpt-5.6-terra",
                api_key_env="OPENAI_ALT_KEY",
                reasoning_effort="high",
                max_transport_retries=0,
            ),
        )
        != baseline
    )


def test_prompt_cache_key_includes_only_explicitly_stable_tool_evidence() -> None:
    settings = OpenAIResponsesSettings(
        "gpt-5.6-terra",
        reasoning_effort="high",
        max_transport_retries=0,
    )
    baseline = _cache_key(
        _request_with_tool_evidence(
            stable_contract="capabilities:v1",
            dynamic_evidence="task evidence one",
        ),
        settings,
    )
    changed_dynamic = _cache_key(
        _request_with_tool_evidence(
            stable_contract="capabilities:v1",
            dynamic_evidence="task evidence two",
        ),
        settings,
    )
    changed_contract = _cache_key(
        _request_with_tool_evidence(
            stable_contract="capabilities:v2",
            dynamic_evidence="task evidence one",
        ),
        settings,
    )

    assert changed_dynamic == baseline
    assert changed_contract != baseline


def test_openai_usage_object_details_and_zero_cache_are_preserved() -> None:
    usage = adapter_module._normalize_usage(
        type(
            "Usage",
            (),
            {
                "input_tokens": 20,
                "input_tokens_details": type(
                    "InputDetails",
                    (),
                    {"cached_tokens": 0, "cache_write_tokens": 10},
                )(),
                "output_tokens": 4,
                "output_tokens_details": type(
                    "OutputDetails",
                    (),
                    {"reasoning_tokens": 2},
                )(),
                "total_tokens": 24,
            },
        )()
    )

    assert usage is not None
    assert usage.cached_input_tokens == 0
    assert usage.cache_write_tokens == 10
    assert usage.reasoning_output_tokens == 2
