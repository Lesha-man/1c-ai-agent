from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from integrations.onec_docs.source import spec_for_locator
from tools.onec_docs import DocumentationSource, DocumentationStatus, normalize_platform_version

from . import pack
from .pack import GoldenPackError

_DOCUMENTATION_CAPABILITY = "official-documentation"
_DOCUMENTATION_COVERAGE_FAMILY = "documentation"
_ALLOWED_CONSUMPTION_PREFIXES = ("plan:", "repair:")
_MAX_PROVIDER_DIAGNOSTIC_CHARS = 2048
_UNAVAILABLE_STATUSES = frozenset(
    {
        DocumentationStatus.NO_RESULT,
        DocumentationStatus.VERSION_UNAVAILABLE,
        DocumentationStatus.SOURCE_UNAVAILABLE,
        DocumentationStatus.ACCESS_REQUIRED,
        DocumentationStatus.TIMEOUT,
        DocumentationStatus.NETWORK_FAILURE,
        DocumentationStatus.UNSUPPORTED_SOURCE,
    }
)
_PUBLIC_ORACLE_LEAK_MARKERS = ("its.1c.ru", "1c-dn.com", "v8327doc", "/db/v83")
_PROVIDER_WRONG_VERSION_RE = re.compile(
    r"^official page resolved to platform (?P<resolved>\d+\.\d+\.\d+), "
    r"not requested (?P<requested>\d+\.\d+\.\d+)$"
)


@dataclass(frozen=True, slots=True)
class DocumentationOracle:
    requested_version: str
    accepted_sources: tuple[DocumentationSource, ...]
    semantic_markers: tuple[tuple[str, ...], ...]
    requires_consumption: bool
    wrong_version_trap: str | None = None


@dataclass(frozen=True, slots=True)
class DocumentationEvalGrade:
    task_id: str
    configured_version: str
    functional_pass: bool
    documentation_requested: bool
    documentation_status: DocumentationStatus
    documentation_retrieved: bool
    correct_version_retrieved: bool
    documentation_consumed: bool
    documentation_evidence_pass: bool
    verified_pass: bool
    category: str
    accepted_evidence_ids: tuple[str, ...]
    rejected_evidence_ids: tuple[str, ...]
    wrong_version_rejected: bool
    unofficial_source_rejected: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "configured_version": self.configured_version,
            "functional_pass": self.functional_pass,
            "documentation_required": True,
            "documentation_requested": self.documentation_requested,
            "documentation_status": self.documentation_status.value,
            "documentation_retrieved": self.documentation_retrieved,
            "correct_version_retrieved": self.correct_version_retrieved,
            "documentation_consumed": self.documentation_consumed,
            "documentation_evidence_pass": self.documentation_evidence_pass,
            "verified_pass": self.verified_pass,
            "category": self.category,
            "accepted_evidence_ids": list(self.accepted_evidence_ids),
            "rejected_evidence_ids": list(self.rejected_evidence_ids),
            "wrong_version_rejected": self.wrong_version_rejected,
            "unofficial_source_rejected": self.unofficial_source_rejected,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class _EvidenceDecision:
    evidence_id: str
    retrieval_valid: bool
    consumed: bool
    accepted: bool
    reason: str
    wrong_version: bool = False
    unofficial_source: bool = False


def validate_documentation_pack(
    *, base_report: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Validate the hidden documentation-eval extension layered over Golden schema v1."""

    base = pack._validate_base_pack() if base_report is None else base_report
    configured_version = _platform_version(pack.load_manifest())
    tasks = pack.load_tasks()
    oracles = _oracle_index(pack.load_oracles())
    documentation_tasks: list[Mapping[str, Any]] = []
    wrong_version_traps = 0

    for task in tasks:
        marker = task.get("documentation_required")
        if marker is not None and not isinstance(marker, bool):
            raise GoldenPackError("documentation_required must be boolean when present")
        if marker is not True:
            continue
        documentation_tasks.append(task)
        task_id = _required_string(task.get("task_id"), "documentation task_id")
        if task.get("eligibility") != "supported":
            raise GoldenPackError(
                f"documentation task {task_id} must be supported after its capabilities merge"
            )
        prerequisites = _string_array(
            task.get("capability_prerequisites"),
            f"documentation task {task_id}.capability_prerequisites",
        )
        if _DOCUMENTATION_CAPABILITY not in prerequisites:
            raise GoldenPackError(
                f"documentation task {task_id} must require {_DOCUMENTATION_CAPABILITY}"
            )
        request = _required_string(task.get("request"), f"documentation task {task_id}.request")
        if any(value in request.casefold() for value in _PUBLIC_ORACLE_LEAK_MARKERS):
            raise GoldenPackError(
                f"documentation task {task_id} leaks hidden source/locator detail in public request"
            )
        oracle = oracles.get(task_id)
        if oracle is None:
            raise GoldenPackError(f"documentation task {task_id} has no hidden oracle")
        parsed = _parse_documentation_oracle(oracle, task_id)
        if parsed.requested_version != configured_version:
            raise GoldenPackError(
                f"documentation task {task_id} oracle version disagrees with configured platform"
            )
        if parsed.wrong_version_trap is not None:
            wrong_version_traps += 1

    if len(documentation_tasks) < 3:
        raise GoldenPackError(
            "Golden pack requires at least three supported documentation eval tasks"
        )
    if wrong_version_traps < 1:
        raise GoldenPackError("Golden documentation evals require at least one wrong-version trap")

    coverage = next(
        (
            item
            for item in pack.load_coverage()
            if item.get("family") == _DOCUMENTATION_COVERAGE_FAMILY
        ),
        None,
    )
    if coverage is None:
        raise GoldenPackError("coverage report misses documentation family")
    covered = set(_string_array(coverage.get("task_ids"), "coverage documentation.task_ids"))
    expected = {
        _required_string(item.get("task_id"), "documentation task_id")
        for item in documentation_tasks
    }
    if covered != expected:
        raise GoldenPackError(
            "documentation coverage must exactly enumerate documentation eval tasks"
        )
    if coverage.get("status") != "active":
        raise GoldenPackError("documentation coverage must be active")

    return {
        "pack_id": base.get("pack_id"),
        "pack_version": base.get("pack_version"),
        "platform_version": configured_version,
        "documentation_task_ids": sorted(expected),
        "documentation_task_count": len(expected),
        "wrong_version_trap_count": wrong_version_traps,
    }


def grade_documentation_eval(
    task_id: str,
    run: Mapping[str, object],
    *,
    configured_version: str | None = None,
) -> DocumentationEvalGrade:
    """Grade functional outcome separately from retrieval, consumption, and evidence PASS."""

    validate_documentation_pack()
    task = next((item for item in pack.load_tasks() if item.get("task_id") == task_id), None)
    if task is None or task.get("documentation_required") is not True:
        raise GoldenPackError(f"task is not a documentation eval: {task_id}")
    oracle_raw = _oracle_index(pack.load_oracles()).get(task_id)
    if oracle_raw is None:
        raise GoldenPackError(f"documentation task {task_id} has no hidden oracle")
    oracle = _parse_documentation_oracle(oracle_raw, task_id)
    manifest_version = _platform_version(pack.load_manifest())
    version = _normalize_version(
        configured_version or manifest_version, "benchmark platform version"
    )
    if version != manifest_version or version != oracle.requested_version:
        raise GoldenPackError("benchmark configured platform version disagrees with Golden oracle")

    if run.get("task_id") != task_id:
        raise GoldenPackError("documentation benchmark record task_id mismatch")
    functional_pass = run.get("functional_pass")
    if not isinstance(functional_pass, bool):
        raise GoldenPackError("documentation benchmark functional_pass must be boolean")
    documentation = _mapping(run.get("documentation"), "documentation benchmark record")
    requested = documentation.get("requested")
    if not isinstance(requested, bool):
        raise GoldenPackError("documentation.requested must be boolean")
    request_version, request_version_error = _evidence_version(
        documentation.get("requested_version")
    )
    request_version_valid = (
        not request_version_error and request_version is not None and request_version == version
    )
    status_raw = documentation.get("status")
    if not isinstance(status_raw, str):
        raise GoldenPackError("documentation.status must be a string")
    try:
        status = DocumentationStatus(status_raw)
    except ValueError as exc:
        raise GoldenPackError(f"unsupported documentation status: {status_raw!r}") from exc
    message_raw = documentation.get("message", "")
    if not isinstance(message_raw, str):
        raise GoldenPackError("documentation.message must be a string when present")
    if len(message_raw) > _MAX_PROVIDER_DIAGNOSTIC_CHARS:
        raise GoldenPackError("documentation.message exceeds the normalized provider bound")
    message = message_raw.strip()
    evidence_raw = documentation.get("evidence")
    if not isinstance(evidence_raw, list):
        raise GoldenPackError("documentation.evidence must be an array")

    decisions: list[_EvidenceDecision] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(evidence_raw):
        fallback = f"invalid-entry-{index + 1}"
        if not isinstance(raw, dict):
            decisions.append(_reject(fallback, "documentation evidence entry is not an object"))
            continue
        decision = _evaluate_evidence(
            cast(Mapping[str, object], raw),
            oracle,
            configured_version=version,
            fallback_id=fallback,
        )
        if decision.evidence_id in seen_ids:
            decision = _EvidenceDecision(
                decision.evidence_id,
                decision.retrieval_valid,
                False,
                False,
                "duplicate documentation evidence_id",
                decision.wrong_version,
                decision.unofficial_source,
            )
        seen_ids.add(decision.evidence_id)
        decisions.append(decision)

    accepted = tuple(item.evidence_id for item in decisions if item.accepted)
    rejected = tuple(item.evidence_id for item in decisions if not item.accepted)
    reasons = [item.reason for item in decisions if not item.accepted]
    if not requested:
        reasons.insert(0, "documentation was not requested")
    if request_version_error:
        reasons.insert(0, "documentation requested-version provenance is missing or malformed")
    elif request_version != version:
        reasons.insert(0, "documentation was requested for the wrong platform version")
    if status is not DocumentationStatus.SUCCEEDED:
        reasons.insert(0, f"documentation retrieval status was {status.value}")
        if message:
            reasons.insert(1, f"documentation retrieval diagnostic: {message}")
    elif not evidence_raw:
        reasons.insert(0, "successful documentation retrieval recorded no evidence")

    documentation_retrieved = status is DocumentationStatus.SUCCEEDED and bool(evidence_raw)
    correct_version_retrieved = any(item.retrieval_valid for item in decisions)
    documentation_consumed = any(item.consumed for item in decisions)
    documentation_evidence_pass = (
        requested
        and request_version_valid
        and status is DocumentationStatus.SUCCEEDED
        and bool(accepted)
    )
    verified_pass = functional_pass and documentation_evidence_pass
    wrong_request_version = (
        not request_version_error and request_version is not None and request_version != version
    )
    provider_wrong_version = _provider_wrong_version_rejected(status, message, version)
    if verified_pass:
        category = "passed"
    elif not requested or not request_version_valid:
        category = "documentation-failed"
    elif status in _UNAVAILABLE_STATUSES:
        category = "documentation-unavailable"
    elif not functional_pass:
        category = "functional-failed"
    else:
        category = "documentation-failed"

    return DocumentationEvalGrade(
        task_id,
        version,
        functional_pass,
        requested,
        status,
        documentation_retrieved,
        correct_version_retrieved,
        documentation_consumed,
        documentation_evidence_pass,
        verified_pass,
        category,
        accepted,
        rejected,
        wrong_request_version
        or provider_wrong_version
        or any(item.wrong_version and not item.accepted for item in decisions),
        any(item.unofficial_source and not item.accepted for item in decisions),
        tuple(dict.fromkeys(reasons)),
    )


def aggregate_documentation_metrics(
    grades: Sequence[DocumentationEvalGrade],
) -> dict[str, object]:
    if not grades:
        raise GoldenPackError("documentation metrics require at least one grade")
    total = len(grades)

    def count(attribute: str) -> int:
        return sum(bool(getattr(item, attribute)) for item in grades)

    unavailable = sum(item.category == "documentation-unavailable" for item in grades)
    return {
        "documentation_required_count": total,
        "verified_pass_count": count("verified_pass"),
        "verified_pass_rate": count("verified_pass") / total,
        "functional_pass_rate": count("functional_pass") / total,
        "documentation_evidence_pass_rate": count("documentation_evidence_pass") / total,
        "documentation_requested_rate": count("documentation_requested") / total,
        "documentation_retrieval_rate": count("documentation_retrieved") / total,
        "correct_version_retrieval_rate": count("correct_version_retrieved") / total,
        "documentation_consumption_rate": count("documentation_consumed") / total,
        "unsupported_or_unavailable_count": unavailable,
        "wrong_version_rejection_count": count("wrong_version_rejected"),
        "unofficial_source_rejection_count": count("unofficial_source_rejected"),
    }


def _evaluate_evidence(
    raw: Mapping[str, object],
    oracle: DocumentationOracle,
    *,
    configured_version: str,
    fallback_id: str,
) -> _EvidenceDecision:
    evidence_id = raw.get("evidence_id")
    if not isinstance(evidence_id, str) or not evidence_id.strip():
        return _reject(fallback_id, "documentation evidence_id is missing or malformed")
    evidence_id = evidence_id.strip()

    source_raw = raw.get("source")
    if not isinstance(source_raw, str):
        return _reject(evidence_id, "documentation evidence source is missing", unofficial=True)
    try:
        source = DocumentationSource(source_raw)
    except ValueError:
        return _reject(
            evidence_id,
            "documentation evidence source is not an approved official source",
            unofficial=True,
        )
    if source not in oracle.accepted_sources:
        return _reject(
            evidence_id,
            "documentation evidence source is outside the hidden accepted-source policy",
        )

    requested, requested_error = _evidence_version(raw.get("requested_version"))
    resolved, resolved_error = _evidence_version(raw.get("resolved_version"))
    if requested_error or resolved_error:
        return _reject(evidence_id, "documentation version provenance is malformed")
    assert requested is not None and resolved is not None
    if requested != configured_version or resolved != configured_version:
        return _reject(
            evidence_id,
            "documentation evidence resolved to the wrong platform version",
            wrong_version=True,
        )

    locator = raw.get("canonical_locator")
    if not isinstance(locator, str) or not locator.strip():
        return _reject(evidence_id, "documentation canonical locator is missing")
    if spec_for_locator(locator, configured_version, (source,)) is None:
        return _reject(
            evidence_id,
            "documentation locator is outside the approved exact-version official source family",
        )

    title = raw.get("title")
    section = raw.get("section")
    text = raw.get("text")
    if (
        not isinstance(title, str)
        or not title.strip()
        or not isinstance(section, str)
        or not section.strip()
        or not isinstance(text, str)
        or not text.strip()
    ):
        return _reject(evidence_id, "documentation title/section/text provenance is incomplete")
    haystack = f"{title}\n{section}\n{text}".casefold()
    for marker_group in oracle.semantic_markers:
        if not any(marker.casefold() in haystack for marker in marker_group):
            return _reject(
                evidence_id,
                "documentation evidence does not establish the hidden semantic topic",
            )

    retrieved_at = raw.get("retrieved_at")
    if not isinstance(retrieved_at, str) or not _valid_timestamp(retrieved_at):
        return _reject(
            evidence_id,
            "documentation retrieval timestamp is missing or not offset-aware",
        )
    digest = raw.get("content_sha256")
    if not isinstance(digest, str) or not _valid_sha256(digest):
        return _reject(evidence_id, "documentation content hash provenance is missing or malformed")
    expected_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if digest.casefold() != expected_digest:
        return _reject(
            evidence_id,
            "documentation content hash does not match the submitted evidence text",
        )

    if not oracle.requires_consumption:
        return _EvidenceDecision(evidence_id, True, True, True, "accepted")
    consumed_by = raw.get("consumed_by")
    if not isinstance(consumed_by, list) or not consumed_by:
        return _retrieved_not_consumed(
            evidence_id,
            "documentation evidence was retrieved but not consumed by planning/repair",
        )
    if any(not isinstance(item, str) or not item.strip() for item in consumed_by):
        return _retrieved_not_consumed(
            evidence_id,
            "documentation consumption references are malformed",
        )
    consumption_refs = tuple(cast(str, item) for item in consumed_by)
    if not any(_valid_consumption_reference(item) for item in consumption_refs):
        return _retrieved_not_consumed(
            evidence_id,
            "documentation evidence was not consumed by a plan or corrective context",
        )
    return _EvidenceDecision(evidence_id, True, True, True, "accepted")


def _reject(
    evidence_id: str,
    reason: str,
    *,
    wrong_version: bool = False,
    unofficial: bool = False,
) -> _EvidenceDecision:
    return _EvidenceDecision(
        evidence_id,
        False,
        False,
        False,
        reason,
        wrong_version,
        unofficial,
    )


def _retrieved_not_consumed(evidence_id: str, reason: str) -> _EvidenceDecision:
    return _EvidenceDecision(evidence_id, True, False, False, reason)


def _parse_documentation_oracle(oracle: Mapping[str, object], task_id: str) -> DocumentationOracle:
    value = _mapping(
        oracle.get("documentation_evidence"),
        f"oracle {task_id}.documentation_evidence",
    )
    requested = _normalize_version(
        _required_string(value.get("requested_version"), f"oracle {task_id}.requested_version"),
        f"oracle {task_id}.requested_version",
    )
    source_values = _string_array(
        value.get("accepted_sources"), f"oracle {task_id}.accepted_sources"
    )
    try:
        accepted_sources = tuple(DocumentationSource(item) for item in source_values)
    except ValueError as exc:
        raise GoldenPackError(
            f"oracle {task_id} contains a non-official documentation source"
        ) from exc
    if len(accepted_sources) != len(set(accepted_sources)):
        raise GoldenPackError(f"oracle {task_id} accepted_sources contains duplicates")

    raw_markers = value.get("semantic_markers")
    if not isinstance(raw_markers, list) or not raw_markers:
        raise GoldenPackError(f"oracle {task_id} semantic_markers must be a non-empty array")
    markers = tuple(
        _string_array(group, f"oracle {task_id}.semantic_markers[{index}]")
        for index, group in enumerate(raw_markers)
    )
    if value.get("requires_consumption") is not True:
        raise GoldenPackError(f"oracle {task_id} must require documentation consumption")
    trap_raw = value.get("wrong_version_trap")
    trap: str | None = None
    if trap_raw is not None:
        trap = _normalize_version(
            _required_string(trap_raw, f"oracle {task_id}.wrong_version_trap"),
            f"oracle {task_id}.wrong_version_trap",
        )
        if trap == requested:
            raise GoldenPackError(f"oracle {task_id} wrong-version trap matches requested version")
    return DocumentationOracle(requested, accepted_sources, markers, True, trap)


def _platform_version(manifest: Mapping[str, object]) -> str:
    value = _required_string(manifest.get("platform_version"), "manifest.platform_version")
    return _normalize_version(value, "manifest.platform_version")


def _normalize_version(value: str, label: str) -> str:
    try:
        return normalize_platform_version(value)
    except ValueError as exc:
        raise GoldenPackError(f"{label} is not a supported platform version") from exc


def _oracle_index(items: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, object]]:
    result: dict[str, Mapping[str, object]] = {}
    for item in items:
        task_id = item.get("task_id")
        if isinstance(task_id, str):
            result[task_id] = cast(Mapping[str, object], item)
    return result


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise GoldenPackError(f"{label} must be an object")
    return cast(Mapping[str, object], value)


def _required_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GoldenPackError(f"{label} must be a non-empty string")
    return value.strip()


def _string_array(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise GoldenPackError(f"{label} must be a non-empty string array")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise GoldenPackError(f"{label} must be a non-empty string array")
        result.append(item.strip())
    return tuple(result)


def _evidence_version(value: object) -> tuple[str | None, bool]:
    if not isinstance(value, str):
        return None, True
    try:
        return normalize_platform_version(value), False
    except ValueError:
        return None, True


def _provider_wrong_version_rejected(
    status: DocumentationStatus,
    message: str,
    configured_version: str,
) -> bool:
    if status is not DocumentationStatus.VERSION_UNAVAILABLE or not message:
        return False
    match = _PROVIDER_WRONG_VERSION_RE.fullmatch(message)
    if match is None:
        return False
    requested, requested_error = _evidence_version(match.group("requested"))
    resolved, resolved_error = _evidence_version(match.group("resolved"))
    return (
        not requested_error
        and not resolved_error
        and requested == configured_version
        and resolved is not None
        and resolved != configured_version
    )


def _valid_timestamp(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _valid_sha256(value: str) -> bool:
    digest = value.casefold()
    return len(digest) == 64 and all(char in "0123456789abcdef" for char in digest)


def _valid_consumption_reference(value: str) -> bool:
    return any(
        value.startswith(prefix) and bool(value[len(prefix) :].strip())
        for prefix in _ALLOWED_CONSUMPTION_PREFIXES
    )


__all__ = [
    "DocumentationEvalGrade",
    "DocumentationOracle",
    "aggregate_documentation_metrics",
    "grade_documentation_eval",
    "validate_documentation_pack",
]
