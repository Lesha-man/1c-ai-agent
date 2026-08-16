from __future__ import annotations

from openai import OpenAIError

import integrations.llm.openai.proxy as proxy_module


class _NotFoundModel407(OpenAIError):
    status_code = 404


def test_proxy_407_text_fallback_does_not_override_definitive_provider_status() -> None:
    error = _NotFoundModel407("requested model-407 does not exist")

    assert proxy_module._is_proxy_authentication_failure(error) is False
