from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import integrations.llm.deepseek.adapter as adapter_module
from integrations.llm.deepseek import DeepSeekChatModel, DeepSeekChatSettings


class _RetryableCloseClient:
    def __init__(self, first_failure: BaseException) -> None:
        self.chat = SimpleNamespace(completions=SimpleNamespace())
        self._first_failure = first_failure
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            raise self._first_failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_failure",
    [RuntimeError("close failed"), asyncio.CancelledError()],
)
async def test_owned_client_close_can_retry_after_failure_or_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    first_failure: BaseException,
) -> None:
    client = _RetryableCloseClient(first_failure)
    monkeypatch.setattr(adapter_module, "_build_client", lambda _api_key: client)
    model = DeepSeekChatModel(
        DeepSeekChatSettings("deepseek-v4-pro", max_transport_retries=0),
        environ={"DEEPSEEK_API_KEY": "private-test-key"},
    )

    with pytest.raises(type(first_failure)):
        await model.close()

    await model.close()
    await model.close()

    assert client.close_calls == 2
