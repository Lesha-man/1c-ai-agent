from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from http.client import HTTPException
from time import monotonic
from urllib.error import URLError
from urllib.parse import urljoin

from tools.onec_docs import (
    DocumentationBudget,
    DocumentationReadRequest,
    DocumentationResult,
    DocumentationSearchRequest,
    DocumentationSnippet,
    DocumentationStatus,
)

from .html_extract import (
    bound_utf8,
    looks_like_authentication_page,
    match_score,
    parse_page,
    query_terms,
    relevant_excerpt,
)
from .http import DocumentationHttpTransport, HttpResponse, UrllibDocumentationTransport
from .source import (
    SourceSpec,
    authentication_required_locator,
    locator_allowed,
    resolved_version,
    source_specs,
    spec_for_locator,
)

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_ACCESS = frozenset({401, 403, 407})
_MAX_LABEL_CHARS = 512


class OneCOfficialDocsProvider:
    """Bounded provider for explicitly approved versioned official 1C documentation."""

    def __init__(
        self,
        transport: DocumentationHttpTransport | None = None,
        *,
        cache_entries: int = 64,
        cache_ttl_seconds: float = 300.0,
    ) -> None:
        if not 1 <= cache_entries <= 512 or not 0 < cache_ttl_seconds <= 3600:
            raise ValueError("documentation cache settings are outside the supported range")
        self._transport = transport or UrllibDocumentationTransport()
        self._cache_entries = cache_entries
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[
            tuple[str, str, str], tuple[float, int, DocumentationSnippet]
        ] = {}
        self._aliases: dict[tuple[str, str], tuple[str, str, str]] = {}

    async def search(self, request: DocumentationSearchRequest) -> DocumentationResult:
        specs = source_specs(request.requested_version, request.source_policy.sources)
        if not specs:
            return _failure(
                DocumentationStatus.VERSION_UNAVAILABLE,
                request.requested_version,
                "no approved official source family is configured for the requested version",
            )
        semaphore = asyncio.Semaphore(request.budget.max_concurrency)

        async def get_root(
            spec: SourceSpec, root: str
        ) -> tuple[SourceSpec, HttpResponse] | DocumentationResult:
            async with semaphore:
                fetched = await self._fetch(root, spec, request.budget)
            return fetched if isinstance(fetched, DocumentationResult) else (spec, fetched)

        roots = await asyncio.gather(
            *(get_root(spec, root) for spec in specs for root in spec.roots)
        )
        terms = query_terms(request.query)
        source_rank = {
            source: index for index, source in enumerate(request.source_policy.sources)
        }
        matches: list[tuple[int, int, SourceSpec, str]] = []
        failures: list[DocumentationResult] = []
        successful_roots = 0
        for item in roots:
            if isinstance(item, DocumentationResult):
                failures.append(item)
                continue
            spec, response = item
            page = parse_page(response.body)
            if looks_like_authentication_page(page):
                failures.append(
                    _failure(
                        DocumentationStatus.ACCESS_REQUIRED,
                        request.requested_version,
                        "official documentation root returned an authentication page",
                    )
                )
                continue
            successful_roots += 1
            for href, label in page.links:
                locator = _safe_join(response.url, href)
                if locator is None:
                    continue
                score = match_score(label, terms)
                if score and locator_allowed(locator, spec):
                    matches.append((score, source_rank[spec.source], spec, locator))
        matches.sort(key=lambda item: (-item[0], item[1], item[3]))
        selected: list[tuple[SourceSpec, str]] = []
        seen: set[str] = set()
        for _, _, spec, locator in matches:
            if locator not in seen:
                seen.add(locator)
                selected.append((spec, locator))
            if len(selected) >= request.budget.result_limit:
                break
        if not selected:
            if successful_roots == 0 and failures:
                return _preferred_root_failure(failures, request.requested_version)
            return _failure(
                DocumentationStatus.NO_RESULT,
                request.requested_version,
                "approved official roots contained no bounded query match",
            )

        snippets: list[DocumentationSnippet] = []
        read_failures: list[DocumentationResult] = []
        remaining = request.budget.max_context_bytes
        for spec, locator in selected:
            result = await self._read_locator(
                locator,
                spec,
                request.requested_version,
                request.budget,
                request.query,
            )
            if result.status is not DocumentationStatus.SUCCEEDED:
                read_failures.append(result)
                continue
            snippet = result.snippets[0]
            text, truncated = bound_utf8(snippet.text, remaining)
            if not text:
                break
            snippets.append(_with_text(snippet, text, snippet.truncated or truncated))
            remaining -= len(text.encode("utf-8"))
            if remaining <= 0:
                break
        if not snippets:
            if read_failures:
                return _preferred_failure(read_failures, request.requested_version)
            return _failure(
                DocumentationStatus.NO_RESULT,
                request.requested_version,
                "matched locators did not yield accepted exact-version content",
            )
        return DocumentationResult(
            DocumentationStatus.SUCCEEDED,
            request.requested_version,
            tuple(snippets),
        )

    async def read(self, request: DocumentationReadRequest) -> DocumentationResult:
        spec = spec_for_locator(
            request.locator,
            request.requested_version,
            request.source_policy.sources,
        )
        if spec is None:
            return _failure(
                DocumentationStatus.UNSUPPORTED_SOURCE,
                request.requested_version,
                "locator is outside approved exact-version official source families",
            )
        return await self._read_locator(
            request.locator,
            spec,
            request.requested_version,
            request.budget,
            None,
        )

    async def _read_locator(
        self,
        locator: str,
        spec: SourceSpec,
        version: str,
        budget: DocumentationBudget,
        query: str | None,
    ) -> DocumentationResult:
        if query is None:
            cached = self._cached(locator, version, budget.max_context_bytes)
            if cached is not None:
                text, truncated = bound_utf8(cached.text, budget.max_context_bytes)
                return DocumentationResult(
                    DocumentationStatus.SUCCEEDED,
                    version,
                    (_with_text(cached, text, cached.truncated or truncated),),
                )
        fetched = await self._fetch(locator, spec, budget)
        if isinstance(fetched, DocumentationResult):
            return fetched

        page = parse_page(fetched.body)
        if looks_like_authentication_page(page):
            return _failure(
                DocumentationStatus.ACCESS_REQUIRED,
                version,
                "official documentation locator returned an authentication page",
            )
        resolved = resolved_version(fetched.url, fetched.body)
        if resolved is None:
            return _failure(
                DocumentationStatus.VERSION_AMBIGUOUS,
                version,
                "official page did not uniquely prove a platform version",
            )
        if resolved != version:
            return _failure(
                DocumentationStatus.VERSION_UNAVAILABLE,
                version,
                f"official page resolved to platform {resolved}, not requested {version}",
            )
        excerpt, excerpt_truncated = relevant_excerpt(
            page.text, query, budget.max_context_bytes
        )
        text, second_truncation = bound_utf8(excerpt, budget.max_context_bytes)
        if not text:
            return _failure(
                DocumentationStatus.MALFORMED,
                version,
                "page contained no readable text",
            )
        truncated = excerpt_truncated or second_truncation
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        title = _bounded_label(page.title, text[:160])
        section = _bounded_label(page.headings[0] if page.headings else page.title, title)
        snippet = DocumentationSnippet(
            title=title,
            section=section,
            text=text,
            canonical_locator=fetched.url,
            source=spec.source,
            requested_version=version,
            resolved_version=resolved,
            retrieved_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            content_sha256=digest,
            truncated=truncated,
        )
        if query is None:
            self._store(locator, snippet, budget.max_context_bytes)
            self._store(fetched.url, snippet, budget.max_context_bytes)
        return DocumentationResult(DocumentationStatus.SUCCEEDED, version, (snippet,))

    async def _fetch(
        self,
        locator: str,
        spec: SourceSpec,
        budget: DocumentationBudget,
    ) -> HttpResponse | DocumentationResult:
        current = locator
        for redirect_index in range(budget.max_redirects + 1):
            if not locator_allowed(current, spec):
                return _failure(
                    DocumentationStatus.UNSUPPORTED_SOURCE,
                    spec.version,
                    "redirect left the approved official versioned source family",
                )
            try:
                response = await asyncio.wait_for(
                    self._transport.get(
                        current,
                        timeout_seconds=budget.timeout_seconds,
                        max_bytes=budget.max_response_bytes,
                    ),
                    timeout=budget.timeout_seconds + 1,
                )
            except TimeoutError:
                return _failure(
                    DocumentationStatus.TIMEOUT,
                    spec.version,
                    "request timed out",
                )
            except HTTPException as exc:
                return _failure(
                    DocumentationStatus.MALFORMED,
                    spec.version,
                    f"malformed HTTP response: {exc}",
                )
            except (URLError, OSError) as exc:
                return _failure(
                    DocumentationStatus.NETWORK_FAILURE,
                    spec.version,
                    f"official documentation request failed: {exc}",
                )
            except ValueError as exc:
                return _failure(DocumentationStatus.MALFORMED, spec.version, str(exc))
            if response.status in _ACCESS:
                return _failure(
                    DocumentationStatus.ACCESS_REQUIRED,
                    spec.version,
                    "access required",
                )
            if response.status == 408:
                return _failure(
                    DocumentationStatus.TIMEOUT,
                    spec.version,
                    "official source returned HTTP 408 request timeout",
                )
            if response.status == 429:
                return _failure(
                    DocumentationStatus.SOURCE_UNAVAILABLE,
                    spec.version,
                    "official source throttled the request with HTTP 429",
                )
            if response.status in _REDIRECTS:
                location = _header(response, "location")
                if not location or redirect_index >= budget.max_redirects:
                    return _failure(
                        DocumentationStatus.MALFORMED,
                        spec.version,
                        "redirect chain is malformed or too long",
                    )
                target = _safe_join(current, location)
                if target is None:
                    return _failure(
                        DocumentationStatus.UNSUPPORTED_SOURCE,
                        spec.version,
                        "redirect target is malformed",
                    )
                if authentication_required_locator(target):
                    return _failure(
                        DocumentationStatus.ACCESS_REQUIRED,
                        spec.version,
                        "official documentation redirected to authentication",
                    )
                if not locator_allowed(target, spec):
                    return _failure(
                        DocumentationStatus.UNSUPPORTED_SOURCE,
                        spec.version,
                        "redirect left the approved official versioned source family",
                    )
                current = target
                continue
            if response.status >= 500:
                return _failure(
                    DocumentationStatus.SOURCE_UNAVAILABLE,
                    spec.version,
                    f"official source returned HTTP {response.status}",
                )
            if response.status >= 400:
                return _failure(
                    DocumentationStatus.NO_RESULT,
                    spec.version,
                    f"official locator returned HTTP {response.status}",
                )
            final_url = response.url or current
            if not locator_allowed(final_url, spec):
                return _failure(
                    DocumentationStatus.UNSUPPORTED_SOURCE,
                    spec.version,
                    "transport final URL left the approved source family",
                )
            return HttpResponse(final_url, response.status, response.headers, response.body)
        raise AssertionError("unreachable redirect loop")

    def _cached(
        self,
        locator: str,
        version: str,
        requested_context_bytes: int,
    ) -> DocumentationSnippet | None:
        key = self._aliases.get((locator, version))
        if key is None:
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        cached_at, cached_budget, snippet = entry
        if monotonic() - cached_at > self._cache_ttl:
            self._cache.pop(key, None)
            self._aliases.pop((locator, version), None)
            return None
        if snippet.truncated and requested_context_bytes > cached_budget:
            return None
        return snippet

    def _store(
        self,
        locator: str,
        snippet: DocumentationSnippet,
        context_budget: int,
    ) -> None:
        key = (locator, snippet.resolved_version, snippet.content_sha256)
        self._cache[key] = (monotonic(), context_budget, snippet)
        self._aliases[(locator, snippet.resolved_version)] = key
        while len(self._cache) > self._cache_entries:
            oldest = next(iter(self._cache))
            self._cache.pop(oldest, None)
            for alias, target in tuple(self._aliases.items()):
                if target == oldest:
                    self._aliases.pop(alias, None)


def _with_text(
    snippet: DocumentationSnippet,
    text: str,
    truncated: bool,
) -> DocumentationSnippet:
    return DocumentationSnippet(
        snippet.title,
        snippet.section,
        text,
        snippet.canonical_locator,
        snippet.source,
        snippet.requested_version,
        snippet.resolved_version,
        snippet.retrieved_at,
        hashlib.sha256(text.encode("utf-8")).hexdigest(),
        truncated,
    )


def _bounded_label(value: str, fallback: str) -> str:
    bounded = value.strip()[:_MAX_LABEL_CHARS].strip()
    if bounded:
        return bounded
    return fallback.strip()[:_MAX_LABEL_CHARS].strip()


def _safe_join(base: str, target: str) -> str | None:
    try:
        return urljoin(base, target)
    except ValueError:
        return None


def _header(response: HttpResponse, name: str) -> str | None:
    return next(
        (value for key, value in response.headers.items() if key.casefold() == name.casefold()),
        None,
    )


def _failure(
    status: DocumentationStatus,
    version: str,
    message: str,
) -> DocumentationResult:
    return DocumentationResult(status, version, message=message)


def _preferred_root_failure(
    failures: list[DocumentationResult],
    version: str,
) -> DocumentationResult:
    if failures and all(item.status is DocumentationStatus.NO_RESULT for item in failures):
        return _failure(
            DocumentationStatus.VERSION_UNAVAILABLE,
            version,
            "requested platform documentation family was unavailable at every approved root",
        )
    return _preferred_failure(failures, version)


def _preferred_failure(
    failures: list[DocumentationResult],
    version: str,
) -> DocumentationResult:
    for status in (
        DocumentationStatus.ACCESS_REQUIRED,
        DocumentationStatus.VERSION_UNAVAILABLE,
        DocumentationStatus.VERSION_AMBIGUOUS,
        DocumentationStatus.TIMEOUT,
        DocumentationStatus.NETWORK_FAILURE,
        DocumentationStatus.SOURCE_UNAVAILABLE,
        DocumentationStatus.MALFORMED,
        DocumentationStatus.UNSUPPORTED_SOURCE,
        DocumentationStatus.NO_RESULT,
    ):
        match = next((item for item in failures if item.status is status), None)
        if match is not None:
            return _failure(status, version, match.message)
    return _failure(
        DocumentationStatus.SOURCE_UNAVAILABLE,
        version,
        "all approved sources failed",
    )


__all__ = ["OneCOfficialDocsProvider"]
