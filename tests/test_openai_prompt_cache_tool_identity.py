from __future__ import annotations

from dataclasses import replace

from integrations.llm.openai import OpenAIResponsesSettings
from tests.test_openai_prompt_cache import _cache_key, _request
from tools.model import semantic_tool_schemas
from tools.onec import Capability, CapabilityManifest, CapabilityName, MutationEffect


def _manifest(name: CapabilityName) -> CapabilityManifest:
    return CapabilityManifest(
        (
            Capability(
                name,
                True,
                MutationEffect.READ_ONLY,
                True,
                False,
                True,
            ),
        )
    )


def test_prompt_cache_key_invalidates_when_tool_declarations_change() -> None:
    settings = OpenAIResponsesSettings(
        "gpt-5.6-terra",
        reasoning_effort="high",
        max_transport_retries=0,
    )
    baseline = _request()
    search_request = replace(
        baseline,
        tools=semantic_tool_schemas(_manifest(CapabilityName.SEARCH_CODE)),
    )
    read_request = replace(
        baseline,
        tools=semantic_tool_schemas(_manifest(CapabilityName.READ_TEXT)),
    )

    assert _cache_key(search_request, settings) != _cache_key(read_request, settings)
