from __future__ import annotations

from dataclasses import replace

import pytest

from tools.onec_standards import (
    STANDARDS_CORPUS,
    StandardsBudget,
    StandardSnippet,
    StandardsReadRequest,
    StandardsResult,
    StandardsSearchRequest,
    StandardsSource,
    StandardsStatus,
    StandardsSyncBudget,
)

_DIGEST = "a" * 64
_REVISION = "b" * 64


def _snippet(**overrides: object) -> StandardSnippet:
    values: dict[str, object] = {
        "evidence_id": "v8std:std455:0",
        "standard_id": "std455",
        "title": "Структура модуля",
        "section": "1. Общие требования",
        "applicability": "Управляемое приложение.",
        "text": "Разделы модуля должны следовать установленному порядку.",
        "canonical_locator": "https://its.1c.ru/db/content/v8std/src/400/100/i8100455.htm",
        "source": StandardsSource.ITS,
        "synced_at": "2026-08-27T08:00:00+00:00",
        "content_sha256": _DIGEST,
        "corpus_revision": _REVISION,
        "chunk_index": 0,
    }
    values.update(overrides)
    return StandardSnippet(**values)  # type: ignore[arg-type]


def test_standard_snippet_is_not_platform_version_bound() -> None:
    snippet = _snippet()

    assert snippet.corpus == STANDARDS_CORPUS
    assert snippet.standard_id == "std455"
    assert snippet.corpus_revision == _REVISION
    assert not hasattr(snippet, "requested_version")
    assert not hasattr(snippet, "resolved_version")


def test_standard_id_is_normalized_and_validated() -> None:
    assert _snippet(standard_id="STD455").standard_id == "std455"

    with pytest.raises(ValueError, match="stdNNN"):
        _snippet(standard_id="section-455")


def test_standard_snippet_requires_sha256_provenance() -> None:
    with pytest.raises(ValueError, match="content_sha256"):
        _snippet(content_sha256="not-a-digest")
    with pytest.raises(ValueError, match="corpus_revision"):
        _snippet(corpus_revision="not-a-revision")


def test_search_and_read_requests_are_bounded() -> None:
    request = StandardsSearchRequest(" клиент сервер ")
    assert request.query == "клиент сервер"

    with pytest.raises(ValueError, match="query"):
        StandardsSearchRequest("")
    with pytest.raises(ValueError, match="exactly one"):
        StandardsReadRequest("v8std:std455:0", StandardsBudget(result_limit=2))
    with pytest.raises(ValueError, match="context budget"):
        StandardsBudget(max_context_bytes=128)


def test_sync_budget_is_explicitly_bounded() -> None:
    budget = StandardsSyncBudget()
    assert budget.max_pages == 4096
    assert budget.max_concurrency == 4

    with pytest.raises(ValueError, match="page budget"):
        StandardsSyncBudget(max_pages=20_001)
    with pytest.raises(ValueError, match="timeout"):
        StandardsSyncBudget(timeout_seconds=0)
    with pytest.raises(ValueError, match="depth"):
        StandardsSyncBudget(max_depth=65)


def test_success_result_binds_one_corpus_revision() -> None:
    first = _snippet()
    second = replace(first, evidence_id="v8std:std456:0", standard_id="std456")
    result = StandardsResult(
        StandardsStatus.SUCCEEDED,
        (first, second),
        corpus_complete=True,
    )

    assert result.corpus_revision == _REVISION
    assert result.corpus_complete is True

    with pytest.raises(ValueError, match="mixes corpus revisions"):
        StandardsResult(
            StandardsStatus.SUCCEEDED,
            (first, replace(second, corpus_revision="c" * 64)),
        )


def test_failed_result_cannot_smuggle_snippets() -> None:
    with pytest.raises(ValueError, match="failed standards result"):
        StandardsResult(StandardsStatus.ACCESS_REQUIRED, (_snippet(),))
