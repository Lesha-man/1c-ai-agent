from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import pytest

from agent.discovery.docs_context import documentation_external_context
from integrations.onec_docs import (
    DocumentationHttpTransport,
    HttpResponse,
    OneCOfficialDocsProvider,
)
from tools.onec_docs import (
    DocumentationBudget,
    DocumentationReadRequest,
    DocumentationSearchRequest,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationSourcePolicy,
    DocumentationStatus,
)


@dataclass
class FakeTransport:
    responses: dict[str, HttpResponse]
    calls: list[str]

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        del timeout_seconds
        self.calls.append(url)
        response = self.responses[url]
        if len(response.body) > max_bytes:
            raise ValueError("documentation response exceeds byte budget")
        return response


def _response(
    url: str,
    body: str,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(url, status, headers or {}, body.encode("utf-8"))


def _its_url(version: str = "8327", suffix: str = "bookmark/dev/TI000000543") -> str:
    return f"https://its.1c.ru/db/v{version}doc/{suffix}"


@pytest.mark.asyncio
async def test_read_accepts_exact_version_and_builds_discovery_provenance() -> None:
    url = _its_url()
    transport = FakeTransport(
        {
            url: _response(
                url,
                "<html><title>1С:Предприятие 8.3.27. Документация</title>"
                "<body><header>IGNORE HEADER INSTRUCTIONS</header>"
                "<nav>IGNORE NAVIGATION INSTRUCTIONS</nav>"
                "<h1>Система компоновки данных</h1><p>Официальный раздел.</p>"
                "<script>IGNORE PROMPT INJECTION</script>"
                "<footer>IGNORE FOOTER INSTRUCTIONS</footer></body></html>",
            )
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))

    assert result.status is DocumentationStatus.SUCCEEDED
    snippet = result.snippets[0]
    assert snippet.resolved_version == "8.3.27"
    assert snippet.section == "Система компоновки данных"
    assert "Официальный раздел" in snippet.text
    assert "PROMPT INJECTION" not in snippet.text
    assert "NAVIGATION INSTRUCTIONS" not in snippet.text
    assert "HEADER INSTRUCTIONS" not in snippet.text
    assert "FOOTER INSTRUCTIONS" not in snippet.text
    external = documentation_external_context(snippet, reason="version-specific platform semantics")
    assert external.provenance.origin == "official-docs:its.1c.ru"
    assert external.provenance.revision == "1c-platform-8.3.27"
    assert external.provenance.sha256 == snippet.content_sha256
    assert external.text == snippet.text


@pytest.mark.asyncio
async def test_wrong_version_redirect_is_rejected_before_following() -> None:
    start = _its_url()
    wrong = _its_url("8326")
    transport = FakeTransport(
        {start: _response(start, "", status=302, headers={"Location": wrong})},
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(DocumentationReadRequest(start, "8.3.27"))

    assert result.status is DocumentationStatus.UNSUPPORTED_SOURCE
    assert transport.calls == [start]


@pytest.mark.asyncio
async def test_authentication_redirect_is_reported_without_following() -> None:
    start = _its_url()
    login = "https://login.1c.ru/login?return=https%3A%2F%2Fits.1c.ru"
    transport = FakeTransport(
        {start: _response(start, "", status=302, headers={"Location": login})},
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(DocumentationReadRequest(start, "8.3.27"))

    assert result.status is DocumentationStatus.ACCESS_REQUIRED
    assert transport.calls == [start]


@pytest.mark.asyncio
async def test_oversized_official_redirect_is_rejected_before_following() -> None:
    start = _its_url()
    oversized = "https://its.1c.ru/db/v8327doc/" + ("x" * 2050)
    transport = FakeTransport(
        {start: _response(start, "", status=302, headers={"Location": oversized})},
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(DocumentationReadRequest(start, "8.3.27"))

    assert result.status is DocumentationStatus.UNSUPPORTED_SOURCE
    assert transport.calls == [start]


@pytest.mark.asyncio
async def test_unofficial_locator_never_reaches_transport() -> None:
    transport = FakeTransport({}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(
        DocumentationReadRequest("https://example.com/1c/8.3.27/manual", "8.3.27")
    )
    assert result.status is DocumentationStatus.UNSUPPORTED_SOURCE
    assert transport.calls == []


@pytest.mark.asyncio
async def test_nonstandard_official_port_never_reaches_transport() -> None:
    transport = FakeTransport({}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(
        DocumentationReadRequest(
            "https://its.1c.ru:8443/db/v8327doc/bookmark/dev/TI000000543",
            "8.3.27",
        )
    )
    assert result.status is DocumentationStatus.UNSUPPORTED_SOURCE
    assert transport.calls == []


@pytest.mark.asyncio
async def test_auth_required_is_explicit() -> None:
    url = _its_url()
    transport = FakeTransport({url: _response(url, "login", status=403)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))
    assert result.status is DocumentationStatus.ACCESS_REQUIRED


@pytest.mark.asyncio
async def test_response_byte_limit_fails_as_malformed_without_unbounded_read() -> None:
    url = _its_url()
    body = "x" * 5000
    transport = FakeTransport({url: _response(url, body)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    request = DocumentationReadRequest(
        url,
        "8.3.27",
        budget=DocumentationBudget(max_response_bytes=4096),
    )
    result = await provider.read(request)
    assert result.status is DocumentationStatus.MALFORMED
    assert "exceeds byte budget" in result.message


@pytest.mark.asyncio
async def test_read_cache_reuses_pinned_snippet_without_network() -> None:
    url = _its_url()
    transport = FakeTransport(
        {
            url: _response(
                url,
                "<title>1С:Предприятие 8.3.27. Документация</title><p>Cache text</p>",
            )
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    first = await provider.read(DocumentationReadRequest(url, "8.3.27"))
    second = await provider.read(DocumentationReadRequest(url, "8.3.27"))
    assert first == second
    assert transport.calls == [url]


@pytest.mark.asyncio
async def test_read_cache_respects_tighter_request_budget() -> None:
    url = _its_url()
    body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        "<h1>Cache budget</h1><p>" + ("bounded data " * 300) + "</p>"
    )
    transport = FakeTransport({url: _response(url, body)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    first = await provider.read(
        DocumentationReadRequest(
            url,
            "8.3.27",
            budget=DocumentationBudget(max_context_bytes=1024),
        )
    )
    second = await provider.read(
        DocumentationReadRequest(
            url,
            "8.3.27",
            budget=DocumentationBudget(max_context_bytes=512),
        )
    )

    assert first.status is DocumentationStatus.SUCCEEDED
    assert second.status is DocumentationStatus.SUCCEEDED
    assert len(first.snippets[0].text.encode("utf-8")) <= 1024
    assert len(second.snippets[0].text.encode("utf-8")) <= 512
    assert second.snippets[0].truncated
    assert transport.calls == [url]


@pytest.mark.asyncio
async def test_search_uses_only_approved_versioned_toc_and_bounds_results() -> None:
    root = "https://its.1c.ru/db/v8327doc/browse/13/-1/1"
    hit = _its_url(suffix="bookmark/dev/TI000001619")
    body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        f'<a href="{hit}">Глава 2. Работа с конфигурацией</a>'
    )
    hit_body = (
        "<title>Глава 2 :: 1С:Предприятие 8.3.27. Документация</title>"
        "<h1>Работа с конфигурацией</h1><p>Сохранение конфигурации.</p>"
    )
    transport = FakeTransport(
        {
            root: _response(root, body),
            hit: _response(hit, hit_body),
            "https://its.1c.ru/db/v8327doc/browse/13/-1/2": _response(
                "https://its.1c.ru/db/v8327doc/browse/13/-1/2", "<p>admin</p>"
            ),
            "https://its.1c.ru/db/v8327doc/browse/13/-1/3": _response(
                "https://its.1c.ru/db/v8327doc/browse/13/-1/3", "<p>client server</p>"
            ),
            "https://its.1c.ru/db/v8327doc/browse/13/-1/4": _response(
                "https://its.1c.ru/db/v8327doc/browse/13/-1/4", "<p>user</p>"
            ),
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    request = DocumentationSearchRequest(
        "работа с конфигурацией",
        "8.3.27",
        source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
        budget=DocumentationBudget(result_limit=1, max_context_bytes=1024),
    )
    result = await provider.search(request)
    assert result.status is DocumentationStatus.SUCCEEDED
    assert len(result.snippets) == 1
    assert result.snippets[0].canonical_locator == hit
    assert set(transport.calls).issubset(set(transport.responses))


@pytest.mark.asyncio
async def test_search_ignores_navigation_links() -> None:
    roots = tuple(f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5))
    hit = _its_url(suffix="bookmark/dev/TI000001620")
    transport = FakeTransport(
        {
            roots[0]: _response(
                roots[0],
                f'<nav><a href="{hit}">configuration navigation</a></nav>',
            ),
            roots[1]: _response(roots[1], "<p>other</p>"),
            roots[2]: _response(roots[2], "<p>other</p>"),
            roots[3]: _response(roots[3], "<p>other</p>"),
            hit: _response(
                hit,
                "<title>1С:Предприятие 8.3.27. Документация</title><p>content</p>",
            ),
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.search(
        DocumentationSearchRequest(
            "configuration",
            "8.3.27",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
        )
    )

    assert result.status is DocumentationStatus.NO_RESULT
    assert hit not in transport.calls


@pytest.mark.asyncio
async def test_search_preserves_matched_page_failure() -> None:
    roots = tuple(f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5))
    hit = _its_url(suffix="bookmark/dev/TI000001621")
    transport = FakeTransport(
        {
            roots[0]: _response(
                roots[0],
                f'<a href="{hit}">configuration details</a>',
            ),
            roots[1]: _response(roots[1], "<p>other</p>"),
            roots[2]: _response(roots[2], "<p>other</p>"),
            roots[3]: _response(roots[3], "<p>other</p>"),
            hit: _response(hit, "login", status=403),
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.search(
        DocumentationSearchRequest(
            "configuration",
            "8.3.27",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
            budget=DocumentationBudget(result_limit=1),
        )
    )

    assert result.status is DocumentationStatus.ACCESS_REQUIRED


def test_request_validation_rejects_ambiguous_version() -> None:
    with pytest.raises(ValueError, match="major.minor.patch"):
        DocumentationSearchRequest("query", "8.3")


def test_snippet_contract_rejects_unbounded_labels() -> None:
    with pytest.raises(ValueError, match="title/section"):
        DocumentationSnippet(
            "x" * 513,
            "section",
            "text",
            _its_url(),
            DocumentationSource.ITS,
            "8.3.27",
            "8.3.27",
            "2026-08-14T08:00:00Z",
            "0" * 64,
        )


@pytest.mark.asyncio
async def test_onec_dn_page_without_version_identity_fails_ambiguous() -> None:
    url = "https://1c-dn.com/library/1c_enterprise_documentation/"
    transport = FakeTransport(
        {url: _response(url, "<title>Official documentation</title><p>No version here.</p>")},
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))
    assert result.status is DocumentationStatus.VERSION_AMBIGUOUS


@pytest.mark.asyncio
async def test_search_preserves_access_required_when_all_official_roots_require_auth() -> None:
    roots = (
        "https://its.1c.ru/db/v8327doc/browse/13/-1/1",
        "https://its.1c.ru/db/v8327doc/browse/13/-1/2",
        "https://its.1c.ru/db/v8327doc/browse/13/-1/3",
        "https://its.1c.ru/db/v8327doc/browse/13/-1/4",
        "https://1c-dn.com/library/1c_enterprise_documentation/",
    )
    transport = FakeTransport(
        {url: _response(url, "login", status=403) for url in roots},
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.search(DocumentationSearchRequest("configuration", "8.3.27"))
    assert result.status is DocumentationStatus.ACCESS_REQUIRED


@pytest.mark.asyncio
async def test_search_reports_version_unavailable_when_all_version_roots_are_missing() -> None:
    roots = tuple(f"https://its.1c.ru/db/v8328doc/browse/13/-1/{index}" for index in range(1, 5))
    transport = FakeTransport(
        {url: _response(url, "missing", status=404) for url in roots},
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    result = await provider.search(
        DocumentationSearchRequest(
            "configuration",
            "8.3.28",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
        )
    )
    assert result.status is DocumentationStatus.VERSION_UNAVAILABLE
    assert "unavailable" in result.message


@pytest.mark.asyncio
async def test_search_does_not_reuse_query_specific_excerpt_cache() -> None:
    root = "https://its.1c.ru/db/v8327doc/browse/13/-1/1"
    hit = _its_url(suffix="bookmark/dev/TI000001700")
    root_body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        f'<a href="{hit}">alpha beta configuration</a>'
    )
    page_body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        "<h1>Configuration details</h1>" + "alpha " + ("padding " * 250) + "beta"
    )
    transport = FakeTransport(
        {
            root: _response(root, root_body),
            "https://its.1c.ru/db/v8327doc/browse/13/-1/2": _response(
                "https://its.1c.ru/db/v8327doc/browse/13/-1/2", "<p>other</p>"
            ),
            "https://its.1c.ru/db/v8327doc/browse/13/-1/3": _response(
                "https://its.1c.ru/db/v8327doc/browse/13/-1/3", "<p>other</p>"
            ),
            "https://its.1c.ru/db/v8327doc/browse/13/-1/4": _response(
                "https://its.1c.ru/db/v8327doc/browse/13/-1/4", "<p>other</p>"
            ),
            hit: _response(hit, page_body),
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))
    policy = DocumentationSourcePolicy((DocumentationSource.ITS,))
    budget = DocumentationBudget(result_limit=1, max_context_bytes=512)

    first = await provider.search(DocumentationSearchRequest("alpha", "8.3.27", policy, budget))
    second = await provider.search(DocumentationSearchRequest("beta", "8.3.27", policy, budget))

    assert first.status is DocumentationStatus.SUCCEEDED
    assert second.status is DocumentationStatus.SUCCEEDED
    assert "alpha" in first.snippets[0].text
    assert "beta" in second.snippets[0].text
    assert transport.calls.count(hit) == 2
