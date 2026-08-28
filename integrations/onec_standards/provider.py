from __future__ import annotations

import asyncio
import sqlite3
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from typing import Protocol
from urllib.error import URLError
from urllib.parse import urljoin

from integrations.onec_docs.http import HttpResponse, UrllibDocumentationTransport
from tools.onec_standards import (
    StandardsReadRequest,
    StandardsResult,
    StandardsSearchRequest,
    StandardsStatus,
    StandardsSyncBudget,
)

from .cache import (
    SQLiteStandardsCache,
    StandardDocumentInput,
    StandardsCacheError,
    StandardsSyncReport,
)
from .html_extract import (
    looks_like_authentication_page,
    looks_like_error_page,
    parse_standards_page,
)
from .source import (
    authentication_required_locator,
    fetch_identity,
    locator_allowed,
    public_locator,
    standards_root,
)

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_ACCESS = frozenset({401, 403, 407})
_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})


class StandardsHttpTransport(Protocol):
    async def get(self, url: str, *, timeout_seconds: float, max_bytes: int) -> HttpResponse: ...


@dataclass(frozen=True, slots=True)
class StandardsFreshnessPolicy:
    max_age_seconds: float = 30 * 24 * 60 * 60
    allow_stale: bool = True

    def __post_init__(self) -> None:
        if not 60 <= self.max_age_seconds <= 365 * 24 * 60 * 60:
            raise ValueError("standards freshness age is outside the supported range")


@dataclass(frozen=True, slots=True)
class StandardsSyncOutcome:
    status: StandardsStatus
    pages_scanned: int
    documents_discovered: int
    cache_replaced: bool
    report: StandardsSyncReport | None = None
    message: str = ""

    def __post_init__(self) -> None:
        if self.pages_scanned < 0 or self.documents_discovered < 0:
            raise ValueError("standards sync counters must be non-negative")
        if self.cache_replaced != (self.report is not None):
            raise ValueError("standards sync report must match cache replacement state")
        if self.status is StandardsStatus.SUCCEEDED and (
            self.report is None or not self.report.complete
        ):
            raise ValueError("successful standards sync requires a complete committed report")
        if (
            self.status is StandardsStatus.PARTIAL_SYNC
            and self.report is not None
            and self.report.complete
        ):
            raise ValueError("partial standards sync cannot commit a complete report")


class OneCOfficialStandardsProvider:
    """Local v8std provider plus an explicit bounded official-source sync operation."""

    def __init__(
        self,
        cache: SQLiteStandardsCache,
        transport: StandardsHttpTransport | None = None,
        *,
        freshness: StandardsFreshnessPolicy | None = None,
    ) -> None:
        self._cache = cache
        self._transport = transport or UrllibDocumentationTransport()
        self._freshness = freshness or StandardsFreshnessPolicy()

    async def search(self, request: StandardsSearchRequest) -> StandardsResult:
        state = await asyncio.to_thread(self._cache_state)
        if isinstance(state, StandardsResult):
            return state
        stale, revision, complete = state
        if stale and not self._freshness.allow_stale:
            return StandardsResult(
                StandardsStatus.CACHE_STALE,
                message="standards cache is stale under the configured freshness policy",
                corpus_revision=revision,
                corpus_complete=complete,
            )
        result = await self._cache.search(request)
        return _with_stale_message(result) if stale else result

    async def read(self, request: StandardsReadRequest) -> StandardsResult:
        state = await asyncio.to_thread(self._cache_state)
        if isinstance(state, StandardsResult):
            return state
        stale, revision, complete = state
        if stale and not self._freshness.allow_stale:
            return StandardsResult(
                StandardsStatus.CACHE_STALE,
                message="standards cache is stale under the configured freshness policy",
                corpus_revision=revision,
                corpus_complete=complete,
            )
        result = await self._cache.read(request)
        return _with_stale_message(result) if stale else result

    async def sync(self, budget: StandardsSyncBudget | None = None) -> StandardsSyncOutcome:
        effective = budget or StandardsSyncBudget()
        previous_valid = await asyncio.to_thread(self._valid_manifest_exists)
        queue: deque[tuple[str, int]] = deque(((standards_root(), 0),))
        queued = {standards_root()}
        documents: list[StandardDocumentInput] = []
        pages_scanned = 0
        incomplete = False
        failure_status: StandardsStatus | None = None
        failure_message = ""

        while queue and pages_scanned < effective.max_pages:
            batch_size = min(
                len(queue),
                effective.max_concurrency,
                effective.max_pages - pages_scanned,
            )
            batch = [queue.popleft() for _ in range(batch_size)]
            tasks = [
                asyncio.create_task(self._fetch(locator, effective)) for locator, _depth in batch
            ]
            try:
                fetched_batch = await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            except Exception:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            pages_scanned += len(batch)

            for (_locator, depth), fetched in zip(batch, fetched_batch, strict=True):
                incomplete, failure_status, failure_message = self._collect_page(
                    depth,
                    fetched,
                    effective,
                    queue,
                    queued,
                    documents,
                    incomplete,
                    failure_status,
                    failure_message,
                )

        if queue:
            incomplete = True
            failure_status = failure_status or StandardsStatus.PARTIAL_SYNC
            failure_message = failure_message or "standards page budget was exhausted"

        if not documents:
            status = failure_status or StandardsStatus.NO_RESULT
            message = failure_message or "official v8std crawl discovered no standard documents"
            return StandardsSyncOutcome(status, pages_scanned, 0, False, message=message)

        if incomplete and previous_valid:
            return StandardsSyncOutcome(
                StandardsStatus.PARTIAL_SYNC,
                pages_scanned,
                len(documents),
                False,
                message=(
                    failure_message
                    or "partial standards refresh preserved the previous valid cache snapshot"
                ),
            )

        try:
            report = await asyncio.to_thread(
                self._cache.replace_snapshot,
                tuple(documents),
                complete=not incomplete,
            )
        except StandardsCacheError:
            return StandardsSyncOutcome(
                StandardsStatus.PARTIAL_SYNC,
                pages_scanned,
                len(documents),
                False,
                message="standards changed ambiguously during refresh; no snapshot was committed",
            )
        except (OSError, sqlite3.Error):
            return StandardsSyncOutcome(
                StandardsStatus.PARTIAL_SYNC,
                pages_scanned,
                len(documents),
                False,
                message=(
                    "standards cache write failed at the local storage boundary; "
                    "no snapshot was committed"
                ),
            )
        status = StandardsStatus.PARTIAL_SYNC if incomplete else StandardsStatus.SUCCEEDED
        return StandardsSyncOutcome(
            status,
            pages_scanned,
            len(documents),
            True,
            report=report,
            message=failure_message,
        )

    def _collect_page(
        self,
        depth: int,
        fetched: HttpResponse | _FetchFailure,
        budget: StandardsSyncBudget,
        queue: deque[tuple[str, int]],
        queued: set[str],
        documents: list[StandardDocumentInput],
        incomplete: bool,
        failure_status: StandardsStatus | None,
        failure_message: str,
    ) -> tuple[bool, StandardsStatus | None, str]:
        if isinstance(fetched, _FetchFailure):
            incomplete = True
            failure_status = failure_status or fetched.status
            failure_message = failure_message or fetched.message
            return incomplete, failure_status, failure_message

        page = parse_standards_page(fetched.body)
        if looks_like_authentication_page(page):
            incomplete = True
            failure_status = failure_status or StandardsStatus.ACCESS_REQUIRED
            failure_message = failure_message or "official standards page requires authentication"
            return incomplete, failure_status, failure_message
        if looks_like_error_page(page):
            incomplete = True
            failure_status = failure_status or StandardsStatus.SOURCE_UNAVAILABLE
            failure_message = failure_message or "official standards source returned an error page"
            return incomplete, failure_status, failure_message

        public = public_locator(fetched.url)
        if public is None:
            incomplete = True
            failure_status = failure_status or StandardsStatus.UNSUPPORTED_SOURCE
            failure_message = failure_message or "official standards page resolved outside v8std"
            return incomplete, failure_status, failure_message

        if _looks_like_standard_document(public, page.standard_id) and page.title and page.sections:
            documents.append(
                StandardDocumentInput(
                    canonical_locator=public,
                    standard_id=page.standard_id,
                    title=page.title,
                    applicability=page.applicability,
                    sections=page.sections,
                )
            )

        accepted_links: list[str] = []
        for href, _label in page.links:
            candidate = urljoin(fetched.url, href)
            identity = fetch_identity(candidate)
            if identity is not None and identity not in queued:
                accepted_links.append(identity)
        accepted_links = sorted(set(accepted_links))
        if len(accepted_links) > budget.max_links_per_page:
            accepted_links = accepted_links[: budget.max_links_per_page]
            incomplete = True
            failure_status = failure_status or StandardsStatus.PARTIAL_SYNC
            failure_message = failure_message or "standards per-page link budget was exhausted"
        if accepted_links and depth >= budget.max_depth:
            incomplete = True
            failure_status = failure_status or StandardsStatus.PARTIAL_SYNC
            failure_message = failure_message or "standards navigation depth was exhausted"
            return incomplete, failure_status, failure_message
        for identity in accepted_links:
            queued.add(identity)
            queue.append((identity, depth + 1))
        return incomplete, failure_status, failure_message

    def _cache_state(self) -> tuple[bool, str, bool] | StandardsResult:
        if not self._cache.path.is_file():
            return StandardsResult(
                StandardsStatus.CACHE_MISSING,
                message="standards cache is missing; run explicit sync first",
            )
        try:
            manifest = self._cache.manifest()
            synced_at = _parse_timestamp(str(manifest["synced_at"]))
            revision = str(manifest["corpus_revision"])
            complete = bool(manifest["complete"])
        except (StandardsCacheError, ValueError):
            return StandardsResult(
                StandardsStatus.MALFORMED,
                message="standards cache is corrupt or uses an unsupported schema",
            )
        age = (datetime.now(UTC) - synced_at).total_seconds()
        return age > self._freshness.max_age_seconds, revision, complete

    def _valid_manifest_exists(self) -> bool:
        if not self._cache.path.is_file():
            return False
        try:
            self._cache.manifest()
        except StandardsCacheError:
            return False
        return True

    async def _fetch(
        self,
        locator: str,
        budget: StandardsSyncBudget,
    ) -> HttpResponse | _FetchFailure:
        current = locator
        for redirect_count in range(budget.max_redirects + 1):
            if authentication_required_locator(current):
                return _FetchFailure(
                    StandardsStatus.ACCESS_REQUIRED,
                    "official standards source redirected to authentication",
                )
            if not locator_allowed(current):
                return _FetchFailure(
                    StandardsStatus.UNSUPPORTED_SOURCE,
                    "standards source locator is outside the approved v8std boundary",
                )
            try:
                response = await self._transport.get(
                    current,
                    timeout_seconds=budget.timeout_seconds,
                    max_bytes=budget.max_response_bytes,
                )
            except TimeoutError:
                return _FetchFailure(
                    StandardsStatus.TIMEOUT, "official standards request timed out"
                )
            except (OSError, URLError, HTTPException):
                return _FetchFailure(
                    StandardsStatus.NETWORK_FAILURE,
                    "official standards request failed at the network boundary",
                )
            except ValueError:
                return _FetchFailure(
                    StandardsStatus.MALFORMED,
                    "official standards response exceeded or violated transport bounds",
                )

            if response.status in _REDIRECTS:
                location = _header(response, "location")
                if not location:
                    return _FetchFailure(
                        StandardsStatus.MALFORMED,
                        "official standards redirect did not contain a location",
                    )
                if redirect_count >= budget.max_redirects:
                    return _FetchFailure(
                        StandardsStatus.SOURCE_UNAVAILABLE,
                        "official standards redirect budget was exhausted",
                    )
                current = urljoin(response.url, location)
                continue
            if response.status in _ACCESS:
                return _FetchFailure(
                    StandardsStatus.ACCESS_REQUIRED,
                    "official standards source requires authorized access",
                )
            if response.status != 200:
                return _FetchFailure(
                    StandardsStatus.SOURCE_UNAVAILABLE,
                    "official standards source returned a non-success status",
                )
            media_type = _header(response, "content-type").split(";", 1)[0].strip().casefold()
            if media_type and media_type not in _HTML_MEDIA_TYPES:
                return _FetchFailure(
                    StandardsStatus.MALFORMED,
                    "official standards response is not HTML",
                )
            return response
        return _FetchFailure(
            StandardsStatus.SOURCE_UNAVAILABLE,
            "official standards redirect budget was exhausted",
        )


@dataclass(frozen=True, slots=True)
class _FetchFailure:
    status: StandardsStatus
    message: str


def _looks_like_standard_document(locator: str, standard_id: str | None) -> bool:
    return standard_id is not None or "/content/" in locator or "/db/content/v8std/src/" in locator


def _header(response: HttpResponse, name: str) -> str:
    target = name.casefold()
    for key, value in response.headers.items():
        if key.casefold() == target:
            return value
    return ""


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("standards cache timestamp must be timezone-aware")
    return parsed.astimezone(UTC)


def _with_stale_message(result: StandardsResult) -> StandardsResult:
    if result.status is not StandardsStatus.SUCCEEDED:
        return result
    return StandardsResult(
        result.status,
        snippets=result.snippets,
        message="using stale standards cache under explicit allow-stale policy",
        corpus_revision=result.corpus_revision,
        corpus_complete=result.corpus_complete,
    )


__all__ = [
    "OneCOfficialStandardsProvider",
    "StandardsFreshnessPolicy",
    "StandardsHttpTransport",
    "StandardsSyncOutcome",
]
