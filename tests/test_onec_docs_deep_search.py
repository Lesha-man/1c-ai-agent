from __future__ import annotations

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


def _roots() -> tuple[str, ...]:
    return tuple(
        f"https://its.1c.ru/db/v8327doc/browse/13/-1/{index}" for index in range(1, 5)
    )


def _its(suffix: str) -> str:
    return f"https://its.1c.ru/db/v8327doc/{suffix}"


def _base_responses(root_body: str) -> dict[str, HttpResponse]:
    roots = _roots()
    return {
        roots[0]: _response(roots[0], root_body),
        roots[1]: _response(roots[1], "<p>administrator</p>"),
        roots[2]: _response(roots[2], "<p>client server</p>"),
        roots[3]: _response(roots[3], "<p>user</p>"),
    }


def _request(query: str, *, result_limit: int = 1) -> DocumentationSearchRequest:
    return DocumentationSearchRequest(
        query,
        "8.3.27",
        source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
        budget=DocumentationBudget(result_limit=result_limit, max_context_bytes=2048),
    )


@pytest.mark.asyncio
async def test_deep_search_finds_hit_below_two_unmatched_navigation_levels() -> None:
    chapter = _its("content/53/hdoc")
    section = _its("content/53/2/hdoc")
    hit = _its("bookmark/dev/TI000009001")
    responses = _base_responses(f'<a href="{chapter}">Глава 8. Работа с запросами</a>')
    responses.update(
        {
            chapter: _response(
                chapter,
                '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>'
                f'<a href="{section}">Регистры сведений</a>',
            ),
            section: _response(
                section,
                '<title>Регистры сведений :: 1С:Предприятие 8.3.27. Документация</title>'
                f'<a href="{hit}">СрезПоследних виртуальная таблица</a>',
            ),
            hit: _response(
                hit,
                '<title>1С:Предприятие 8.3.27. Документация</title>'
                "<h1>СрезПоследних</h1>"
                "<p>Виртуальная таблица возвращает последние записи регистра.</p>",
            ),
        }
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("СрезПоследних виртуальная таблица"))

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].canonical_locator == hit
    assert result.snippets[0].requested_version == "8.3.27"
    assert result.snippets[0].resolved_version == "8.3.27"
    assert result.snippets[0].source is DocumentationSource.ITS
    assert transport.calls.count(chapter) == 1
    assert transport.calls.count(section) == 1
    assert transport.calls.count(hit) == 1


@pytest.mark.asyncio
async def test_partial_parent_match_still_traverses_for_more_specific_topic() -> None:
    chapter = _its("content/30/hdoc")
    hit = _its("bookmark/dev/TI000009006")
    responses = _base_responses(f'<a href="{chapter}">Расширение конфигурации</a>')
    responses.update(
        {
            chapter: _response(
                chapter,
                '<title>Расширение конфигурации :: 1С:Предприятие 8.3.27. Документация</title>'
                f'<a href="{hit}">Расширение безопасный режим</a>',
            ),
            hit: _response(
                hit,
                '<title>1С:Предприятие 8.3.27. Документация</title>'
                "<h1>Безопасный режим расширения</h1>"
                "<p>Официальные правила безопасного режима расширения.</p>",
            ),
        }
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("расширение безопасный режим"))

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].canonical_locator == hit
    assert transport.calls.count(chapter) == 1
    assert transport.calls.count(hit) == 1


@pytest.mark.asyncio
async def test_deep_search_depth_budget_can_truthfully_stop_before_hit() -> None:
    chapter = _its("content/53/hdoc")
    section = _its("content/53/2/hdoc")
    responses = _base_responses(f'<a href="{chapter}">Глава 8. Работа с запросами</a>')
    responses.update(
        {
            chapter: _response(
                chapter,
                '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>'
                f'<a href="{section}">Регистры сведений</a>',
            ),
        }
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(
        cast(DocumentationHttpTransport, transport),
        navigation_depth=1,
    )

    result = await provider.search(_request("СрезПоследних виртуальная таблица"))

    assert result.status is DocumentationStatus.NO_RESULT
    assert section not in transport.calls


@pytest.mark.asyncio
async def test_deep_search_page_budget_is_hard_and_deterministic() -> None:
    first = _its("content/10/hdoc")
    second = _its("content/53/hdoc")
    hit = _its("bookmark/dev/TI000009002")
    responses = _base_responses(
        f'<a href="{first}">Первый раздел</a>'
        f'<a href="{second}">Работа с запросами</a>'
    )
    responses.update(
        {
            first: _response(
                first,
                '<title>Первый раздел :: 1С:Предприятие 8.3.27. Документация</title>',
            ),
            second: _response(
                second,
                '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>'
                f'<a href="{hit}">СрезПоследних</a>',
            ),
            hit: _response(
                hit,
                '<title>1С:Предприятие 8.3.27. Документация</title>'
                "<h1>СрезПоследних</h1><p>Official evidence.</p>",
            ),
        }
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(
        cast(DocumentationHttpTransport, transport),
        navigation_pages=1,
    )

    result = await provider.search(_request("СрезПоследних"))

    assert result.status is DocumentationStatus.NO_RESULT
    assert transport.calls.count(first) == 1
    assert second not in transport.calls
    assert hit not in transport.calls


@pytest.mark.asyncio
async def test_deep_search_deduplicates_cycles_and_never_refetches_roots() -> None:
    chapter = _its("content/53/hdoc")
    roots = _roots()
    responses = _base_responses(f'<a href="{chapter}">Работа с запросами</a>')
    responses[chapter] = _response(
        chapter,
        '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>'
        f'<a href="{roots[0]}">Назад к содержанию</a>'
        f'<a href="{chapter}">Этот же раздел</a>',
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("несуществующая семантика"))

    assert result.status is DocumentationStatus.NO_RESULT
    assert transport.calls.count(chapter) == 1
    assert all(transport.calls.count(root) == 1 for root in roots)


@pytest.mark.asyncio
async def test_deep_search_never_fetches_wrong_version_or_unofficial_nested_links() -> None:
    chapter = _its("content/53/hdoc")
    wrong = "https://its.1c.ru/db/v8326doc/bookmark/dev/TI000009003"
    unofficial = "https://example.com/1c/deep-topic"
    responses = _base_responses(f'<a href="{chapter}">Работа с запросами</a>')
    responses[chapter] = _response(
        chapter,
        '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>'
        f'<a href="{wrong}">СрезПоследних</a>'
        f'<a href="{unofficial}">СрезПоследних</a>',
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("СрезПоследних"))

    assert result.status is DocumentationStatus.NO_RESULT
    assert wrong not in transport.calls
    assert unofficial not in transport.calls


@pytest.mark.asyncio
async def test_deep_matched_candidate_auth_redirect_is_reported_without_following() -> None:
    chapter = _its("content/53/hdoc")
    hit = _its("bookmark/dev/TI000009004")
    login = "https://login.1c.ru/login?return=https%3A%2F%2Fits.1c.ru"
    responses = _base_responses(f'<a href="{chapter}">Работа с запросами</a>')
    responses.update(
        {
            chapter: _response(
                chapter,
                '<title>Работа с запросами :: 1С:Предприятие 8.3.27. Документация</title>'
                f'<a href="{hit}">СрезПоследних</a>',
            ),
            hit: _response(hit, "", status=302, headers={"Location": login}),
        }
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("СрезПоследних"))

    assert result.status is DocumentationStatus.ACCESS_REQUIRED
    assert transport.calls[-1] == hit
    assert login not in transport.calls


@pytest.mark.asyncio
async def test_navigation_link_fanout_respects_explicit_bound() -> None:
    ignored_hit = _its("bookmark/dev/TI000009005")
    responses = _base_responses(
        '<a href="/db/v8327doc/content/1/hdoc">one</a>'
        '<a href="/db/v8327doc/content/2/hdoc">two</a>'
        f'<a href="{ignored_hit}">СрезПоследних</a>'
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(
        cast(DocumentationHttpTransport, transport),
        navigation_depth=0,
        navigation_links_per_page=2,
    )

    result = await provider.search(_request("СрезПоследних"))

    assert result.status is DocumentationStatus.NO_RESULT
    assert ignored_hit not in transport.calls


@pytest.mark.asyncio
async def test_deep_page_heading_can_become_candidate_without_matching_incoming_label() -> None:
    chapter = _its("content/53/hdoc")
    responses = _base_responses(f'<a href="{chapter}">Работа с запросами</a>')
    responses[chapter] = _response(
        chapter,
        '<title>1С:Предприятие 8.3.27. Документация</title>'
        "<h1>СрезПоследних виртуальная таблица</h1>"
        "<p>Семантика параметров виртуальной таблицы.</p>",
    )
    transport = FakeTransport(responses, [])
    provider = OneCOfficialDocsProvider(cast(DocumentationHttpTransport, transport))

    result = await provider.search(_request("СрезПоследних виртуальная таблица"))

    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].canonical_locator == chapter
    assert transport.calls.count(chapter) == 2
