from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from itertools import islice
from pathlib import Path

from tools.onec import SearchMatch

from . import indexed_transport as indexed_transport_module
from .source_search_index import (
    SourceIndexRefresh,
    SourceIndexSearch,
    SourceSearchIndexCancelled,
)
from .transport import McpTransport

_NATIVE_PREFILTER_MIN_CHARS = 4
_STREAMING_ANCHOR_MIN_CHARS = 16
_STREAMING_ANCHOR_MIN_CAMEL_BOUNDARIES = 2
_STREAMING_ANCHOR_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _native_ascii_prefilter_literal(
    pattern: str,
    *,
    case_insensitive: bool,
) -> str | None:
    """Return a conservative native literal that cannot hide a Python regex match."""

    if not pattern.isascii():
        return None
    if not case_insensitive:
        return pattern

    # Python Unicode IGNORECASE adds four non-ASCII folds to ASCII letters:
    # i -> İ/ı, k -> K, and s -> ſ. A native ASCII-insensitive scan cannot be
    # authoritative for those positions, so use the longest literal segment that
    # excludes them. Any full Python-regex match must still contain that segment.
    segments = re.split(r"[iIkKsS]", pattern)
    best = max(segments, key=len, default="")
    if len(best) < _NATIVE_PREFILTER_MIN_CHARS:
        return None
    return best


def _streaming_partial_anchor(pattern: str, *, case_insensitive: bool) -> bool:
    """Identify high-specificity symbols where one exact hit is useful partial discovery.

    SEARCH_CODE explicitly supports partial results. Long ASCII identifiers with multiple
    CamelCase boundaries are strong source anchors, while broad words and ordinary
    identifiers retain the normal multi-hit search. Using a one-hit streaming scan here
    avoids forcing a cold source tree to be read in full merely to prove that 49 more
    copies of a highly specific symbol do not exist.
    """

    if not case_insensitive or len(pattern) < _STREAMING_ANCHOR_MIN_CHARS:
        return False
    if _STREAMING_ANCHOR_IDENTIFIER.fullmatch(pattern) is None:
        return False
    boundaries = sum(
        previous.islower() and current.isupper()
        for previous, current in zip(pattern, pattern[1:], strict=False)
    )
    return boundaries >= _STREAMING_ANCHOR_MIN_CAMEL_BOUNDARIES


def _run_git_grep(
    executable: str,
    source_root: Path,
    literal: str,
    *,
    case_insensitive: bool,
    cancelled: Callable[[], bool],
) -> tuple[int, bytes, bytes]:
    arguments = [
        executable,
        "--no-pager",
        "grep",
        "--no-index",
        "--no-exclude-standard",
        "-l",
        "-z",
        "-F",
        "-a",
    ]
    if case_insensitive:
        arguments.append("-i")
    arguments.extend(("-e", literal, "--", "*.bsl", "*.xml", "*.mdo"))

    process = subprocess.Popen(
        arguments,
        cwd=source_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        while True:
            if cancelled():
                process.kill()
                process.communicate()
                raise SourceSearchIndexCancelled
            try:
                stdout, stderr = process.communicate(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
            returncode = process.returncode
            if returncode is None:
                raise OSError("native source prefilter did not terminate")
            return returncode, stdout, stderr
    finally:
        if process.poll() is None:
            with suppress(OSError):
                process.kill()
            with suppress(OSError):
                process.communicate()


class _NativePrefilterSourceSearchIndex(indexed_transport_module._FastInitialSourceSearchIndex):
    """Use native fixed-string candidate discovery before authoritative Python matching."""

    def _live_literal_search(
        self,
        pattern: str,
        *,
        max_results: int,
        case_insensitive: bool,
        cancelled: Callable[[], bool],
    ) -> SourceIndexSearch:
        if max_results > 1 and _streaming_partial_anchor(
            pattern,
            case_insensitive=case_insensitive,
        ):
            # Candidate collection has to read the entire source tree before it can
            # return filenames. A one-hit partial anchor is instead served by the
            # lexical streaming implementation, which remains authoritative for the
            # returned hit and can stop immediately after the first matching batch.
            return super()._live_literal_search(
                pattern,
                max_results=1,
                case_insensitive=case_insensitive,
                cancelled=cancelled,
            )

        native = self._native_literal_candidates(
            pattern,
            case_insensitive=case_insensitive,
            cancelled=cancelled,
        )
        if native is None:
            return super()._live_literal_search(
                pattern,
                max_results=max_results,
                case_insensitive=case_insensitive,
                cancelled=cancelled,
            )

        all_files, candidates = native
        flags = re.IGNORECASE if case_insensitive else 0
        expression = re.compile(pattern, flags)
        bytes_expression = indexed_transport_module._literal_bytes_expression(
            pattern,
            case_insensitive=case_insensitive,
        )
        matches: list[SearchMatch] = []
        files_scanned = len(all_files)
        bytes_read = sum(int(info.st_size) for _path, info in all_files)

        with ThreadPoolExecutor(
            max_workers=indexed_transport_module._COLD_LIVE_SCAN_WORKERS
        ) as executor:
            files = iter(candidates)
            while True:
                if cancelled():
                    raise SourceSearchIndexCancelled
                batch = tuple(islice(files, indexed_transport_module._COLD_LIVE_SCAN_BATCH_FILES))
                if not batch:
                    break
                futures: list[Future[tuple[SearchMatch, ...]]] = [
                    executor.submit(
                        self._scan_live_literal_file,
                        path,
                        expression,
                        bytes_expression,
                        cancelled,
                    )
                    for path, _info in batch
                ]
                try:
                    batch_matches = tuple(future.result() for future in futures)
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise

                for file_matches in batch_matches:
                    for match in file_matches:
                        matches.append(match)
                        if len(matches) >= max_results:
                            return SourceIndexSearch(
                                tuple(matches),
                                SourceIndexRefresh(
                                    files_scanned,
                                    0,
                                    0,
                                    0,
                                    0,
                                    bytes_read,
                                    performed=False,
                                ),
                                False,
                            )

        return SourceIndexSearch(
            tuple(matches),
            SourceIndexRefresh(
                files_scanned,
                0,
                0,
                0,
                0,
                bytes_read,
                performed=False,
            ),
            False,
        )

    def _native_literal_candidates(
        self,
        pattern: str,
        *,
        case_insensitive: bool,
        cancelled: Callable[[], bool],
    ) -> (
        tuple[
            tuple[tuple[Path, os.stat_result], ...],
            tuple[tuple[Path, os.stat_result], ...],
        ]
        | None
    ):
        literal = _native_ascii_prefilter_literal(
            pattern,
            case_insensitive=case_insensitive,
        )
        if literal is None:
            return None
        executable = shutil.which("git")
        if executable is None:
            return None

        # Validate the complete tree before allowing a recursive native process to read
        # it. This keeps the existing no-link/no-reparse safety boundary while paying
        # only the cheap shape walk before the native content scan.
        files = tuple(self._iter_live_source_files(cancelled))
        if cancelled():
            raise SourceSearchIndexCancelled
        if not files:
            return files, ()

        try:
            returncode, stdout, stderr = _run_git_grep(
                executable,
                self.source_root,
                literal,
                case_insensitive=case_insensitive,
                cancelled=cancelled,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if returncode not in {0, 1} or stderr.strip():
            return None
        if returncode == 1:
            if stdout:
                return None
            return files, ()

        lookup: dict[bytes, str] = {}
        for path, _info in files:
            relative = path.relative_to(self.source_root).as_posix()
            encoded = os.fsencode(relative)
            windows = os.fsencode(relative.replace("/", "\\"))
            absolute = os.fsencode(path.as_posix())
            absolute_windows = os.fsencode(str(path).replace("/", "\\"))
            for candidate in (
                encoded,
                b"./" + encoded,
                windows,
                b".\\" + windows,
                absolute,
                absolute_windows,
            ):
                lookup[candidate] = relative

        selected: set[str] = set()
        for raw in stdout.split(b"\0"):
            if not raw:
                continue
            matched_relative = lookup.get(raw)
            if matched_relative is None:
                return None
            selected.add(matched_relative)

        candidates = tuple(
            entry
            for entry in files
            if entry[0].relative_to(self.source_root).as_posix() in selected
        )
        return files, candidates


class NativePrefilterIndexedSourceMcpTransport(indexed_transport_module.IndexedSourceMcpTransport):
    """Production indexed transport with an opportunistic native cold-search prefilter."""

    def __init__(
        self,
        delegate: McpTransport,
        *,
        source_root: Path,
        cache_root: Path,
        source_revision: str,
    ) -> None:
        self._delegate = delegate
        self._index = _NativePrefilterSourceSearchIndex(
            source_root,
            cache_root,
            source_revision,
        )
        self._source_root = self._index.source_root


__all__ = ["NativePrefilterIndexedSourceMcpTransport"]
