from __future__ import annotations

import os

import pytest

from integrations.onec_docs import OneCOfficialDocsProvider
from tools.onec_docs import DocumentationReadRequest, DocumentationStatus


@pytest.mark.integration
@pytest.mark.docs_live
@pytest.mark.asyncio
async def test_public_its_8327_documentation_exact_version_smoke() -> None:
    if os.environ.get("RUN_ONEC_DOCS_LIVE") != "1":
        pytest.skip("set RUN_ONEC_DOCS_LIVE=1 for the explicit public documentation smoke")
    locator = "https://its.1c.ru/db/v8327doc/bookmark/dev/TI000001619"
    result = await OneCOfficialDocsProvider().read(DocumentationReadRequest(locator, "8.3.27"))
    assert result.status is DocumentationStatus.SUCCEEDED
    assert result.snippets[0].resolved_version == "8.3.27"
    assert result.snippets[0].source.value == "its.1c.ru"
    assert result.snippets[0].content_sha256
