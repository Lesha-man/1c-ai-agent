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
class ControlledTransport:
    responses: dict[str, HttpResponse]
    calls: list[str]
    slow_urls: set[str]

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        del max_bytes
        self.calls.append(url)
        if url in self.slow_urls:
            await asyncio.sleep(timeout_seconds * 4)
        return self.responses[url]


def _response(
    url: str,
    body: str,
    *,
    status: int = 200,
) -> HttpResponse:
    return HttpResponse(url, status, {}, body.encode("utf-8"))


def _roots() -> tuple[str, ...]:
    return tuple(f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5))


def _url(suffix: str) -> str:
    return f"https://its.1c.ru/db/v8327doc/{suffix}"


def _request(
    query: str,
    *,
    pages: int = 40,
    concurrency: int = 4,
    timeout: float = 1.0,
) -> DocumentationSearchRequest:
    return DocumentationSearchRequest(
        query,
        "8.3.27",
        source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
        budget=DocumentationBudget(
            result_limit=1,
            max_context_bytes=2048,
            max_concurrency=concurrency,
            timeout_seconds=timeout,
        ),
    )


def _root_responses(*, first: str = "", second: str = "") -> dict[str, HttpResponse]:
    roots = _roots()
    return {
        roots[0]: _response(roots[0], first),
        roots[1]: _response(roots[1], second),
        roots[2]: _response(roots[2], "<p>other</p>"),
        roots[3]: _response(roots[3], "<p>other</p>"),
    }


@pytest.mark.asyncio
async def test_completed_navigation_sibling_survives_other_sibling_timeout() -> None:
    fast = _url("content/fast/hdoc")
    slow = _url("content/slow/hdoc")
    responses = _root_responses(
        first=f'<a href="{fast}">details</a><a href="{slow}">more details</a>'
    )
    responses[fast] = _response(
        fast,
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        "<h1>needle semantics</h1><p>accepted evidence</p>",
    )
    responses[slow] = _response(
        slow,
        "<title>1С:Предприятие 8.3.27. Документация</title><p>slow</p>",
    )
    transport = ControlledTransport(responses, [], {slow})
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(
        _request("needle semantics", pages=2, concurrency=2, timeout=0.05)
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].canonical_locator == fast
    assert transport.calls.count(fast) == 2
    assert transport.calls.count(slow) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (403, DocumentationStatus.ACCESS_REQUIRED),
        (429, DocumentationStatus.SOURCE_UNAVAILABLE),
        (408, DocumentationStatus.TIMEOUT),
    ],
)
async def test_nested_navigation_failure_is_preserved(
    status: int,
    expected: DocumentationStatus,
) -> None:
    nested = _url("content/failure/hdoc")
    responses = _root_responses(first=f'<a href="{nested}">details</a>')
    responses[nested] = _response(nested, "failure", status=status)
    transport = ControlledTransport(responses, [], set())
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("needle"))

    assert result.status is expected
    assert transport.calls.count(nested) == 1


@pytest.mark.asyncio
async def test_navigation_page_budget_is_shared_fairly_across_roots() -> None:
    first_a = _url("content/first-a/hdoc")
    first_b = _url("content/first-b/hdoc")
    second_hit = _url("content/second-hit/hdoc")
    responses = _root_responses(
        first=f'<a href="{first_a}">a</a><a href="{first_b}">b</a>',
        second=f'<a href="{second_hit}">details</a>',
    )
    responses[first_a] = _response(
        first_a,
        "<title>1С:Предприятие 8.3.27. Документация</title><h1>other</h1>",
    )
    responses[second_hit] = _response(
        second_hit,
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        "<h1>needle semantics</h1><p>second root evidence</p>",
    )
    transport = ControlledTransport(responses, [], set())
    provider = OneCOfficialDocsProvider(
        cast(DocumentationHttpTransport, transport),
        navigation_pages=2,
    )

    result = await provider.search(_request("needle semantics", pages=2, concurrency=2))

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].canonical_locator == second_hit
    assert first_a in transport.calls
    assert second_hit in transport.calls
    assert first_b not in transport.calls


@pytest.mark.asyncio
async def test_query_without_searchable_terms_never_fetches_navigation_pages() -> None:
    nested = _url("content/should-not-fetch/hdoc")
    responses = _root_responses(first=f'<a href="{nested}">details</a>')
    transport = ControlledTransport(responses, [], set())
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("! ? a"))

    assert result.status is DocumentationStatus.NO_RESULT
    assert transport.calls == list(_roots())
    assert nested not in transport.calls
