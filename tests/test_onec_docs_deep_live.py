from __future__ import annotations

import os

import pytest

from integrations.onec_docs import OneCOfficialDocsProvider
from tools.onec_docs import (
    DocumentationBudget,
    DocumentationSearchRequest,
    DocumentationSource,
    DocumentationSourcePolicy,
    DocumentationStatus,
)


@pytest.mark.integration
@pytest.mark.docs_live
@pytest.mark.asyncio
async def test_public_its_8327_deep_search_smoke() -> None:
    if os.environ.get("RUN_ONEC_DOCS_LIVE") != "1":
        pytest.skip("set RUN_ONEC_DOCS_LIVE=1 for the explicit public documentation smoke")

    result = await OneCOfficialDocsProvider().search(
        DocumentationSearchRequest(
            "Безопасный режим работы",
            "8.3.27",
            source_policy=DocumentationSourcePolicy((DocumentationSource.ITS,)),
            budget=DocumentationBudget(
                result_limit=1,
                max_context_bytes=4096,
                timeout_seconds=10.0,
                max_concurrency=4,
            ),
        )
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    snippet = result.snippets[0]
    assert snippet.requested_version == "8.3.27"
    assert snippet.resolved_version == "8.3.27"
    assert snippet.source is DocumentationSource.ITS
    assert "безопасн" in snippet.text.casefold()
    assert snippet.content_sha256
