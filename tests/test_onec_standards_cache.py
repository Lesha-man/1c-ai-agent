from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from integrations.onec_standards import (
    SQLiteStandardsCache,
    StandardDocumentInput,
    StandardsCacheError,
    StandardSectionInput,
)
from tools.onec_standards import (
    StandardsBudget,
    StandardsReadRequest,
    StandardsSearchRequest,
    StandardsStatus,
)


def _document(
    standard_id: str,
    title: str,
    text: str,
    *,
    locator: str | None = None,
    applicability: str = "Управляемое приложение",
) -> StandardDocumentInput:
    number = standard_id.removeprefix("std")
    return StandardDocumentInput(
        canonical_locator=locator or f"https://its.1c.ru/db/content/v8std/src/i8100{number}.htm",
        standard_id=standard_id,
        title=title,
        applicability=applicability,
        sections=(StandardSectionInput("Основные требования", text),),
    )


def test_cache_search_and_read_are_bounded_and_revision_bound(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    report = cache.replace_snapshot(
        (
            _document(
                "std455",
                "Структура модуля",
                "Экспортные процедуры размещаются в разделе программного интерфейса.",
            ),
            _document(
                "std467",
                "Клиент-серверное взаимодействие",
                "Серверные вызовы следует проектировать с учетом клиент-серверной границы.",
            ),
        ),
        synced_at="2026-08-27T08:00:00+00:00",
        complete=True,
    )

    result = asyncio.run(cache.search(StandardsSearchRequest("клиент сервер")))
    assert result.status is StandardsStatus.SUCCEEDED
    assert result.corpus_revision == report.corpus_revision
    assert result.corpus_complete is True
    assert result.snippets[0].standard_id == "std467"
    evidence_id = result.snippets[0].evidence_id

    read = asyncio.run(cache.read(StandardsReadRequest(evidence_id)))
    assert read.status is StandardsStatus.SUCCEEDED
    assert read.snippets[0].evidence_id == evidence_id

    missing = asyncio.run(cache.read(StandardsReadRequest("v8std:unknown")))
    assert missing.status is StandardsStatus.NO_RESULT
    assert not missing.snippets


def test_context_budget_truncates_without_changing_full_chunk_hash(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    cache.replace_snapshot(
        (_document("std455", "Структура модуля", "модуль " * 500),),
        complete=True,
    )

    result = asyncio.run(
        cache.search(
            StandardsSearchRequest(
                "модуль",
                StandardsBudget(result_limit=1, max_context_bytes=512),
            )
        )
    )

    assert result.status is StandardsStatus.SUCCEEDED
    snippet = result.snippets[0]
    assert snippet.truncated is True
    assert len(snippet.text.encode("utf-8")) <= 512
    assert len(snippet.content_sha256) == 64


def test_snapshot_reports_incremental_add_change_remove(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    first = cache.replace_snapshot(
        (
            _document("std455", "Структура модуля", "Первая редакция."),
            _document("std456", "Тексты модулей", "Текст стандарта."),
        ),
        complete=True,
    )
    assert (first.added, first.changed, first.removed, first.unchanged) == (2, 0, 0, 0)
    assert first.previous_cache_valid is False

    second = cache.replace_snapshot(
        (
            _document("std455", "Структура модуля", "Вторая редакция."),
            _document("std467", "Клиент-сервер", "Новый стандарт."),
        ),
        complete=True,
    )
    assert (second.added, second.changed, second.removed, second.unchanged) == (1, 1, 1, 0)
    assert second.previous_cache_valid is True
    assert second.corpus_revision != first.corpus_revision

    relocated = cache.replace_snapshot(
        (
            _document(
                "std455",
                "Структура модуля",
                "Вторая редакция.",
                locator="https://its.1c.ru/db/v8std/content/455/hdoc",
            ),
            _document("std467", "Клиент-сервер", "Новый стандарт."),
        ),
        complete=True,
    )
    assert (relocated.added, relocated.changed, relocated.removed, relocated.unchanged) == (
        0,
        1,
        0,
        1,
    )
    assert relocated.corpus_revision != second.corpus_revision


def test_cache_rejects_non_official_document_provenance(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="canonical approved"):
        _document(
            "std455",
            "Структура модуля",
            "Текст.",
            locator="https://example.com/db/v8std/content/455",
        )


def test_duplicate_standard_identity_deduplicates_only_identical_content(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    first = _document(
        "std455",
        "Структура модуля",
        "Одинаковый текст.",
        locator="https://its.1c.ru/db/content/v8std/src/400/100/i8100455.htm",
    )
    alternate = _document(
        "std455",
        "Структура модуля",
        "Одинаковый текст.",
        locator="https://its.1c.ru/db/v8std/content/455/hdoc",
    )
    report = cache.replace_snapshot((first, alternate), complete=True)
    assert report.documents == 1

    conflicting = _document(
        "std455",
        "Структура модуля",
        "Противоречащая редакция.",
        locator=alternate.canonical_locator,
    )
    with pytest.raises(StandardsCacheError, match="conflicting content"):
        cache.replace_snapshot((first, conflicting), complete=True)


def test_failed_atomic_refresh_preserves_last_good_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")
    cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Стабильный текст."),),
        complete=True,
    )
    before = cache.manifest()

    def fail_populate(*args: object, **kwargs: object) -> int:
        del args, kwargs
        raise RuntimeError("simulated interrupted refresh")

    monkeypatch.setattr(SQLiteStandardsCache, "_populate", fail_populate)
    with pytest.raises(RuntimeError, match="interrupted refresh"):
        cache.replace_snapshot(
            (_document("std455", "Структура модуля", "Новая редакция."),),
            complete=True,
        )

    assert cache.manifest() == before
    result = asyncio.run(cache.search(StandardsSearchRequest("стабильный")))
    assert result.status is StandardsStatus.SUCCEEDED


def test_corrupt_cache_reports_malformed_and_can_be_rebuilt(tmp_path: Path) -> None:
    path = tmp_path / "v8std.sqlite"
    path.write_bytes(b"not sqlite")
    cache = SQLiteStandardsCache(path)

    malformed = asyncio.run(cache.search(StandardsSearchRequest("модуль")))
    assert malformed.status is StandardsStatus.MALFORMED

    report = cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Исправленный индекс."),),
        complete=False,
    )
    assert report.previous_cache_valid is False
    assert report.complete is False
    assert cache.manifest()["complete"] is False


def test_invalid_manifest_reports_malformed_and_can_be_rebuilt(tmp_path: Path) -> None:
    path = tmp_path / "v8std.sqlite"
    cache = SQLiteStandardsCache(path)
    cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Исходный индекс."),),
        complete=True,
    )
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE metadata SET value = '2' WHERE key = 'complete'")
        connection.commit()

    malformed = asyncio.run(cache.search(StandardsSearchRequest("модуль")))
    assert malformed.status is StandardsStatus.MALFORMED

    report = cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Перестроенный индекс."),),
        complete=True,
    )
    assert report.previous_cache_valid is False
    assert cache.manifest()["complete"] is True


def test_manifest_detects_table_drift_and_search_rejects_malformed_rows(tmp_path: Path) -> None:
    path = tmp_path / "v8std.sqlite"
    cache = SQLiteStandardsCache(path)
    cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Исходный индекс."),),
        complete=True,
    )
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE chunks SET content_sha256 = 'invalid'")
        connection.commit()

    malformed = asyncio.run(cache.search(StandardsSearchRequest("исходный")))
    assert malformed.status is StandardsStatus.MALFORMED

    with closing(sqlite3.connect(path)) as connection:
        connection.execute("DELETE FROM chunks")
        connection.commit()
    with pytest.raises(StandardsCacheError, match="manifest is invalid"):
        cache.manifest()


def test_read_rejects_chunk_text_with_stale_content_hash(tmp_path: Path) -> None:
    path = tmp_path / "v8std.sqlite"
    cache = SQLiteStandardsCache(path)
    cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Исходный индекс."),),
        complete=True,
    )
    original = asyncio.run(cache.search(StandardsSearchRequest("исходный")))
    evidence_id = original.snippets[0].evidence_id
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE chunks SET text = 'Подмененный текст.'")
        connection.commit()

    malformed = asyncio.run(cache.read(StandardsReadRequest(evidence_id)))

    assert malformed.status is StandardsStatus.MALFORMED
    assert not malformed.snippets


def test_read_rejects_forged_evidence_identity(tmp_path: Path) -> None:
    path = tmp_path / "v8std.sqlite"
    cache = SQLiteStandardsCache(path)
    cache.replace_snapshot(
        (_document("std455", "Структура модуля", "Исходный индекс."),),
        complete=True,
    )
    forged = "v8std:" + "0" * 64
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE chunks SET evidence_id = ?", (forged,))
        connection.commit()

    malformed = asyncio.run(cache.read(StandardsReadRequest(forged)))

    assert malformed.status is StandardsStatus.MALFORMED
    assert not malformed.snippets


def test_snapshot_rejects_timestamp_without_timezone(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "v8std.sqlite")

    with pytest.raises(StandardsCacheError, match="timezone-aware"):
        cache.replace_snapshot(
            (_document("std455", "Структура модуля", "Текст стандарта."),),
            synced_at="2026-08-27T08:00:00",
            complete=True,
        )


def test_missing_cache_requires_explicit_sync(tmp_path: Path) -> None:
    cache = SQLiteStandardsCache(tmp_path / "missing.sqlite")
    result = asyncio.run(cache.search(StandardsSearchRequest("модуль")))
    assert result.status is StandardsStatus.CACHE_MISSING
    assert "explicit sync" in result.message
