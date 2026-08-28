from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from tools.onec_standards import (
    STANDARDS_SCHEMA_VERSION,
    StandardSnippet,
    StandardsReadRequest,
    StandardsResult,
    StandardsSearchRequest,
    StandardsSource,
    StandardsStatus,
)

from .source import public_locator

_CACHE_SCHEMA_VERSION = 3
_DEFAULT_CHUNK_BYTES = 32 * 1024
_FTS_TERMS = re.compile(r"[^\W_]+", re.UNICODE)


class StandardsCacheError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class StandardSectionInput:
    heading: str
    text: str

    def __post_init__(self) -> None:
        heading = self.heading.strip()
        text = self.text.strip()
        if not heading or not text:
            raise ValueError("standard section requires a heading and text")
        object.__setattr__(self, "heading", heading)
        object.__setattr__(self, "text", text)


@dataclass(frozen=True, slots=True)
class StandardDocumentInput:
    canonical_locator: str
    standard_id: str | None
    title: str
    applicability: str
    sections: tuple[StandardSectionInput, ...]

    def __post_init__(self) -> None:
        locator = self.canonical_locator.strip()
        title = self.title.strip()
        applicability = self.applicability.strip()
        standard_id = self.standard_id.strip().lower() if self.standard_id is not None else None
        if not locator or not title or not self.sections:
            raise ValueError("standard document requires locator, title and sections")
        if public_locator(locator) != locator:
            raise ValueError("standard document locator must be canonical approved v8std HTTPS")
        if standard_id is not None and (
            not standard_id.startswith("std") or not standard_id[3:].isdigit()
        ):
            raise ValueError("standard document id must use normalized stdNNN form")
        object.__setattr__(self, "canonical_locator", locator)
        object.__setattr__(self, "standard_id", standard_id)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "applicability", applicability)


@dataclass(frozen=True, slots=True)
class StandardsSyncReport:
    corpus_revision: str
    synced_at: str
    complete: bool
    documents: int
    chunks: int
    added: int
    changed: int
    removed: int
    unchanged: int
    previous_cache_valid: bool


class SQLiteStandardsCache:
    """Atomic local v8std snapshot with deterministic FTS5 retrieval."""

    def __init__(self, path: Path, *, chunk_bytes: int = _DEFAULT_CHUNK_BYTES) -> None:
        cache_path = Path(os.path.abspath(path))
        if cache_path == Path(cache_path.anchor):
            raise ValueError("standards cache path cannot be a filesystem root")
        if not 1024 <= chunk_bytes <= 256 * 1024:
            raise ValueError("standards chunk byte budget is outside the supported range")
        self.path = cache_path
        self._chunk_bytes = chunk_bytes

    def replace_snapshot(
        self,
        documents: tuple[StandardDocumentInput, ...],
        *,
        synced_at: str | None = None,
        complete: bool,
    ) -> StandardsSyncReport:
        if not documents:
            raise ValueError("standards snapshot must contain at least one document")
        timestamp = _normalize_timestamp(synced_at or datetime.now(UTC).isoformat())
        normalized = _normalize_documents(documents)
        current, previous_valid = self._existing_fingerprints()
        next_fingerprints = {
            key: _document_fingerprint(
                key,
                item.standard_id,
                item.title,
                item.applicability,
                item.content_sha256,
                item.canonical_locator,
            )
            for key, item in normalized.items()
        }
        added = len(next_fingerprints.keys() - current.keys())
        removed = len(current.keys() - next_fingerprints.keys())
        common = next_fingerprints.keys() & current.keys()
        changed = sum(current[key] != next_fingerprints[key] for key in common)
        unchanged = len(common) - changed
        revision = _corpus_revision(next_fingerprints, complete)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(temporary)
            _create_schema(connection)
            chunk_count = self._populate(
                connection,
                normalized,
                synced_at=timestamp,
                corpus_revision=revision,
                complete=complete,
            )
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.close()
            connection = None
            os.replace(temporary, self.path)
        except BaseException:
            if connection is not None:
                connection.close()
            temporary.unlink(missing_ok=True)
            raise

        return StandardsSyncReport(
            corpus_revision=revision,
            synced_at=timestamp,
            complete=complete,
            documents=len(normalized),
            chunks=chunk_count,
            added=added,
            changed=changed,
            removed=removed,
            unchanged=unchanged,
            previous_cache_valid=previous_valid,
        )

    async def search(self, request: StandardsSearchRequest) -> StandardsResult:
        return await asyncio.to_thread(self._search_sync, request)

    async def read(self, request: StandardsReadRequest) -> StandardsResult:
        return await asyncio.to_thread(self._read_sync, request)

    def manifest(self) -> dict[str, str | int | bool]:
        if not self.path.is_file():
            raise StandardsCacheError("standards cache is missing")
        try:
            with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as connection:
                values = dict(connection.execute("SELECT key, value FROM metadata"))
                _validate_snapshot(connection, values)
                return {
                    "schema_version": int(values["schema_version"]),
                    "contract_schema_version": int(values["contract_schema_version"]),
                    "corpus_revision": values["corpus_revision"],
                    "synced_at": values["synced_at"],
                    "complete": values["complete"] == "1",
                    "documents": int(values["documents"]),
                    "chunks": int(values["chunks"]),
                }
        except (sqlite3.Error, KeyError, ValueError, StandardsCacheError) as exc:
            raise StandardsCacheError("standards cache manifest is invalid") from exc

    def _populate(
        self,
        connection: sqlite3.Connection,
        documents: dict[str, _NormalizedDocument],
        *,
        synced_at: str,
        corpus_revision: str,
        complete: bool,
    ) -> int:
        chunks = 0
        for key in sorted(documents):
            document = documents[key]
            connection.execute(
                """
                INSERT INTO documents(
                    document_key, standard_id, title, applicability, canonical_locator,
                    content_sha256
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    document.standard_id,
                    document.title,
                    document.applicability,
                    document.canonical_locator,
                    document.content_sha256,
                ),
            )
            chunk_index = 0
            for section in document.sections:
                for piece in _chunk_text(section.text, self._chunk_bytes):
                    chunk_hash = hashlib.sha256(piece.encode("utf-8")).hexdigest()
                    evidence_id = _evidence_id(key, section.heading, chunk_index, chunk_hash)
                    connection.execute(
                        """
                        INSERT INTO chunks(
                            evidence_id, document_key, chunk_index, section, text,
                            content_sha256
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (evidence_id, key, chunk_index, section.heading, piece, chunk_hash),
                    )
                    connection.execute(
                        """
                        INSERT INTO chunks_fts(
                            evidence_id, standard_id, title, section, applicability, text
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            evidence_id,
                            document.standard_id or "",
                            document.title,
                            section.heading,
                            document.applicability,
                            piece,
                        ),
                    )
                    chunks += 1
                    chunk_index += 1
        metadata = {
            "schema_version": str(_CACHE_SCHEMA_VERSION),
            "contract_schema_version": str(STANDARDS_SCHEMA_VERSION),
            "corpus_revision": corpus_revision,
            "synced_at": synced_at,
            "complete": "1" if complete else "0",
            "documents": str(len(documents)),
            "chunks": str(chunks),
        }
        connection.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            sorted(metadata.items()),
        )
        return chunks

    def _search_sync(self, request: StandardsSearchRequest) -> StandardsResult:
        opened = self._open_readonly()
        if isinstance(opened, StandardsResult):
            return opened
        connection, metadata = opened
        try:
            expression = _fts_expression(request.query)
            if not expression:
                return _result_failure(
                    StandardsStatus.NO_RESULT,
                    metadata,
                    "standards query contained no searchable terms",
                )
            rows = connection.execute(
                """
                SELECT
                    chunks.evidence_id,
                    documents.standard_id,
                    documents.title,
                    chunks.section,
                    documents.applicability,
                    chunks.text,
                    documents.canonical_locator,
                    chunks.content_sha256,
                    chunks.chunk_index
                FROM chunks_fts
                JOIN chunks ON chunks.evidence_id = chunks_fts.evidence_id
                JOIN documents ON documents.document_key = chunks.document_key
                WHERE chunks_fts MATCH ?
                ORDER BY bm25(chunks_fts, 0.0, 8.0, 6.0, 5.0, 4.0, 1.0), chunks.evidence_id
                LIMIT ?
                """,
                (expression, request.budget.result_limit),
            ).fetchall()
            if not rows:
                return _result_failure(
                    StandardsStatus.NO_RESULT,
                    metadata,
                    "standards cache contained no bounded query match",
                )
            snippets = _rows_to_snippets(rows, metadata, request.budget.max_context_bytes)
            if not snippets:
                return _result_failure(
                    StandardsStatus.NO_RESULT,
                    metadata,
                    "standards context budget admitted no result",
                )
            return StandardsResult(
                StandardsStatus.SUCCEEDED,
                tuple(snippets),
                corpus_revision=metadata["corpus_revision"],
                corpus_complete=metadata["complete"] == "1",
            )
        except (sqlite3.Error, ValueError):
            return StandardsResult(
                StandardsStatus.MALFORMED,
                message="standards cache query failed",
            )
        finally:
            connection.close()

    def _read_sync(self, request: StandardsReadRequest) -> StandardsResult:
        opened = self._open_readonly()
        if isinstance(opened, StandardsResult):
            return opened
        connection, metadata = opened
        try:
            row = connection.execute(
                """
                SELECT
                    chunks.evidence_id,
                    documents.standard_id,
                    documents.title,
                    chunks.section,
                    documents.applicability,
                    chunks.text,
                    documents.canonical_locator,
                    chunks.content_sha256,
                    chunks.chunk_index
                FROM chunks
                JOIN documents ON documents.document_key = chunks.document_key
                WHERE chunks.evidence_id = ?
                """,
                (request.evidence_id,),
            ).fetchone()
            if row is None:
                return _result_failure(
                    StandardsStatus.NO_RESULT,
                    metadata,
                    "standards evidence identity is not present in the accepted cache snapshot",
                )
            snippets = _rows_to_snippets((row,), metadata, request.budget.max_context_bytes)
            return StandardsResult(
                StandardsStatus.SUCCEEDED,
                tuple(snippets),
                corpus_revision=metadata["corpus_revision"],
                corpus_complete=metadata["complete"] == "1",
            )
        except (sqlite3.Error, ValueError):
            return StandardsResult(
                StandardsStatus.MALFORMED,
                message="standards cache read failed",
            )
        finally:
            connection.close()

    def _open_readonly(
        self,
    ) -> tuple[sqlite3.Connection, dict[str, str]] | StandardsResult:
        if not self.path.is_file():
            return StandardsResult(
                StandardsStatus.CACHE_MISSING,
                message="standards cache is missing; explicit sync is required",
            )
        try:
            connection = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
            metadata = dict(connection.execute("SELECT key, value FROM metadata"))
            _validate_snapshot(connection, metadata)
            return connection, metadata
        except (sqlite3.Error, KeyError, ValueError, StandardsCacheError):
            try:
                connection.close()
            except UnboundLocalError:
                pass
            return StandardsResult(
                StandardsStatus.MALFORMED,
                message="standards cache is invalid and must be rebuilt",
            )

    def _existing_fingerprints(self) -> tuple[dict[str, str], bool]:
        if not self.path.is_file():
            return {}, False
        try:
            with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as connection:
                metadata = dict(connection.execute("SELECT key, value FROM metadata"))
                _validate_snapshot(connection, metadata)
                rows = connection.execute(
                    """
                    SELECT document_key, standard_id, title, applicability,
                           content_sha256, canonical_locator
                    FROM documents
                    """
                ).fetchall()
                fingerprints: dict[str, str] = {}
                for key, standard_id, title, applicability, digest, locator in rows:
                    normalized_key = str(key)
                    fingerprints[normalized_key] = _document_fingerprint(
                        normalized_key,
                        str(standard_id) if standard_id is not None else None,
                        str(title),
                        str(applicability),
                        str(digest),
                        str(locator),
                    )
                return fingerprints, True
        except (sqlite3.Error, KeyError, ValueError, StandardsCacheError):
            return {}, False


@dataclass(frozen=True, slots=True)
class _NormalizedDocument:
    standard_id: str | None
    title: str
    applicability: str
    canonical_locator: str
    sections: tuple[StandardSectionInput, ...]
    content_sha256: str


def _normalize_documents(
    documents: tuple[StandardDocumentInput, ...],
) -> dict[str, _NormalizedDocument]:
    normalized: dict[str, _NormalizedDocument] = {}
    for document in documents:
        key = document.standard_id or document.canonical_locator
        payload = {
            "standard_id": document.standard_id,
            "title": document.title,
            "applicability": document.applicability,
            "sections": [
                {"heading": section.heading, "text": section.text} for section in document.sections
            ],
        }
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        candidate = _NormalizedDocument(
            standard_id=document.standard_id,
            title=document.title,
            applicability=document.applicability,
            canonical_locator=document.canonical_locator,
            sections=document.sections,
            content_sha256=digest,
        )
        previous = normalized.get(key)
        if previous is not None:
            if previous.content_sha256 != candidate.content_sha256:
                raise StandardsCacheError(
                    "standards snapshot contains conflicting content for one identity"
                )
            if candidate.canonical_locator < previous.canonical_locator:
                normalized[key] = candidate
            continue
        normalized[key] = candidate
    return normalized


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        PRAGMA journal_mode=DELETE;
        PRAGMA synchronous=FULL;
        CREATE TABLE metadata(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE documents(
            document_key TEXT PRIMARY KEY,
            standard_id TEXT,
            title TEXT NOT NULL,
            applicability TEXT NOT NULL,
            canonical_locator TEXT NOT NULL,
            content_sha256 TEXT NOT NULL
        );
        CREATE TABLE chunks(
            evidence_id TEXT PRIMARY KEY,
            document_key TEXT NOT NULL REFERENCES documents(document_key),
            chunk_index INTEGER NOT NULL,
            section TEXT NOT NULL,
            text TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            UNIQUE(document_key, chunk_index)
        );
        CREATE VIRTUAL TABLE chunks_fts USING fts5(
            evidence_id UNINDEXED,
            standard_id,
            title,
            section,
            applicability,
            text,
            tokenize='unicode61'
        );
        """
    )


def _validate_metadata(metadata: dict[str, str]) -> None:
    required = {
        "schema_version",
        "contract_schema_version",
        "corpus_revision",
        "synced_at",
        "complete",
        "documents",
        "chunks",
    }
    if set(metadata) != required:
        raise StandardsCacheError("standards cache metadata keys are invalid")
    if int(metadata["schema_version"]) != _CACHE_SCHEMA_VERSION:
        raise StandardsCacheError("standards cache schema version is unsupported")
    if int(metadata["contract_schema_version"]) != STANDARDS_SCHEMA_VERSION:
        raise StandardsCacheError("standards contract schema version is unsupported")
    if metadata["complete"] not in {"0", "1"}:
        raise StandardsCacheError("standards cache completeness marker is invalid")
    if not _is_sha256(metadata["corpus_revision"]):
        raise StandardsCacheError("standards cache revision is invalid")
    _normalize_timestamp(metadata["synced_at"])
    if int(metadata["documents"]) < 1 or int(metadata["chunks"]) < 1:
        raise StandardsCacheError("standards cache counts are invalid")


def _validate_snapshot(connection: sqlite3.Connection, metadata: dict[str, str]) -> None:
    _validate_metadata(metadata)
    if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise StandardsCacheError("standards cache integrity check failed")
    expected_documents = int(metadata["documents"])
    expected_chunks = int(metadata["chunks"])
    actual_documents = _table_count(connection, "documents")
    actual_chunks = _table_count(connection, "chunks")
    indexed_chunks = _table_count(connection, "chunks_fts")
    if (actual_documents, actual_chunks, indexed_chunks) != (
        expected_documents,
        expected_chunks,
        expected_chunks,
    ):
        raise StandardsCacheError("standards cache contents do not match its manifest")
    fingerprints: dict[str, str] = {}
    document_rows = connection.execute(
        """
        SELECT document_key, standard_id, title, applicability,
               content_sha256, canonical_locator
        FROM documents
        """
    ).fetchall()
    for key, standard_id, title, applicability, digest, locator in document_rows:
        normalized_key = str(key)
        normalized_standard_id = str(standard_id) if standard_id is not None else None
        normalized_title = str(title).strip()
        normalized_applicability = str(applicability)
        normalized_locator = str(locator)
        normalized_digest = str(digest)
        if normalized_standard_id is not None and (
            not normalized_standard_id.startswith("std")
            or not normalized_standard_id[3:].isdigit()
            or normalized_standard_id != normalized_standard_id.lower()
        ):
            raise StandardsCacheError("standards cache document provenance is invalid")
        if (
            not normalized_title
            or public_locator(normalized_locator) != normalized_locator
            or not _is_sha256(normalized_digest)
        ):
            raise StandardsCacheError("standards cache document provenance is invalid")
        expected_key = normalized_standard_id or normalized_locator
        if normalized_key != expected_key:
            raise StandardsCacheError("standards cache document identity is invalid")
        fingerprints[normalized_key] = _document_fingerprint(
            normalized_key,
            normalized_standard_id,
            normalized_title,
            normalized_applicability,
            normalized_digest,
            normalized_locator,
        )
    expected_revision = _corpus_revision(fingerprints, metadata["complete"] == "1")
    if metadata["corpus_revision"] != expected_revision:
        raise StandardsCacheError("standards cache revision does not match its documents")


def _table_count(connection: sqlite3.Connection, table: str) -> int:
    statements = {
        "documents": "SELECT COUNT(*) FROM documents",
        "chunks": "SELECT COUNT(*) FROM chunks",
        "chunks_fts": "SELECT COUNT(*) FROM chunks_fts",
    }
    statement = statements.get(table)
    if statement is None:
        raise StandardsCacheError("standards cache table identity is invalid")
    row = connection.execute(statement).fetchone()
    if row is None:
        raise StandardsCacheError("standards cache table count is unavailable")
    return int(row[0])


def _normalize_timestamp(value: str) -> str:
    candidate = value.strip()
    if not candidate or len(candidate) > 128:
        raise StandardsCacheError("standards cache timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise StandardsCacheError("standards cache timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StandardsCacheError("standards cache timestamp must be timezone-aware")
    return parsed.astimezone(UTC).isoformat()


def _corpus_revision(hashes: dict[str, str], complete: bool) -> str:
    records = [f"complete={int(complete)}"]
    records.extend(f"{key}|{hashes[key]}" for key in sorted(hashes))
    return hashlib.sha256("\n".join(records).encode("utf-8")).hexdigest()


def _document_fingerprint(
    document_key: str,
    standard_id: str | None,
    title: str,
    applicability: str,
    content_sha256: str,
    canonical_locator: str,
) -> str:
    payload = {
        "applicability": applicability,
        "canonical_locator": canonical_locator,
        "content_sha256": content_sha256,
        "document_key": document_key,
        "standard_id": standard_id,
        "title": title,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _evidence_id(document_key: str, section: str, index: int, content_hash: str) -> str:
    payload = f"{document_key}\n{section}\n{index}\n{content_hash}".encode()
    return "v8std:" + hashlib.sha256(payload).hexdigest()


def _chunk_text(text: str, max_bytes: int) -> tuple[str, ...]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    if not paragraphs:
        return ()
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph.encode("utf-8")) > max_bytes:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_utf8(paragraph, max_bytes))
            continue
        candidate = paragraph if not current else f"{current}\n\n{paragraph}"
        if len(candidate.encode("utf-8")) <= max_bytes:
            current = candidate
        else:
            chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return tuple(chunks)


def _split_utf8(text: str, max_bytes: int) -> tuple[str, ...]:
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for character in text:
        width = len(character.encode("utf-8"))
        if current and size + width > max_bytes:
            pieces.append("".join(current))
            current = []
            size = 0
        current.append(character)
        size += width
    if current:
        pieces.append("".join(current))
    return tuple(pieces)


def _fts_expression(query: str) -> str:
    terms: list[str] = []
    seen: set[str] = set()
    for match in _FTS_TERMS.finditer(query.casefold()):
        term = match.group(0)
        if term not in seen:
            seen.add(term)
            terms.append(term)
        if len(terms) >= 32:
            break
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _validate_chunk_row(row: tuple[object, ...]) -> None:
    evidence_id = str(row[0])
    standard_id = str(row[1]) if row[1] is not None else None
    section = str(row[3])
    text = str(row[5])
    canonical_locator = str(row[6])
    content_sha256 = str(row[7]).lower()
    chunk_index = int(str(row[8]))
    actual_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if content_sha256 != actual_sha256:
        raise ValueError("standards chunk content hash does not match cached text")
    document_key = standard_id or canonical_locator
    if evidence_id != _evidence_id(document_key, section, chunk_index, content_sha256):
        raise ValueError("standards evidence identity does not match cached chunk")


def _rows_to_snippets(
    rows: Sequence[Sequence[object]],
    metadata: dict[str, str],
    max_context_bytes: int,
) -> list[StandardSnippet]:
    snippets: list[StandardSnippet] = []
    remaining = max_context_bytes
    for raw in rows:
        row: tuple[object, ...] = tuple(raw)
        _validate_chunk_row(row)
        text = str(row[5])
        bounded, truncated = _bound_utf8(text, remaining)
        if not bounded:
            break
        snippets.append(
            StandardSnippet(
                evidence_id=str(row[0]),
                standard_id=str(row[1]) if row[1] is not None else None,
                title=str(row[2]),
                section=str(row[3]),
                applicability=str(row[4]),
                text=bounded,
                canonical_locator=str(row[6]),
                source=StandardsSource.ITS,
                synced_at=metadata["synced_at"],
                content_sha256=str(row[7]),
                corpus_revision=metadata["corpus_revision"],
                chunk_index=int(str(row[8])),
                truncated=truncated,
            )
        )
        remaining -= len(bounded.encode("utf-8"))
        if remaining <= 0:
            break
    return snippets


def _bound_utf8(text: str, limit: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, False
    if limit <= 0:
        return "", True
    bounded = encoded[:limit]
    while bounded:
        try:
            return bounded.decode("utf-8").rstrip(), True
        except UnicodeDecodeError as exc:
            bounded = bounded[: exc.start]
    return "", True


def _result_failure(
    status: StandardsStatus,
    metadata: dict[str, str],
    message: str,
) -> StandardsResult:
    return StandardsResult(
        status,
        message=message,
        corpus_revision=metadata["corpus_revision"],
        corpus_complete=metadata["complete"] == "1",
    )


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


__all__ = [
    "SQLiteStandardsCache",
    "StandardDocumentInput",
    "StandardSectionInput",
    "StandardsCacheError",
    "StandardsSyncReport",
]
