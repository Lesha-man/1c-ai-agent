from __future__ import annotations

from pathlib import Path

import pytest

from integrations.onec_docs.http import HttpResponse
from integrations.onec_standards import SQLiteStandardsCache
from integrations.onec_standards.provider import OneCOfficialStandardsProvider
from tools.onec_standards import StandardsStatus, StandardsSyncBudget


class FailureTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse:
        del timeout_seconds, max_bytes
        self.calls.append(url)
        if url == "https://its.1c.ru/db/v8std":
            body = b"""
            <html><body>
              <a href="/db/v8std/content/455">one</a>
              <a href="/db/v8std/content/467">two</a>
            </body></html>
            """
            return HttpResponse(url, 200, {"Content-Type": "text/html"}, body)
        return HttpResponse(url, 500, {"Content-Type": "text/html"}, b"failure")


@pytest.mark.asyncio
async def test_failed_fetches_still_consume_hard_page_budget(tmp_path: Path) -> None:
    transport = FailureTransport()
    provider = OneCOfficialStandardsProvider(
        SQLiteStandardsCache(tmp_path / "v8std.sqlite"),
        transport,
    )

    outcome = await provider.sync(StandardsSyncBudget(max_pages=2))

    assert outcome.status is StandardsStatus.SOURCE_UNAVAILABLE
    assert outcome.pages_scanned == 2
    assert len(transport.calls) == 2
    assert not (tmp_path / "v8std.sqlite").exists()
