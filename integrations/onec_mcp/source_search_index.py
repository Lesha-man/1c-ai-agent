from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from tools.onec import SearchMatch, SourcePath

from .._workspace_change_token import file_change_token

_SCHEMA_VERSION = 2
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SEARCH_SUFFIXES = frozenset({".bsl", ".xml", ".mdo"})
_HEX = frozenset("0123456789abcdef")
_SEARCH_LOCK_POLL_SECONDS = 0.05
_MAX_REGEX_PATTERN_CHARS = 2048


class SourceSearchIndexError(RuntimeError):
    def __init__(self, message: str, *, invalid_pattern: bool = False) -> None:
        super().__init__(message)
        self.invalid_pattern = invalid_pattern


class SourceSearchIndexCancelled(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class SourceIndexRefresh:
    files: int
    added: int
    changed: int
    removed: int
    unchanged: int
    bytes_read: int
    performed: bool = True


@dataclass(frozen=True, slots=True)
class SourceIndexSearch:
    matches: tuple[SearchMatch, ...]
    refresh: SourceIndexRefresh
    used_trigram: bool


@dataclass(frozen=True, slots=True)
class _ShapeFile:
    path: Path
    relative: str
    size: int
    mtime_ns: int
    change_token: int


class PersistentSourceSearchIndex:
    """Persistent exact-result source search with generation-scoped refresh.

    File contents are copied into a SQLite cache once. Persistent size/mtime identity
    preserves reuse across fresh trusted copies of the same source revision, while an
    in-process host change token detects same-size writes whose mtime was restored after
    a product mutation boundary. Repeated queries in one generation reuse SQLite
    directly. Product mutation owners must call ``invalidate`` after execution.

    This discovery cache is not a durable workspace-integrity proof. Reopen/restore/
    checkpoint trust boundaries stay owned by the exact workspace contract.
    """

    def __init__(self, source_root: Path, cache_root: Path, source_revision: str) -> None:
        root = Path(os.path.abspath(source_root))
        cache = Path(os.path.abspath(cache_root))
        revision = source_revision.strip()
        if not revision:
            raise ValueError("source search index requires a source revision")
        if not root.is_dir() or root.is_symlink():
            raise ValueError("source search index root must be a real directory")
        if cache == root or cache.is_relative_to(root):
            raise ValueError("source search index cache must be outside the source root")
        identity = hashlib.sha256(_cache_identity(root, revision)).hexdigest()
        self.source_root = root
        self.cache_root = cache
        self.source_revision = revision
        self.path = cache / f"source-{identity}.sqlite3"
        self._generation_lock = Lock()
        self._search_lock = Lock()
        self._generation = 0
        self._refreshed_generation: int | None = None
        self._observed_tokens: dict[str, int] = {}

    def invalidate(self) -> None:
        """Mark cached discovery contents stale after a product source-mutation boundary."""

        with self._generation_lock:
            self._generation += 1

    def search(
        self,
        pattern: str,
        *,
        max_results: int,
        case_insensitive: bool,
        cancelled: Callable[[], bool] | None = None,
    ) -> SourceIndexSearch:
        if max_results < 1:
            raise ValueError("source search result limit must be positive")
        if len(pattern) > _MAX_REGEX_PATTERN_CHARS or _unsafe_regex_pattern(pattern):
            raise SourceSearchIndexError(
                "unsafe source search regex is not allowed",
                invalid_pattern=True,
            )
        flags = re.IGNORECASE if case_insensitive else 0
        try:
            expression = re.compile(pattern, flags)
        except re.error as exc:
            raise SourceSearchIndexError(
                f"invalid source search regex: {exc}", invalid_pattern=True
            ) from exc

        stop = cancelled or (lambda: False)
        while not self._search_lock.acquire(timeout=_SEARCH_LOCK_POLL_SECONDS):
            if stop():
                raise SourceSearchIndexCancelled
        try:
            while True:
                if stop():
                    raise SourceSearchIndexCancelled
                with self._generation_lock:
                    generation = self._generation
                    refresh_needed = self._refreshed_generation != generation

                refresh = (
                    self.refresh(cancelled=stop)
                    if refresh_needed
                    else SourceIndexRefresh(0, 0, 0, 0, 0, 0, performed=False)
                )
                if stop():
                    raise SourceSearchIndexCancelled
                matches, trigram = self._query(
                    expression,
                    pattern,
                    max_results=max_results,
                    cancelled=stop,
                )

                with self._generation_lock:
                    if self._generation == generation:
                        self._refreshed_generation = generation
                        return SourceIndexSearch(matches, refresh, trigram)
                    # A product mutation completed while this query was in flight.
                    # Retry after an incremental refresh instead of returning stale data.
                    self._refreshed_generation = None
        finally:
            self._search_lock.release()

    def refresh(self, *, cancelled: Callable[[], bool] | None = None) -> SourceIndexRefresh:
        stop = cancelled or (lambda: False)
        shape = self._scan_shape(stop)
        connection = self._open()
        bytes_read = 0
        added = changed = removed = unchanged = 0
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = {
                str(relative): (int(rowid), int(size), int(mtime))
                for rowid, relative, size, mtime in connection.execute(
                    "SELECT id, rel, size, mtime_ns FROM files"
                )
            }
            current = {item.relative: item for item in shape}
            removed_names = sorted(set(existing) - set(current), key=str.casefold)
            trigram = self._trigram_available(connection)
            for relative in removed_names:
                if stop():
                    raise SourceSearchIndexCancelled
                rowid = existing[relative][0]
                old = connection.execute(
                    "SELECT content FROM files WHERE id=?", (rowid,)
                ).fetchone()
                if old is not None and trigram:
                    connection.execute(
                        "INSERT INTO source_fts(source_fts,rowid,content) VALUES('delete',?,?)",
                        (rowid, str(old[0])),
                    )
                connection.execute("DELETE FROM files WHERE id=?", (rowid,))
                removed += 1

            for item in shape:
                if stop():
                    raise SourceSearchIndexCancelled
                prior = existing.get(item.relative)
                metadata = (item.size, item.mtime_ns)
                observed_token = self._observed_tokens.get(item.relative)
                if (
                    prior is not None
                    and prior[1:] == metadata
                    and (observed_token is None or observed_token == item.change_token)
                ):
                    unchanged += 1
                    continue
                text = self._read_text(item.path)
                bytes_read += item.size
                if prior is None:
                    cursor = connection.execute(
                        "INSERT INTO files(rel,size,mtime_ns,content) VALUES(?,?,?,?)",
                        (item.relative, *metadata, text),
                    )
                    if cursor.lastrowid is None:
                        raise SourceSearchIndexError(
                            "source search index did not allocate a row id"
                        )
                    rowid = int(cursor.lastrowid)
                    added += 1
                else:
                    rowid = prior[0]
                    old = connection.execute(
                        "SELECT content FROM files WHERE id=?", (rowid,)
                    ).fetchone()
                    if old is None:
                        raise SourceSearchIndexError("source search index row disappeared")
                    if trigram:
                        connection.execute(
                            "INSERT INTO source_fts(source_fts,rowid,content) VALUES('delete',?,?)",
                            (rowid, str(old[0])),
                        )
                    connection.execute(
                        "UPDATE files SET size=?,mtime_ns=?,content=? WHERE id=?",
                        (*metadata, text, rowid),
                    )
                    changed += 1
                if trigram:
                    connection.execute(
                        "INSERT INTO source_fts(rowid,content) VALUES(?,?)", (rowid, text)
                    )
            connection.commit()
        except SourceSearchIndexCancelled:
            connection.rollback()
            raise
        except (OSError, UnicodeError, sqlite3.Error, SourceSearchIndexError) as exc:
            connection.rollback()
            if isinstance(exc, SourceSearchIndexError):
                raise
            raise SourceSearchIndexError("persistent source search refresh failed") from exc
        else:
            self._observed_tokens = {item.relative: item.change_token for item in shape}
        finally:
            connection.close()
        return SourceIndexRefresh(
            files=len(shape),
            added=added,
            changed=changed,
            removed=removed,
            unchanged=unchanged,
            bytes_read=bytes_read,
        )

    def _query(
        self,
        expression: re.Pattern[str],
        pattern: str,
        *,
        max_results: int,
        cancelled: Callable[[], bool],
    ) -> tuple[tuple[SearchMatch, ...], bool]:
        connection = self._open()
        try:
            connection.set_progress_handler(lambda: 1 if cancelled() else 0, 1000)
            trigram = self._trigram_available(connection) and _literal_pattern(pattern)
            rows = self._candidate_rows(connection, pattern, trigram=trigram)
            matches: list[SearchMatch] = []
            try:
                for relative, content in rows:
                    if cancelled():
                        raise SourceSearchIndexCancelled
                    for line_number, line in enumerate(str(content).splitlines(), start=1):
                        if expression.search(line):
                            matches.append(
                                SearchMatch(SourcePath(str(relative)), line[:400], line_number)
                            )
                            if len(matches) >= max_results:
                                return tuple(matches), trigram
            except sqlite3.OperationalError as exc:
                if cancelled() or "interrupted" in str(exc).casefold():
                    raise SourceSearchIndexCancelled from None
                raise
            return tuple(matches), trigram
        except SourceSearchIndexCancelled:
            raise
        except sqlite3.Error as exc:
            raise SourceSearchIndexError("persistent source search query failed") from exc
        finally:
            connection.close()

    def _open(self) -> sqlite3.Connection:
        connection: sqlite3.Connection | None = None
        try:
            self.cache_root.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                self.cache_root.chmod(0o700)
            existed = self.path.exists()
            connection = sqlite3.connect(self.path, timeout=60.0)
            if not existed and os.name != "nt":
                self.path.chmod(0o600)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS files(
                    id INTEGER PRIMARY KEY,
                    rel TEXT NOT NULL UNIQUE,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    content TEXT NOT NULL
                )
                """
            )
            metadata = dict(connection.execute("SELECT key,value FROM metadata"))
            if metadata:
                if metadata.get("schema_version") != str(_SCHEMA_VERSION):
                    raise SourceSearchIndexError("source search index schema version mismatch")
                if metadata.get("source_revision") != self.source_revision:
                    raise SourceSearchIndexError("source search index revision mismatch")
            else:
                connection.executemany(
                    "INSERT INTO metadata(key,value) VALUES(?,?)",
                    (
                        ("schema_version", str(_SCHEMA_VERSION)),
                        ("source_revision", self.source_revision),
                    ),
                )
            self._ensure_fts(connection)
            connection.commit()
            return connection
        except SourceSearchIndexError:
            if connection is not None:
                connection.close()
            raise
        except (sqlite3.Error, OSError) as exc:
            if connection is not None:
                connection.close()
            raise SourceSearchIndexError("source search index cannot be opened") from exc

    @staticmethod
    def _ensure_fts(connection: sqlite3.Connection) -> None:
        metadata = dict(connection.execute("SELECT key,value FROM metadata"))
        mode = metadata.get("fts_mode")
        if mode in {"trigram", "scan"}:
            return
        try:
            connection.execute(
                """
                CREATE VIRTUAL TABLE source_fts USING fts5(
                    content,
                    content='files',
                    content_rowid='id',
                    tokenize='trigram'
                )
                """
            )
        except sqlite3.OperationalError:
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key,value) VALUES('fts_mode','scan')"
            )
        else:
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key,value) VALUES('fts_mode','trigram')"
            )

    @staticmethod
    def _trigram_available(connection: sqlite3.Connection) -> bool:
        row = connection.execute("SELECT value FROM metadata WHERE key='fts_mode'").fetchone()
        return row is not None and row[0] == "trigram"

    @staticmethod
    def _candidate_rows(
        connection: sqlite3.Connection,
        pattern: str,
        *,
        trigram: bool,
    ) -> sqlite3.Cursor:
        if trigram:
            phrase = '"' + pattern.replace('"', '""') + '"'
            return connection.execute(
                """
                SELECT files.rel, files.content
                FROM source_fts
                JOIN files ON files.id=source_fts.rowid
                WHERE source_fts MATCH ?
                ORDER BY files.rel COLLATE NOCASE, files.rel
                """,
                (phrase,),
            )
        return connection.execute("SELECT rel,content FROM files ORDER BY rel COLLATE NOCASE, rel")

    def _scan_shape(self, cancelled: Callable[[], bool]) -> tuple[_ShapeFile, ...]:
        result: list[_ShapeFile] = []
        stack = [self.source_root]
        while stack:
            if cancelled():
                raise SourceSearchIndexCancelled
            directory = stack.pop()
            try:
                directory_info = directory.lstat()
                entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
            except OSError as exc:
                raise SourceSearchIndexError("source search index traversal failed") from exc
            if _link_like(directory_info) or not stat.S_ISDIR(directory_info.st_mode):
                raise SourceSearchIndexError("source search index contains unsafe directory")
            child_directories: list[Path] = []
            for entry in entries:
                if cancelled():
                    raise SourceSearchIndexCancelled
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise SourceSearchIndexError(
                        "source search index entry cannot be inspected"
                    ) from exc
                if _link_like(info):
                    raise SourceSearchIndexError("source search index contains link/reparse entry")
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    child_directories.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise SourceSearchIndexError("source search index contains non-file entry")
                if path.suffix.casefold() not in _SEARCH_SUFFIXES:
                    continue
                try:
                    change_token = file_change_token(path, info)
                except OSError as exc:
                    raise SourceSearchIndexError(
                        "source search index entry change generation cannot be inspected"
                    ) from exc
                result.append(
                    _ShapeFile(
                        path=path,
                        relative=path.relative_to(self.source_root).as_posix(),
                        size=int(info.st_size),
                        mtime_ns=int(info.st_mtime_ns),
                        change_token=change_token,
                    )
                )
            stack.extend(reversed(child_directories))
        result.sort(key=lambda item: (item.relative.casefold(), item.relative))
        return tuple(result)

    @staticmethod
    def _read_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise SourceSearchIndexError("source search index file cannot be read") from exc


def _cache_identity(root: Path, revision: str) -> bytes:
    normalized = revision.casefold()
    content_revision = len(normalized) in {40, 64} and all(char in _HEX for char in normalized)
    scope = normalized if content_revision else str(root) + "\0" + revision
    return scope.encode("utf-8", errors="strict")


def _literal_pattern(pattern: str) -> bool:
    return len(pattern) >= 3 and re.escape(pattern) == pattern


def _unsafe_regex_pattern(pattern: str) -> bool:
    """Reject repeated groups that themselves contain repetition/alternation.

    Python's stdlib regex engine has no per-match timeout. This linear scan excludes
    the common catastrophic-backtracking shape before the expression reaches the
    engine, while leaving literals and ordinary bounded searches on the zero-overhead
    in-process path.
    """

    stack: list[bool] = []
    escaped = False
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\":
            escaped = True
            index += 1
            continue
        if in_class:
            if char == "]":
                in_class = False
            index += 1
            continue
        if char == "[":
            in_class = True
            index += 1
            continue
        if char == "(":
            stack.append(False)
            index += 1
            continue
        if char == ")" and stack:
            complex_group = stack.pop()
            next_char = pattern[index + 1] if index + 1 < len(pattern) else ""
            repeated = next_char in {"*", "+", "?", "{"}
            if repeated and complex_group:
                return True
            if stack and (complex_group or repeated):
                stack[-1] = True
            index += 1
            continue
        if stack and (
            char in {"*", "+", "{", "|"}
            or (char == "?" and (index == 0 or pattern[index - 1] != "("))
        ):
            stack[-1] = True
        index += 1
    return False


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


__all__ = [
    "PersistentSourceSearchIndex",
    "SourceIndexRefresh",
    "SourceIndexSearch",
    "SourceSearchIndexCancelled",
    "SourceSearchIndexError",
]
