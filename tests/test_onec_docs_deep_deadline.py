from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import cast

import pytest

from integrations.onec_docs import (
    DocumentationHttpTransport,
    HttpResponse,
    OneCOfficialDocsProvider,
)
from tools.onec_docs import (
    DocumentationBudget,
    DocumentationSearchRequest,
    DocumentationSource,
    DocumentationSourcePolicy,
    DocumentationStatus,
)


@dataclass
class SlowNestedTransport:
    responses: dict[str, HttpResponse]
    slow_url: str
    calls: list[str]

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        del max_bytes
        self.calls.append(url)
        if url == self.slow_url:
            await asyncio.sleep(timeout_seconds * 4)
        return self.responses[url]


def _response(url: str, body: str) -> HttpResponse:
    return HttpResponse(url, 200, {}, body.encode("utf-8"))


@pytest.mark.asyncio
async def test_deep_navigation_timeout_is_truthful_and_bounded() -> None:
    roots = tuple(
        f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5)
    )
    slow = "https://its.1c.ru/db/v8327doc/content/53/hdoc"
    responses = {
        roots[0]: _response(roots[0], f'<a href="{slow}">Работа с запросами</a>'),
        roots[1]: _response(roots[1], "<p>administrator</p>"),
        roots[2]: _response(roots[2], "<p>client server</p>"),
        roots[3]: _response(roots[3], "<p>user</p>"),
        slow: _response(
            slow,
            '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>',
        ),
    }
    transport = SlowNestedTransport(responses, slow, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(
        DocumentationSearchRequest(
            "СрезПоследних",
            "8.3.27",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
            budget=DocumentationBudget(
                result_limit=1,
                max_context_bytes=1024,
                timeout_seconds=0.02,
                max_concurrency=1,
            ),
        )
    )

    assert result.status is DocumentationStatus.TIMEOUT
    assert transport.calls.count(slow) == 1
