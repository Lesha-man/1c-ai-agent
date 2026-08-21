from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import stat
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar, cast

from agent._planner_documentation import (
    DocumentationDependencyError,
    DocumentationEvidenceError,
    PlannerDocumentationOperation,
    PlannerDocumentationRequest,
)
from agent.discovery import documentation_external_context
from agent.discovery.context_assembly import snippet_id
from agent.state import TaskState
from tools.onec import OperationControls
from tools.onec_docs import (
    DocumentationBudget,
    DocumentationReadRequest,
    DocumentationResult,
    DocumentationSearchRequest,
    DocumentationSnippet,
    DocumentationSource,
    DocumentationStatus,
    OfficialDocumentationProvider,
    normalize_platform_version,
)

from .onec_docs import OneCOfficialDocsProvider
from .runtime_platform_version import attest_onec_platform_version

_STATE_SCHEMA_VERSION = 1
_STATE_FILE = "official-documentation.json"
_DEFAULT_BUDGET = DocumentationBudget(result_limit=3, max_context_bytes=16 * 1024)
_MAX_PERSISTED_SNIPPETS = 8
_MAX_PERSISTED_CONTEXT_BYTES = 48 * 1024
_REPARSE_POINT = 0x400
_T = TypeVar("_T")


class RuntimeDocumentationService:
    """Task-owned exact-version official documentation cache for planner/repair use."""

    def __init__(
        self,
        *,
        task_dir: Path,
        onec_executable: Path,
        provider: OfficialDocumentationProvider | None = None,
        version_resolver: Callable[[Path], str] | None = None,
        budget: DocumentationBudget = _DEFAULT_BUDGET,
    ) -> None:
        self._path = task_dir / "evidence" / _STATE_FILE
        self._onec_executable = onec_executable
        self._provider = provider or OneCOfficialDocsProvider()
        self._version_resolver = version_resolver
        self._budget = budget
        self._resolved_version: str | None = None

    async def cached(
        self,
        controls: OperationControls,
    ) -> tuple[DocumentationSnippet, ...]:
        if not self._path.exists():
            return ()
        _raise_if_cancelled(controls)
        version = await self._resolve_version(controls)
        state = _load_state(self._path)
        try:
            _require_state_version(state, version)
        except DocumentationEvidenceError:
            _increment_metric(state, "wrong_version_rejections")
            _persist_state(self._path, state)
            raise
        snippets = _decode_snippets(state)
        if snippets:
            _increment_metric(state, "cache_hits")
            _persist_state(self._path, state)
        return snippets

    async def lookup(
        self,
        request: PlannerDocumentationRequest,
        controls: OperationControls,
    ) -> DocumentationResult:
        _raise_if_cancelled(controls)
        version = await self._resolve_version(controls)
        state = _load_or_new_state(self._path, version)
        try:
            _require_state_version(state, version)
        except DocumentationEvidenceError:
            _increment_metric(state, "wrong_version_rejections")
            _persist_state(self._path, state)
            raise

        signature = _request_signature(request)
        cached = _cached_result(state, signature)
        if cached is not None:
            _increment_metric(state, "cache_hits")
            _persist_state(self._path, state)
            return DocumentationResult(DocumentationStatus.SUCCEEDED, version, cached)

        persisted = _decode_snippets(state)
        if request.operation is PlannerDocumentationOperation.READ:
            locator = cast(str, request.locator)
            known = {item.canonical_locator for item in persisted}
            if locator not in known:
                raise DocumentationEvidenceError(
                    "documentation read locator was not returned by accepted task evidence"
                )
            metric = "reads"
        else:
            metric = "searches"

        try:
            if request.operation is PlannerDocumentationOperation.READ:
                operation_budget = _bounded_budget(self._budget, controls)
            else:
                operation_budget = _bounded_search_budget(
                    self._budget,
                    controls,
                    persisted,
                )
        except TimeoutError:
            _increment_metric(state, "unavailable_no_result")
            _persist_state(self._path, state)
            return DocumentationResult(
                DocumentationStatus.TIMEOUT,
                version,
                message="official documentation deadline expired before lookup",
            )

        _increment_metric(state, metric)
        if request.operation is PlannerDocumentationOperation.READ:
            operation = self._provider.read(
                DocumentationReadRequest(
                    locator=cast(str, request.locator),
                    requested_version=version,
                    budget=operation_budget,
                )
            )
        else:
            operation = self._provider.search(
                DocumentationSearchRequest(
                    query=cast(str, request.query),
                    requested_version=version,
                    budget=operation_budget,
                )
            )

        try:
            result = await _await_with_controls(
                operation,
                controls,
                max_seconds=operation_budget.timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            _increment_metric(state, "unavailable_no_result")
            _persist_state(self._path, state)
            return DocumentationResult(
                DocumentationStatus.TIMEOUT,
                version,
                message="official documentation lookup exceeded the runtime deadline",
            )

        _raise_if_cancelled(controls)
        if result.requested_version != version:
            _increment_metric(state, "wrong_version_rejections")
            _persist_state(self._path, state)
            return DocumentationResult(
                DocumentationStatus.VERSION_AMBIGUOUS,
                version,
                message="documentation provider returned evidence for a different platform version",
            )
        if result.status is not DocumentationStatus.SUCCEEDED:
            _increment_metric(state, "unavailable_no_result")
            _persist_state(self._path, state)
            return result

        try:
            accepted = _dedupe_snippets(result.snippets, version)
        except DocumentationEvidenceError as exc:
            _increment_metric(state, "unavailable_no_result")
            _persist_state(self._path, state)
            return DocumentationResult(
                DocumentationStatus.MALFORMED,
                version,
                message=str(exc),
            )
        if not accepted:
            _increment_metric(state, "unavailable_no_result")
            _persist_state(self._path, state)
            return DocumentationResult(
                DocumentationStatus.NO_RESULT,
                version,
                message="official documentation returned no acceptable exact-version evidence",
            )

        existing = {item.content_sha256: item for item in persisted}
        new_evidence = tuple(item for item in accepted if item.content_sha256 not in existing)
        if new_evidence:
            total_snippets = len(existing) + len(new_evidence)
            total_bytes = sum(len(item.text.encode("utf-8")) for item in existing.values()) + sum(
                len(item.text.encode("utf-8")) for item in new_evidence
            )
            if (
                total_snippets > _MAX_PERSISTED_SNIPPETS
                or total_bytes > _MAX_PERSISTED_CONTEXT_BYTES
            ):
                _increment_metric(state, "unavailable_no_result")
                _persist_state(self._path, state)
                raise DocumentationEvidenceError(
                    "task official documentation cache budget is exhausted"
                )
            _merge_snippets(state, new_evidence)
            _increment_metric(state, "accepted_snippets", len(new_evidence))
            _increment_metric(
                state,
                "accepted_context_bytes",
                sum(len(item.text.encode("utf-8")) for item in new_evidence),
            )

        cache = cast(dict[str, object], state["cached_results"])
        cache[signature] = [item.content_sha256 for item in accepted]
        _persist_state(self._path, state)
        return DocumentationResult(DocumentationStatus.SUCCEEDED, version, accepted)

    def report_payload(self, state: TaskState) -> dict[str, object] | None:
        if not self._path.exists():
            return None
        payload = _load_state(self._path)
        snippets = _decode_snippets(payload)
        revision_ids = {
            evidence_id
            for revision in state.plan_revisions
            for evidence_id in revision.evidence_ids
        }
        evidence: list[dict[str, object]] = []
        for item in snippets:
            external = documentation_external_context(
                item,
                reason="planner-requested exact-version official 1C platform evidence",
            )
            evidence_id = snippet_id(external.provenance, external.text)
            evidence.append(
                {
                    "evidence_id": evidence_id,
                    "source": item.source.value,
                    "requested_version": item.requested_version,
                    "resolved_version": item.resolved_version,
                    "canonical_locator": item.canonical_locator,
                    "section": item.section,
                    "retrieved_at": item.retrieved_at,
                    "content_sha256": item.content_sha256,
                    "truncated": item.truncated,
                    "materially_used_by_plan": evidence_id in revision_ids,
                }
            )
        metrics = cast(dict[str, object], payload["metrics"])
        return {
            "schema_version": _STATE_SCHEMA_VERSION,
            "requested_version": payload["platform_version"],
            "searches": metrics["searches"],
            "reads": metrics["reads"],
            "accepted_snippets": metrics["accepted_snippets"],
            "accepted_context_bytes": metrics["accepted_context_bytes"],
            "cache_hits": metrics["cache_hits"],
            "wrong_version_rejections": metrics["wrong_version_rejections"],
            "unavailable_no_result": metrics["unavailable_no_result"],
            "evidence": evidence,
        }

    async def _resolve_version(self, controls: OperationControls) -> str:
        if self._resolved_version is None:
            try:
                if self._version_resolver is None:
                    value = await attest_onec_platform_version(
                        self._onec_executable,
                        controls,
                    )
                else:
                    _raise_if_cancelled(controls)
                    value = self._version_resolver(self._onec_executable)
                    _raise_if_cancelled(controls)
                self._resolved_version = normalize_platform_version(value)
            except asyncio.CancelledError:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                raise DocumentationDependencyError(
                    "cannot attest the configured 1C platform version for official documentation"
                ) from exc
        return self._resolved_version


def _new_state(version: str) -> dict[str, object]:
    return {
        "schema_version": _STATE_SCHEMA_VERSION,
        "platform_version": version,
        "snippets": [],
        "cached_results": {},
        "metrics": {
            "searches": 0,
            "reads": 0,
            "accepted_snippets": 0,
            "accepted_context_bytes": 0,
            "cache_hits": 0,
            "wrong_version_rejections": 0,
            "unavailable_no_result": 0,
        },
    }


def _load_or_new_state(path: Path, version: str) -> dict[str, object]:
    return _load_state(path) if path.exists() else _new_state(version)


def _load_state(path: Path) -> dict[str, object]:
    _require_real_file(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DocumentationEvidenceError("persisted documentation evidence is invalid") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != _STATE_SCHEMA_VERSION:
        raise DocumentationEvidenceError("unsupported documentation evidence schema")
    version = raw.get("platform_version")
    snippets = raw.get("snippets")
    cache = raw.get("cached_results")
    metrics = raw.get("metrics")
    if not isinstance(version, str):
        raise DocumentationEvidenceError("persisted documentation version is invalid")
    try:
        normalize_platform_version(version)
    except ValueError as exc:
        raise DocumentationEvidenceError("persisted documentation version is invalid") from exc
    if (
        not isinstance(snippets, list)
        or not isinstance(cache, dict)
        or not isinstance(metrics, dict)
    ):
        raise DocumentationEvidenceError("persisted documentation state is malformed")
    expected_metrics = {
        "searches",
        "reads",
        "accepted_snippets",
        "accepted_context_bytes",
        "cache_hits",
        "wrong_version_rejections",
        "unavailable_no_result",
    }
    if set(metrics) != expected_metrics or any(
        isinstance(value, bool) or not isinstance(value, int) or value < 0
        for value in metrics.values()
    ):
        raise DocumentationEvidenceError("persisted documentation metrics are malformed")
    decoded = _decode_snippets(raw)
    known_hashes = {item.content_sha256 for item in decoded}
    if len(known_hashes) != len(decoded):
        raise DocumentationEvidenceError("persisted documentation evidence contains duplicates")
    if (
        len(decoded) > _MAX_PERSISTED_SNIPPETS
        or sum(len(item.text.encode("utf-8")) for item in decoded) > _MAX_PERSISTED_CONTEXT_BYTES
    ):
        raise DocumentationEvidenceError("persisted documentation evidence exceeds task budget")
    if any(
        not isinstance(key, str)
        or not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or item not in known_hashes for item in value)
        for key, value in cache.items()
    ):
        raise DocumentationEvidenceError("persisted documentation cache is malformed")
    return cast(dict[str, object], raw)


def _persist_state(path: Path, state: Mapping[str, object]) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    _require_real_directory(parent)
    if path.exists() or path.is_symlink():
        _require_real_file(path)
    encoded = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(
        "utf-8"
    )
    temp = parent / f".{_STATE_FILE}.{secrets.token_hex(8)}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _require_state_version(state: Mapping[str, object], version: str) -> None:
    if state.get("platform_version") != version:
        raise DocumentationEvidenceError(
            "resume would change accepted official documentation platform version"
        )


def _decode_snippets(state: Mapping[str, object]) -> tuple[DocumentationSnippet, ...]:
    raw = state.get("snippets")
    if not isinstance(raw, list):
        raise DocumentationEvidenceError("persisted documentation snippets are malformed")
    result: list[DocumentationSnippet] = []
    for item in raw:
        if not isinstance(item, dict):
            raise DocumentationEvidenceError("persisted documentation snippet is malformed")
        truncated = item.get("truncated", False)
        if not isinstance(truncated, bool):
            raise DocumentationEvidenceError("persisted documentation truncated flag is malformed")
        try:
            source = DocumentationSource(str(item["source"]))
            locator = str(item["canonical_locator"])
            _require_official_locator(locator, source)
            snippet = DocumentationSnippet(
                title=str(item["title"]),
                section=str(item["section"]),
                text=str(item["text"]),
                canonical_locator=locator,
                source=source,
                requested_version=str(item["requested_version"]),
                resolved_version=str(item["resolved_version"]),
                retrieved_at=str(item["retrieved_at"]),
                content_sha256=str(item["content_sha256"]),
                truncated=truncated,
            )
            _require_content_hash(snippet)
            result.append(snippet)
        except (KeyError, TypeError, ValueError) as exc:
            raise DocumentationEvidenceError(
                "persisted documentation snippet is malformed"
            ) from exc
    return tuple(result)


def _dedupe_snippets(
    snippets: tuple[DocumentationSnippet, ...],
    version: str,
) -> tuple[DocumentationSnippet, ...]:
    accepted: list[DocumentationSnippet] = []
    seen_hashes: set[str] = set()
    for item in sorted(
        snippets,
        key=lambda value: (
            value.content_sha256,
            value.source.value,
            value.canonical_locator,
            value.section,
        ),
    ):
        if item.requested_version != version or item.resolved_version != version:
            continue
        _require_official_locator(item.canonical_locator, item.source)
        _require_content_hash(item)
        if item.content_sha256 in seen_hashes:
            continue
        seen_hashes.add(item.content_sha256)
        accepted.append(item)
    return tuple(accepted)


def _merge_snippets(state: dict[str, object], snippets: tuple[DocumentationSnippet, ...]) -> None:
    raw = cast(list[object], state["snippets"])
    for item in snippets:
        raw.append(_snippet_payload(item))


def _snippet_payload(item: DocumentationSnippet) -> dict[str, object]:
    _require_official_locator(item.canonical_locator, item.source)
    _require_content_hash(item)
    return {
        "title": item.title,
        "section": item.section,
        "text": item.text,
        "canonical_locator": item.canonical_locator,
        "source": item.source.value,
        "requested_version": item.requested_version,
        "resolved_version": item.resolved_version,
        "retrieved_at": item.retrieved_at,
        "content_sha256": item.content_sha256,
        "truncated": item.truncated,
    }


def _cached_result(
    state: Mapping[str, object],
    signature: str,
) -> tuple[DocumentationSnippet, ...] | None:
    cache = cast(dict[str, object], state["cached_results"])
    hashes = cache.get(signature)
    if not isinstance(hashes, list):
        return None
    by_hash = {item.content_sha256: item for item in _decode_snippets(state)}
    try:
        result = tuple(by_hash[cast(str, digest)] for digest in hashes)
    except KeyError as exc:
        raise DocumentationEvidenceError(
            "persisted documentation cache references missing evidence"
        ) from exc
    return result or None


def _request_signature(request: PlannerDocumentationRequest) -> str:
    payload = {
        "operation": request.operation.value,
        "query": request.query,
        "locator": request.locator,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _increment_metric(state: dict[str, object], name: str, amount: int = 1) -> None:
    metrics = cast(dict[str, object], state["metrics"])
    current = metrics.get(name)
    if isinstance(current, bool) or not isinstance(current, int):
        raise DocumentationEvidenceError("persisted documentation metric is malformed")
    metrics[name] = current + amount


def _bounded_search_budget(
    budget: DocumentationBudget,
    controls: OperationControls,
    persisted: tuple[DocumentationSnippet, ...],
) -> DocumentationBudget:
    existing = {item.content_sha256: item for item in persisted}
    remaining_slots = _MAX_PERSISTED_SNIPPETS - len(existing)
    used_bytes = sum(len(item.text.encode("utf-8")) for item in existing.values())
    remaining_bytes = _MAX_PERSISTED_CONTEXT_BYTES - used_bytes
    if remaining_slots <= 0 or remaining_bytes < 512:
        raise DocumentationEvidenceError("task official documentation cache budget is exhausted")
    bounded = _bounded_budget(budget, controls)
    return DocumentationBudget(
        result_limit=min(bounded.result_limit, remaining_slots),
        max_context_bytes=min(bounded.max_context_bytes, remaining_bytes),
        max_response_bytes=bounded.max_response_bytes,
        timeout_seconds=bounded.timeout_seconds,
        max_redirects=bounded.max_redirects,
        max_concurrency=bounded.max_concurrency,
    )


def _bounded_budget(
    budget: DocumentationBudget,
    controls: OperationControls,
) -> DocumentationBudget:
    timeout = budget.timeout_seconds
    if controls.timeout_seconds is not None:
        timeout = min(timeout, controls.timeout_seconds)
    if controls.deadline is not None:
        remaining = (controls.deadline - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise TimeoutError("documentation deadline expired")
        timeout = min(timeout, remaining)
    if timeout <= 0:
        raise TimeoutError("documentation timeout expired")
    return DocumentationBudget(
        result_limit=budget.result_limit,
        max_context_bytes=budget.max_context_bytes,
        max_response_bytes=budget.max_response_bytes,
        timeout_seconds=max(0.001, timeout),
        max_redirects=budget.max_redirects,
        max_concurrency=budget.max_concurrency,
    )


async def _await_with_controls(
    operation: Awaitable[_T],
    controls: OperationControls,
    *,
    max_seconds: float,
) -> _T:
    _raise_if_cancelled(controls)
    task = asyncio.ensure_future(operation)
    started = time.monotonic()
    try:
        while True:
            _raise_if_cancelled(controls)
            remaining_timeout = max_seconds - (time.monotonic() - started)
            if remaining_timeout <= 0:
                raise TimeoutError("documentation timeout expired")
            poll = min(0.05, remaining_timeout)
            if controls.deadline is not None:
                remaining_deadline = (controls.deadline - datetime.now(UTC)).total_seconds()
                if remaining_deadline <= 0:
                    raise TimeoutError("documentation deadline expired")
                poll = min(poll, remaining_deadline)
            done, _ = await asyncio.wait((task,), timeout=poll)
            if done:
                return task.result()
    except BaseException:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        raise


def _raise_if_cancelled(controls: OperationControls) -> None:
    if controls.cancellation is not None and controls.cancellation.is_cancelled:
        raise asyncio.CancelledError


def _require_content_hash(item: DocumentationSnippet) -> None:
    digest = hashlib.sha256(item.text.encode("utf-8")).hexdigest()
    if digest != item.content_sha256:
        raise DocumentationEvidenceError("documentation content hash does not match its text")


def _require_official_locator(locator: str, source: DocumentationSource) -> None:
    prefix = {
        DocumentationSource.ITS: "https://its.1c.ru/",
        DocumentationSource.ONEC_DN: "https://1c-dn.com/",
    }[source]
    if not locator.startswith(prefix):
        raise DocumentationEvidenceError(
            "documentation locator does not match its repository-approved official source"
        )


def _require_real_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise DocumentationEvidenceError("documentation evidence directory is unavailable") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise DocumentationEvidenceError(
            "documentation evidence directory must be a real directory"
        )


def _require_real_file(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise DocumentationEvidenceError("documentation evidence file is unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise DocumentationEvidenceError("documentation evidence must be a real file")


__all__ = [
    "RuntimeDocumentationService",
    "attest_onec_platform_version",
]
