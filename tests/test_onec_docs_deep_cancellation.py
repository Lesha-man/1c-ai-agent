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
)


@dataclass
class CancellationTransport:
    nested_url: str
    started: asyncio.Event
    cancelled: asyncio.Event

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        del timeout_seconds, max_bytes
        roots = tuple(
            f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5)
        )
        if url == roots[0]:
            return HttpResponse(
                url,
                200,
                {},
                f'<a href="{self.nested_url}">details</a>'.encode(),
            )
        if url in roots[1:]:
            return HttpResponse(url, 200, {}, b"<p>other</p>")
        if url != self.nested_url:
            raise AssertionError(f"unexpected URL: {url}")
        self.started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        raise AssertionError("owned navigation request was not cancelled")


@pytest.mark.asyncio
async def test_cancelling_search_cancels_and_awaits_owned_navigation_tasks() -> None:
    nested = "https://its.1c.ru/db/v8327doc/content/cancel/hdoc"
    started = asyncio.Event()
    cancelled = asyncio.Event()
    provider = OneCOfficialDocsProvider(
        cast(
            DocumentationHttpTransport,
            CancellationTransport(nested, started, cancelled),
        )
    )
    request = DocumentationSearchRequest(
        "needle",
        "8.3.27",
        source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
        budget=DocumentationBudget(timeout_seconds=5.0),
    )

    search_task = asyncio.create_task(provider.search(request))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    search_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await search_task

    assert cancelled.is_set()
