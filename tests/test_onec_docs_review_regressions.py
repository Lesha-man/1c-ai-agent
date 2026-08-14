from __future__ import annotations

import socket
from dataclasses import dataclass
from http.client import HTTPException
from typing import ClassVar, cast

import pytest

import integrations.onec_docs.http as http_module
from integrations.onec_docs import (
    DocumentationHttpTransport,
    HttpResponse,
    OneCOfficialDocsProvider,
    UrllibDocumentationTransport,
)
from tools.onec_docs import (
    DocumentationBudget,
    DocumentationReadRequest,
    DocumentationSearchRequest,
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


class ExceptionTransport:
    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        del url, timeout_seconds, max_bytes
        raise HTTPException("broken status line")


def _response(
    url: str,
    body: str,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(url, status, headers or {}, body.encode("utf-8"))


def _its_url(suffix: str = "bookmark/dev/TI000000543") -> str:
    return f"https://its.1c.ru/db/v8327doc/{suffix}"


@pytest.mark.asyncio
async def test_long_read_propagates_excerpt_truncation() -> None:
    url = _its_url()
    body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        "<h1>Long section</h1><p>" + ("bounded evidence " * 300) + "</p>"
    )
    transport = FakeTransport({url: _response(url, body)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(
        DocumentationReadRequest(
            url,
            "8.3.27",
            budget=DocumentationBudget(max_context_bytes=512),
        )
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].truncated
    assert len(result.snippets[0].text.encode("utf-8")) <= 512


@pytest.mark.asyncio
async def test_larger_read_refetches_truncated_cache_entry() -> None:
    url = _its_url()
    body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        "<h1>Cache growth</h1><p>" + ("recoverable evidence " * 300) + "</p>"
    )
    transport = FakeTransport({url: _response(url, body)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    small = await provider.read(
        DocumentationReadRequest(
            url,
            "8.3.27",
            budget=DocumentationBudget(max_context_bytes=512),
        )
    )
    large = await provider.read(
        DocumentationReadRequest(
            url,
            "8.3.27",
            budget=DocumentationBudget(max_context_bytes=1024),
        )
    )

    assert small.status is DocumentationStatus.SUCCEEDED
    assert large.status is DocumentationStatus.SUCCEEDED
    assert len(large.snippets[0].text.encode("utf-8")) > len(small.snippets[0].text.encode("utf-8"))
    assert transport.calls == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (408, DocumentationStatus.TIMEOUT),
        (429, DocumentationStatus.SOURCE_UNAVAILABLE),
    ],
)
async def test_transient_http_statuses_preserve_availability_semantics(
    status: int,
    expected: DocumentationStatus,
) -> None:
    url = _its_url()
    transport = FakeTransport({url: _response(url, "transient", status=status)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))

    assert result.status is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "locator",
    [
        "https://its.1c.ru/db/v8327doc/../../login",
        "https://its.1c.ru/db/v8327doc/%2e%2e/%2e%2e/login",
        "https://its.1c.ru/db/v8327doc/%252e%252e/login",
        "https://its.1c.ru/db/v8327doc/%2f..%2flogin",
    ],
)
async def test_noncanonical_versioned_paths_are_rejected_before_transport(locator: str) -> None:
    transport = FakeTransport({}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest(locator, "8.3.27"))

    assert result.status is DocumentationStatus.UNSUPPORTED_SOURCE
    assert transport.calls == []


@pytest.mark.asyncio
async def test_malformed_locator_is_a_structured_source_failure() -> None:
    transport = FakeTransport({}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest("https://[", "8.3.27"))

    assert result.status is DocumentationStatus.UNSUPPORTED_SOURCE
    assert transport.calls == []


@pytest.mark.asyncio
async def test_malformed_search_link_does_not_abort_search() -> None:
    roots = tuple(f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5))
    transport = FakeTransport(
        {
            roots[0]: _response(roots[0], '<a href="https://[">configuration</a>'),
            roots[1]: _response(roots[1], "<p>other</p>"),
            roots[2]: _response(roots[2], "<p>other</p>"),
            roots[3]: _response(roots[3], "<p>other</p>"),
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


@pytest.mark.asyncio
async def test_malformed_http_stream_is_a_structured_failure() -> None:
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, ExceptionTransport()))

    result = await provider.read(DocumentationReadRequest(_its_url(), "8.3.27"))

    assert result.status is DocumentationStatus.MALFORMED
    assert "HTTP" in result.message


@pytest.mark.asyncio
async def test_successful_status_login_form_is_access_required() -> None:
    url = _its_url()
    body = (
        "<title>1С:Предприятие 8.3.27. Документация</title>"
        '<form action="/auth"><input type="password" name="password"></form>'
    )
    transport = FakeTransport({url: _response(url, body)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))

    assert result.status is DocumentationStatus.ACCESS_REQUIRED


@pytest.mark.asyncio
async def test_unversioned_official_hub_with_multiple_versions_is_ambiguous() -> None:
    url = "https://1c-dn.com/library/1c_enterprise_documentation/"
    body = (
        "<title>Core Platform Manuals</title>"
        "<p>1C:Enterprise 8.3.27 manuals</p>"
        "<p>1C:Enterprise 8.3.26 manuals</p>"
    )
    transport = FakeTransport({url: _response(url, body)}, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))

    assert result.status is DocumentationStatus.VERSION_AMBIGUOUS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sources", "expected_source"),
    [
        (
            (DocumentationSource.ITS, DocumentationSource.ONEC_DN),
            DocumentationSource.ITS,
        ),
        (
            (DocumentationSource.ONEC_DN, DocumentationSource.ITS),
            DocumentationSource.ONEC_DN,
        ),
    ],
)
async def test_search_ties_preserve_configured_source_preference(
    sources: tuple[DocumentationSource, ...],
    expected_source: DocumentationSource,
) -> None:
    its_roots = tuple(
        f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5)
    )
    dn_root = "https://1c-dn.com/library/1c_enterprise_documentation/"
    its_hit = _its_url("bookmark/dev/TI000001800")
    dn_hit = "https://1c-dn.com/library/8_3_27_configuration_test/"
    responses = {
        its_roots[0]: _response(its_roots[0], f'<a href="{its_hit}">configuration topic</a>'),
        its_roots[1]: _response(its_roots[1], "<p>other</p>"),
        its_roots[2]: _response(its_roots[2], "<p>other</p>"),
        its_roots[3]: _response(its_roots[3], "<p>other</p>"),
        dn_root: _response(dn_root, f'<a href="{dn_hit}">configuration topic</a>'),
        its_hit: _response(
            its_hit,
            "<title>1С:Предприятие 8.3.27. Документация</title>"
            "<h1>Configuration</h1><p>ITS evidence.</p>",
        ),
        dn_hit: _response(
            dn_hit,
            "<title>1C:Enterprise 8.3.27</title><h1>Configuration</h1><p>1c-dn evidence.</p>",
        ),
    }
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(
        DocumentationSearchRequest(
            "configuration topic",
            "8.3.27",
            source_policy=DocumentationSourcePolicy(sources),
            budget=DocumentationBudget(result_limit=1),
        )
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].source is expected_source


class _StaticResolver:
    async def resolve(
        self,
        host: str,
        port: int,
        deadline: float,
    ) -> tuple[http_module.ResolvedAddress, ...]:
        del host, deadline
        return ((socket.AF_INET, socket.SOCK_STREAM, 0, ("127.0.0.1", port)),)


class _FakeSocket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)


class _TimeoutResponse:
    status = 200

    def getheaders(self) -> list[tuple[str, str]]:
        return []

    def read(self, amount: int) -> bytes:
        del amount
        raise TimeoutError("simulated socket deadline")


class _TimeoutConnection:
    instances: ClassVar[list[_TimeoutConnection]] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        del host, port, timeout
        self.sock: _FakeSocket | None = None
        self.closed = False
        self.__class__.instances.append(self)

    def request(self, method: str, target: str, headers: dict[str, str]) -> None:
        del method, target, headers

    def getresponse(self) -> _TimeoutResponse:
        return _TimeoutResponse()

    def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_stdlib_transport_closes_connection_when_total_read_deadline_fires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _TimeoutConnection.instances.clear()
    fake_socket = _FakeSocket()
    monkeypatch.setattr(http_module, "HTTPConnection", _TimeoutConnection)
    monkeypatch.setattr(http_module, "_open_tls_socket", lambda *args: fake_socket)
    transport = UrllibDocumentationTransport(
        cast(http_module.DocumentationResolver, _StaticResolver())
    )

    with pytest.raises(TimeoutError):
        await transport.get(
            _its_url(),
            timeout_seconds=1.0,
            max_bytes=4096,
        )

    connection = _TimeoutConnection.instances[-1]
    assert connection.closed
    assert fake_socket.timeouts
