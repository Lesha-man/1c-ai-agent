from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from integrations.onec_docs.http import HttpResponse
from integrations.onec_standards import (
    SQLiteStandardsCache,
    StandardDocumentInput,
    StandardSectionInput,
)
from integrations.onec_standards.provider import (
    OneCOfficialStandardsProvider,
    StandardsFreshnessPolicy,
)
from tools.onec_standards import (
    StandardsSearchRequest,
    StandardsStatus,
    StandardsSyncBudget,
)


class FakeTransport:
    def __init__(self, responses: dict[str, HttpResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        self.calls.append(url)
        response = self.responses[url]
        if len(response.body) > max_bytes:
            raise ValueError("fake response exceeded max_bytes")
        assert timeout_seconds > 0
        return response


def _response(url: str, body: str, status: int = 200, **headers: str) -> HttpResponse:
    merged = {"Content-Type": "text/html; charset=utf-8", **headers}
    return HttpResponse(url=url, status=status, headers=merged, body=body.encode("utf-8"))


def _standard_page(standard_id: str, title: str, text: str) -> str:
    return f"""
    <html>
      <head><title>{title} :: Стандарты разработки</title></head>
      <body>
        <a id="{standard_id}"></a>
        <h1>{title}</h1>
        <p>Область применения: управляемое приложение</p>
        <h2>Требование</h2>
        <p>{text}</p>
      </body>
    </html>
    """


def _root(*links: str) -> str:
    anchors = "".join(f'<a href="{link}">{index}</a>' for index, link in enumerate(links))
    return f"<html><head><title>v8std</title></head><body>{anchors}</body></html>"


@pytest.mark.asyncio
async def test_complete_sync_builds_searchable_offline_snapshot(tmp_path: Path) -> None:
    root = "https://its.1c.ru/db/v8std"
    first = "https://its.1c.ru/db/v8std/content/455"
    second = "https://its.1c.ru/db/content/v8std/src/467"
    transport = FakeTransport(
        {
            root: _response(root, _root(first, second)),
            first: _response(
                first,
                _standard_page("std455", "Серверные вызовы", "Код выполняется на сервере."),
            ),
            second: _response(
                second,
                _standard_page("std467", "Запросы", "Запрос должен быть ограничен."),
            ),
        }
    )
    provider = OneCOfficialStandardsProvider(
        SQLiteStandardsCache(tmp_path / "v8std.sqlite"),
        transport,
    )

    outcome = await provider.sync()

    assert outcome.status is StandardsStatus.SUCCEEDED
    assert outcome.cache_replaced is True
    assert outcome.report is not None and outcome.report.complete is True
    assert outcome.report.documents == 2
    result = await provider.search(StandardsSearchRequest("серверные вызовы"))
    assert result.status is StandardsStatus.SUCCEEDED
    assert result.snippets[0].standard_id == "std455"
    assert result.snippets[0].canonical_locator == first
    assert result.snippets[0].applicability == "управляемое приложение"
    assert "Стандарты разработки" not in result.snippets[0].text


@pytest.mark.asyncio
async def test_budget_limited_first_sync_commits_explicit_partial_snapshot(tmp_path: Path) -> None:
    root = "https://its.1c.ru/db/v8std"
    first = "https://its.1c.ru/db/v8std/content/455"
    second = "https://its.1c.ru/db/v8std/content/467"
    transport = FakeTransport(
        {
            root: _response(root, _root(first, second)),
            first: _response(first, _standard_page("std455", "Первый", "Первое требование.")),
            second: _response(second, _standard_page("std467", "Второй", "Второе требование.")),
        }
    )
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    provider = OneCOfficialStandardsProvider(cache, transport)

    outcome = await provider.sync(StandardsSyncBudget(max_pages=2))

    assert outcome.status is StandardsStatus.PARTIAL_SYNC
    assert outcome.cache_replaced is True
    assert outcome.report is not None and outcome.report.complete is False
    assert outcome.report.documents == 1
    assert cache.manifest()["complete"] is False


@pytest.mark.asyncio
async def test_partial_refresh_preserves_previous_valid_snapshot(tmp_path: Path) -> None:
    root = "https://its.1c.ru/db/v8std"
    first = "https://its.1c.ru/db/v8std/content/455"
    second = "https://its.1c.ru/db/v8std/content/467"
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    initial = OneCOfficialStandardsProvider(
        cache,
        FakeTransport(
            {
                root: _response(root, _root(first)),
                first: _response(first, _standard_page("std455", "Первый", "Стабильный текст.")),
            }
        ),
    )
    assert (await initial.sync()).status is StandardsStatus.SUCCEEDED
    before = cache.manifest()

    refresh = OneCOfficialStandardsProvider(
        cache,
        FakeTransport(
            {
                root: _response(root, _root(first, second)),
                first: _response(first, _standard_page("std455", "Первый", "Измененный текст.")),
                second: _response(second, _standard_page("std467", "Второй", "Новый текст.")),
            }
        ),
    )
    outcome = await refresh.sync(StandardsSyncBudget(max_pages=2))

    assert outcome.status is StandardsStatus.PARTIAL_SYNC
    assert outcome.cache_replaced is False
    assert outcome.report is None
    assert cache.manifest() == before


@pytest.mark.asyncio
async def test_authentication_redirect_fails_without_caching_login_page(tmp_path: Path) -> None:
    root = "https://its.1c.ru/db/v8std"
    transport = FakeTransport(
        {
            root: _response(
                root,
                "redirect",
                status=302,
                Location="https://login.1c.ru/login",
            )
        }
    )
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    provider = OneCOfficialStandardsProvider(cache, transport)

    outcome = await provider.sync()

    assert outcome.status is StandardsStatus.ACCESS_REQUIRED
    assert outcome.cache_replaced is False
    assert not cache.path.exists()


@pytest.mark.asyncio
async def test_stale_cache_requires_or_uses_explicit_policy(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    cache.replace_snapshot(
        (
            StandardDocumentInput(
                canonical_locator="https://its.1c.ru/db/v8std/content/455",
                standard_id="std455",
                title="Серверные вызовы",
                applicability="",
                sections=(StandardSectionInput("Требование", "Код выполняется на сервере."),),
            ),
        ),
        synced_at=(datetime.now(UTC) - timedelta(days=60)).isoformat(),
        complete=True,
    )

    strict = OneCOfficialStandardsProvider(
        cache,
        FakeTransport({}),
        freshness=StandardsFreshnessPolicy(max_age_seconds=24 * 60 * 60, allow_stale=False),
    )
    strict_result = await strict.search(StandardsSearchRequest("серверные"))
    assert strict_result.status is StandardsStatus.CACHE_STALE

    permissive = OneCOfficialStandardsProvider(
        cache,
        FakeTransport({}),
        freshness=StandardsFreshnessPolicy(max_age_seconds=24 * 60 * 60, allow_stale=True),
    )
    permissive_result = await permissive.search(StandardsSearchRequest("серверные"))
    assert permissive_result.status is StandardsStatus.SUCCEEDED
    assert "stale" in permissive_result.message
