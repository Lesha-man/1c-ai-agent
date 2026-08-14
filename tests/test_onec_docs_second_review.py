from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from time import monotonic
from typing import cast

import pytest

import integrations.onec_docs.http as http_module
from agent.discovery.context_assembly import assemble_context
from agent.discovery.docs_context import documentation_external_context
from agent.discovery.model import DiscoveryBudget
from integrations.onec_docs import (
    DocumentationHttpTransport,
    HttpResponse,
    OneCOfficialDocsProvider,
)
from integrations.onec_docs.html_extract import parse_page
from integrations.onec_docs.http import SubprocessDocumentationResolver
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
        del timeout_seconds, max_bytes
        self.calls.append(url)
        return self.responses[url]


def _response(
    url: str,
    body: str | bytes,
    *,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    payload = body if isinstance(body, bytes) else body.encode("utf-8")
    return HttpResponse(url, 200, headers or {}, payload)


def _its_url(suffix: str = "bookmark/dev/TI000000543") -> str:
    return f"https://its.1c.ru/db/v8327doc/{suffix}"


@pytest.mark.asyncio
async def test_provider_truncation_survives_discovery_external_context() -> None:
    text = "bounded official evidence"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    snippet = DocumentationSnippet(
        "Title",
        "Section",
        text,
        _its_url(),
        DocumentationSource.ITS,
        "8.3.27",
        "8.3.27",
        "2026-08-14T09:30:00Z",
        digest,
        truncated=True,
    )
    external = documentation_external_context(snippet, reason="official platform evidence")
    truncation: set[str] = set()

    assembled, _, _ = assemble_context(
        [],
        {},
        {},
        (external,),
        budget=DiscoveryBudget(),
        source_origin="workspace",
        source_revision="test",
        truncation=truncation,
    )

    assert external.truncated
    assert assembled[0].truncated
    assert "external-source-truncated" in truncation


@pytest.mark.asyncio
async def test_non_html_successful_response_is_rejected() -> None:
    url = _its_url()
    transport = FakeTransport(
        {
            url: _response(
                url,
                b"%PDF-1.7 binary payload",
                headers={"Content-Type": "application/pdf"},
            )
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest(url, "8.3.27"))

    assert result.status is DocumentationStatus.MALFORMED
    assert "not HTML" in result.message


@pytest.mark.asyncio
async def test_search_deduplicates_fragment_variants_by_fetch_identity() -> None:
    roots = tuple(f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5))
    hit = _its_url("bookmark/dev/TI000001900")
    transport = FakeTransport(
        {
            roots[0]: _response(
                roots[0],
                f'<a href="{hit}#first">configuration topic</a>'
                f'<a href="{hit}#second">configuration topic</a>',
            ),
            roots[1]: _response(roots[1], "<p>other</p>"),
            roots[2]: _response(roots[2], "<p>other</p>"),
            roots[3]: _response(roots[3], "<p>other</p>"),
            hit: _response(
                hit,
                "<title>1С:Предприятие 8.3.27. Документация</title>"
                "<h1>Configuration</h1><p>Unique content.</p>",
            ),
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(
        DocumentationSearchRequest(
            "configuration topic",
            "8.3.27",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
            budget=DocumentationBudget(result_limit=2),
        )
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    assert len(result.snippets) == 1
    assert transport.calls.count(hit) == 1


@pytest.mark.asyncio
async def test_query_and_fragment_are_redacted_from_public_provenance() -> None:
    fetch_url = _its_url() + "?session=secret-value"
    requested = fetch_url + "#section"
    transport = FakeTransport(
        {
            fetch_url: _response(
                fetch_url,
                "<title>1С:Предприятие 8.3.27. Документация</title>"
                "<h1>Configuration</h1><p>Official content.</p>",
            )
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.read(DocumentationReadRequest(requested, "8.3.27"))

    assert result.status is DocumentationStatus.SUCCEEDED
    snippet = result.snippets[0]
    assert "secret-value" not in snippet.canonical_locator
    assert "?" not in snippet.canonical_locator
    assert "#" not in snippet.canonical_locator
    external = documentation_external_context(snippet, reason="official platform evidence")
    assert "secret-value" not in external.provenance.path


@pytest.mark.asyncio
async def test_query_excerpt_prefers_body_match_over_title_match() -> None:
    roots = tuple(f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5))
    hit = _its_url("bookmark/dev/TI000001901")
    body = (
        "<title>needle :: 1С:Предприятие 8.3.27. Документация</title>"
        "<h1>Other topic</h1><p>"
        + ("padding " * 250)
        + "substantive body needle evidence</p>"
    )
    transport = FakeTransport(
        {
            roots[0]: _response(roots[0], f'<a href="{hit}">needle topic</a>'),
            roots[1]: _response(roots[1], "<p>other</p>"),
            roots[2]: _response(roots[2], "<p>other</p>"),
            roots[3]: _response(roots[3], "<p>other</p>"),
            hit: _response(hit, body),
        },
        [],
    )
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(
        DocumentationSearchRequest(
            "needle",
            "8.3.27",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
            budget=DocumentationBudget(result_limit=1, max_context_bytes=512),
        )
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    assert "substantive body needle evidence" in result.snippets[0].text


def test_html_break_element_preserves_text_separator() -> None:
    page = parse_page(b"<html><body><p>first<br>second</p></body></html>")
    assert page.text == "first second"


class _HangingProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        await asyncio.sleep(60)
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@pytest.mark.asyncio
async def test_dns_deadline_kills_owned_resolver_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _HangingProcess()

    async def fake_create_subprocess_exec(*args: object, **kwargs: object) -> _HangingProcess:
        del args, kwargs
        return process

    monkeypatch.setattr(http_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    with pytest.raises(TimeoutError, match="DNS resolution timed out"):
        await SubprocessDocumentationResolver().resolve(
            "its.1c.ru",
            443,
            monotonic() + 0.01,
        )

    assert process.killed
    assert process.returncode == -9
