from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent.discovery import DiscoveryRequest, DiscoverySourceKind
from integrations.local_runtime import LocalRuntimeSession
from integrations.onec_docs import OneCOfficialDocsProvider
from tests.golden.benchmark import BenchmarkError
from tests.golden.live_runner import (
    _attach_documentation,
    _create_output_root,
    _verification_targets,
)
from tools.onec_docs import (
    DocumentationResult,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
)


class FakeDocumentationProvider:
    def __init__(self, result: DocumentationResult) -> None:
        self.result = result
        self.queries: list[str] = []

    async def search(self, request: Any) -> DocumentationResult:
        self.queries.append(request.query)
        return self.result


def _snippet(text: str = "официальная документация") -> DocumentationSnippet:
    return DocumentationSnippet(
        title="Строковые функции",
        section="Проверка строки",
        text=text,
        canonical_locator="https://its.1c.ru/db/v8327doc/bookmark/dev/TI000000000",
        source=DocumentationSource.ITS,
        requested_version="8.3.27",
        resolved_version="8.3.27",
        retrieved_at="2026-08-16T08:00:00Z",
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


@pytest.mark.asyncio
async def test_documentation_attachment_uses_only_public_task_request() -> None:
    public_request = "Добавь функцию штатными средствами платформы 8.3.27."
    provider = FakeDocumentationProvider(
        DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            "8.3.27",
            (_snippet(),),
        )
    )
    session = SimpleNamespace(
        request=DiscoveryRequest(public_request, ("Добавь", "функцию"))
    )

    result = await _attach_documentation(
        cast(LocalRuntimeSession, session),
        cast(OneCOfficialDocsProvider, provider),
        {"request": public_request},
        "8.3.27",
    )

    assert result.status is DocumentationStatus.SUCCEEDED
    assert provider.queries == [public_request]
    assert len(session.request.external_context) == 1
    context = session.request.external_context[0]
    assert context.kind is DiscoverySourceKind.PLATFORM_HELP
    assert context.provenance.origin == "official-docs:its.1c.ru"
    assert context.provenance.revision == "1c-platform-8.3.27"
    assert context.text == "официальная документация"


def test_verification_targets_are_derived_from_public_mutation_scope() -> None:
    code = _verification_targets(
        {
            "task_id": "code",
            "mutation_scope": {"allowed": ["CommonModules/М/Ext/Module.bsl"]},
        }
    )
    form = _verification_targets(
        {
            "task_id": "form",
            "mutation_scope": {
                "allowed": ["Catalogs/GoldenItem/Forms/ItemForm/**"]
            },
        }
    )

    assert [item.reference for item in code] == ["CommonModule.М"]
    assert [item.reference for item in form] == ["Catalog.GoldenItem"]


def test_live_output_root_must_be_fresh_and_outside_repository(tmp_path: Path) -> None:
    output = _create_output_root(tmp_path / "product-alpha")
    assert output.is_dir()
    assert (output / "tasks").is_dir()

    with pytest.raises(BenchmarkError, match="must not already exist"):
        _create_output_root(output)
