from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from integrations.onec_docs.http import HttpResponse
from integrations.onec_standards import (
    SQLiteStandardsCache,
    StandardDocumentInput,
    StandardSectionInput,
)
from integrations.onec_standards.html_extract import parse_standards_page
from integrations.onec_standards.provider import OneCOfficialStandardsProvider
from tools.onec_standards import StandardsReadRequest, StandardsSearchRequest, StandardsStatus


class FakeTransport:
    def __init__(self, responses: dict[str, HttpResponse]) -> None:
        self.responses = responses

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        response = self.responses[url]
        assert timeout_seconds > 0
        assert len(response.body) <= max_bytes
        return response


def _response(url: str, body: str) -> HttpResponse:
    return HttpResponse(
        url=url,
        status=200,
        headers={"Content-Type": "text/html; charset=utf-8"},
        body=body.encode(),
    )


def _standard_page(standard_id: str, title: str, text: str) -> str:
    return f"""
    <html>
      <head><title>{title} :: Стандарты разработки</title></head>
      <body>
        <a id="{standard_id}"></a>
        <h1>{title}</h1>
        <h2>Требование</h2>
        <p>{text}</p>
      </body>
    </html>
    """


def _document() -> StandardDocumentInput:
    return StandardDocumentInput(
        canonical_locator="https://its.1c.ru/db/v8std/content/455",
        standard_id="std455",
        title="Серверные вызовы",
        applicability="",
        sections=(StandardSectionInput("Требование", "Код выполняется на сервере."),),
    )


def test_browse_visible_standard_id_does_not_become_current_page_identity() -> None:
    page = parse_standards_page(
        b"""
        <html>
          <head><title>v8std browse</title></head>
          <body>
            <a href="/db/v8std/content/455#std455">#std455</a>
          </body>
        </html>
        """
    )

    assert page.standard_id is None
    assert page.links == (("/db/v8std/content/455#std455", "#std455"),)


@pytest.mark.asyncio
async def test_manifest_validation_runs_off_event_loop_for_search_and_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    cache.replace_snapshot((_document(),), complete=True)
    provider = OneCOfficialStandardsProvider(cache, FakeTransport({}))
    event_loop_thread = threading.get_ident()
    manifest_threads: list[int] = []
    original_manifest = cache.manifest

    def observed_manifest() -> dict[str, str | int | bool]:
        manifest_threads.append(threading.get_ident())
        return original_manifest()

    monkeypatch.setattr(cache, "manifest", observed_manifest)

    search = await provider.search(StandardsSearchRequest("сервере"))
    assert search.status is StandardsStatus.SUCCEEDED
    read = await provider.read(StandardsReadRequest(search.snippets[0].evidence_id))

    assert read.status is StandardsStatus.SUCCEEDED
    assert len(manifest_threads) == 2
    assert all(thread_id != event_loop_thread for thread_id in manifest_threads)


@pytest.mark.asyncio
async def test_sync_normalizes_local_cache_write_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = "https://its.1c.ru/db/v8std"
    first = "https://its.1c.ru/db/v8std/content/455"
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    provider = OneCOfficialStandardsProvider(
        cache,
        FakeTransport(
            {
                root: _response(root, f'<a href="{first}">455</a>'),
                first: _response(first, _standard_page("std455", "Первый", "Текст.")),
            }
        ),
    )

    for error in (OSError("private disk path"), sqlite3.OperationalError("private sqlite path")):

        def fail_replace_snapshot(
            *_args: object,
            _error: Exception = error,
            **_kwargs: object,
        ) -> None:
            raise _error

        monkeypatch.setattr(cache, "replace_snapshot", fail_replace_snapshot)
        outcome = await provider.sync()

        assert outcome.status is StandardsStatus.PARTIAL_SYNC
        assert outcome.cache_replaced is False
        assert outcome.report is None
        assert outcome.documents_discovered == 1
        assert outcome.message == (
            "standards cache write failed at the local storage boundary; no snapshot was committed"
        )
        assert "private" not in outcome.message


@pytest.mark.asyncio
async def test_cache_rejects_forged_document_metadata(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    cache.replace_snapshot((_document(),), complete=True)
    cases = (
        ("standard_id", "std999", "std455"),
        ("title", "Подмененный заголовок", "Серверные вызовы"),
        ("applicability", "Подмененная область", ""),
    )

    for column, forged, original in cases:
        with closing(sqlite3.connect(cache.path)) as connection:
            connection.execute(f"UPDATE documents SET {column} = ?", (forged,))
            connection.commit()

        result = await cache.search(StandardsSearchRequest("сервере"))
        assert result.status is StandardsStatus.MALFORMED
        assert not result.snippets

        with closing(sqlite3.connect(cache.path)) as connection:
            connection.execute(f"UPDATE documents SET {column} = ?", (original,))
            connection.commit()

    restored = await cache.search(StandardsSearchRequest("сервере"))
    assert restored.status is StandardsStatus.SUCCEEDED
    assert restored.snippets
