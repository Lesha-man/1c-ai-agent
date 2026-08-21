from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Callable
from pathlib import Path
from typing import cast

from agent._executor_types import SourceEdit
from agent._orchestrator_types import OrchestrationResult
from agent._planner_documentation import (
    DocumentationDependencyError,
    DocumentationEvidenceError,
    PlannerDocumentationOperation,
    PlannerDocumentationRequest,
    documentation_follow_up_evidence,
)
from agent._planner_types import Plan
from agent._repair_documentation import (
    RepairDocumentationContext,
    bind_repair_operation_controls,
    reset_repair_operation_controls,
)
from agent.state import TaskState
from agent.verifier import VerificationReport
from tools.model import ContextSegment, ContextSegmentKind
from tools.onec import DEFAULT_CONTROLS, OperationControls
from tools.onec_docs import DocumentationSnippet, DocumentationStatus

from .runtime_documentation import RuntimeDocumentationService

_REPAIR_STATE_FILE = "official-documentation-repair.json"
_REPAIR_SCHEMA_VERSION = 1
_REPARSE_POINT = 0x400
_MAX_QUERY_CHARS = 512
_MAX_MESSAGE_CHARS = 1024
_MAX_REPAIR_SNIPPETS = 8
_EXTERNAL_LOOKUP_STATUSES = frozenset(
    {"dependency-error"}
    | {item.value for item in DocumentationStatus if item is not DocumentationStatus.SUCCEEDED}
)
_SEMANTIC_MARKERS = (
    ("platform", "platform semantics"),
    ("1c runtime", "runtime semantics"),
    ("transaction", "transactions"),
    ("virtual table", "virtual tables"),
    ("managed lock", "managed locks"),
    ("managed form", "managed forms"),
    ("server context", "server context"),
    ("client context", "client context"),
    ("method not found", "method availability"),
    ("unsupported method", "method availability"),
    ("платформ", "platform semantics"),
    ("транзак", "transactions"),
    ("виртуальн", "virtual tables"),
    ("блокиров", "managed locks"),
    ("управляем форм", "managed forms"),
    ("контекст сервер", "server context"),
    ("контекст клиент", "client context"),
    ("метод не обнаруж", "method availability"),
    ("метод объекта не обнаруж", "method availability"),
)


class RuntimeRepairDocumentation:
    """Task-owned repair documentation policy over the normal exact-version cache."""

    def __init__(
        self,
        documentation: RuntimeDocumentationService,
        *,
        task_dir: Path,
    ) -> None:
        self._documentation = documentation
        self._path = task_dir / "evidence" / _REPAIR_STATE_FILE

    async def prepare_repair(
        self,
        state: TaskState,
        plan: Plan,
        report: VerificationReport,
        controls: OperationControls,
        *,
        max_chars: int,
    ) -> RepairDocumentationContext:
        if max_chars < 0:
            raise ValueError("repair documentation context budget cannot be negative")

        documentation_ids = {
            item.evidence_id for item in state.evidence if item.source.startswith("official-docs:")
        }
        plan_ids = set(plan.provenance_ids).intersection(documentation_ids)
        sidecar = _load_or_new_state(self._path)
        prior_ids = set(cast(list[str], sidecar["injected_evidence_ids"]))
        material_ids = set(cast(list[str], sidecar["materially_used_evidence_ids"]))
        labels = _semantic_labels(state, report)

        needs_cache = bool(plan_ids or prior_ids or material_ids or labels)
        if not needs_cache:
            return RepairDocumentationContext()
        if max_chars == 0:
            return RepairDocumentationContext(
                blocked_reason="repair official documentation context budget is exhausted"
            )

        try:
            cached = await self._documentation.cached(controls)
        except asyncio.CancelledError:
            raise
        except DocumentationDependencyError as exc:
            return RepairDocumentationContext(
                blocked_reason=(
                    "exact-version official documentation cache is unavailable for repair: "
                    f"{_bounded_message(str(exc))}"
                ),
                external_dependency=True,
            )
        except DocumentationEvidenceError as exc:
            return RepairDocumentationContext(
                blocked_reason=(
                    "exact-version official documentation cache is unavailable for repair: "
                    f"{_bounded_message(str(exc))}"
                )
            )

        by_id = {_evidence_id(item): item for item in cached}
        required_ids = plan_ids | prior_ids | material_ids
        missing = sorted(required_ids - set(by_id))
        if missing:
            return RepairDocumentationContext(
                blocked_reason=(
                    "repair cannot restore previously accepted official documentation evidence: "
                    + ", ".join(missing[:3])
                )
            )
        selected = [by_id[item] for item in sorted(required_ids)]

        if labels:
            lookup_used = cast(bool, sidecar["lookup_used"])
            status = cast(str | None, sidecar["lookup_status"])
            prior_labels = set(cast(list[str], sidecar["lookup_labels"]))
            if lookup_used:
                if status != DocumentationStatus.SUCCEEDED.value:
                    reason = (
                        "previous repair official-documentation lookup was interrupted"
                        if status == "in-progress"
                        else "required repair official-documentation lookup is unavailable"
                    )
                    message = cast(str | None, sidecar["lookup_message"])
                    if message:
                        reason += f": {message}"
                    return RepairDocumentationContext(
                        blocked_reason=reason,
                        external_dependency=status in _EXTERNAL_LOOKUP_STATUSES,
                    )
                new_labels = sorted(set(labels) - prior_labels)
                if new_labels:
                    return RepairDocumentationContext(
                        blocked_reason=(
                            "repair official-documentation lookup budget is exhausted for a new "
                            f"semantic question: {', '.join(new_labels)}"
                        )
                    )
            else:
                query = _semantic_query(labels)
                sidecar["lookup_used"] = True
                sidecar["lookup_labels"] = list(labels)
                sidecar["lookup_query_sha256"] = hashlib.sha256(query.encode("utf-8")).hexdigest()
                sidecar["lookup_status"] = "in-progress"
                sidecar["lookup_message"] = None
                _persist_state(self._path, sidecar)
                try:
                    result = await self._documentation.lookup(
                        PlannerDocumentationRequest(
                            PlannerDocumentationOperation.SEARCH,
                            "repair exposed a new 1C platform-semantic uncertainty",
                            query=query,
                        ),
                        controls,
                    )
                except asyncio.CancelledError:
                    raise
                except DocumentationDependencyError as exc:
                    sidecar = _load_state(self._path)
                    sidecar["lookup_status"] = "dependency-error"
                    sidecar["lookup_message"] = _bounded_message(str(exc))
                    _persist_state(self._path, sidecar)
                    return RepairDocumentationContext(
                        blocked_reason=(
                            "required repair official-documentation lookup is unavailable: "
                            f"{_bounded_message(str(exc))}"
                        ),
                        external_dependency=True,
                    )
                except DocumentationEvidenceError as exc:
                    sidecar = _load_state(self._path)
                    sidecar["lookup_status"] = "blocked"
                    sidecar["lookup_message"] = _bounded_message(str(exc))
                    _persist_state(self._path, sidecar)
                    return RepairDocumentationContext(
                        blocked_reason=(
                            "required repair official-documentation lookup is unavailable: "
                            f"{_bounded_message(str(exc))}"
                        )
                    )
                sidecar = _load_state(self._path)
                sidecar["lookup_status"] = result.status.value
                sidecar["lookup_message"] = _bounded_message(result.message)
                if result.status is DocumentationStatus.SUCCEEDED:
                    fetched_ids = tuple(_evidence_id(item) for item in result.snippets)
                    _extend_unique(
                        cast(list[str], sidecar["injected_evidence_ids"]),
                        fetched_ids,
                    )
                    required_ids.update(fetched_ids)
                    selected.extend(result.snippets)
                _persist_state(self._path, sidecar)
                if result.status is not DocumentationStatus.SUCCEEDED:
                    detail = result.message or result.status.value
                    return RepairDocumentationContext(
                        blocked_reason=(
                            "required exact-version official documentation is unavailable for "
                            f"repair: {result.status.value}: {_bounded_message(detail)}"
                        ),
                        external_dependency=True,
                    )

        context = _build_context(tuple(selected), required_ids, max_chars=max_chars)
        if context.blocked_reason is not None:
            return context
        if context.evidence_ids:
            sidecar = _load_or_new_state(self._path)
            _extend_unique(
                cast(list[str], sidecar["injected_evidence_ids"]),
                context.evidence_ids,
            )
            _persist_state(self._path, sidecar)
        return context

    def record_material_use(self, evidence_ids: tuple[str, ...]) -> None:
        if not self._path.exists() or not evidence_ids:
            return
        state = _load_state(self._path)
        injected = set(cast(list[str], state["injected_evidence_ids"]))
        used = tuple(item for item in evidence_ids if item in injected)
        if not used:
            return
        _extend_unique(cast(list[str], state["materially_used_evidence_ids"]), used)
        _persist_state(self._path, state)

    def report_payload(self) -> dict[str, object] | None:
        if not self._path.exists():
            return None
        return _report_payload(_load_state(self._path))


class RuntimeDocumentationOrchestrator:
    """Bind real operation controls while preserving the underlying orchestrator contract."""

    def __init__(self, inner: object) -> None:
        self._inner = inner

    async def run(
        self,
        state: TaskState,
        plan: Plan,
        edits: tuple[SourceEdit, ...],
        *,
        now: Callable[[], str],
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OrchestrationResult:
        runner = getattr(self._inner, "run", None)
        if not callable(runner):
            raise TypeError("wrapped orchestrator does not expose run()")
        token = bind_repair_operation_controls(controls)
        try:
            result = await runner(
                state,
                plan,
                edits,
                now=now,
                controls=controls,
            )
        finally:
            reset_repair_operation_controls(token)
        if not isinstance(result, OrchestrationResult):
            raise TypeError("wrapped orchestrator returned an invalid result")
        return result


def repair_documentation_report_payload(task_dir: Path) -> dict[str, object] | None:
    path = task_dir / "evidence" / _REPAIR_STATE_FILE
    if not path.exists():
        return None
    return _report_payload(_load_state(path))


def _report_payload(state: dict[str, object]) -> dict[str, object]:
    return {
        "schema_version": _REPAIR_SCHEMA_VERSION,
        "lookup_used": state["lookup_used"],
        "lookup_labels": list(cast(list[str], state["lookup_labels"])),
        "lookup_query_sha256": state["lookup_query_sha256"],
        "lookup_status": state["lookup_status"],
        "lookup_message": state["lookup_message"],
        "injected_evidence_ids": list(cast(list[str], state["injected_evidence_ids"])),
        "materially_used_evidence_ids": list(
            cast(list[str], state["materially_used_evidence_ids"])
        ),
    }


def _semantic_labels(
    state: TaskState,
    report: VerificationReport,
) -> tuple[str, ...]:
    texts = [item.diagnostic for item in report.results]
    if state.attempts:
        latest = state.attempts[-1]
        if latest.failure_diagnosis:
            texts.append(latest.failure_diagnosis)
        texts.extend(
            outcome.diagnostic or "" for outcome in latest.tool_outcomes if outcome.diagnostic
        )
    folded = "\n".join(texts).casefold()
    labels: list[str] = []
    seen: set[str] = set()
    for marker, label in _SEMANTIC_MARKERS:
        if marker in folded and label not in seen:
            labels.append(label)
            seen.add(label)
    return tuple(labels)


def _semantic_query(labels: tuple[str, ...]) -> str:
    query = "1C 8.3 official platform semantics: " + ", ".join(labels)
    return query[:_MAX_QUERY_CHARS]


def _build_context(
    snippets: tuple[DocumentationSnippet, ...],
    required_ids: set[str],
    *,
    max_chars: int,
) -> RepairDocumentationContext:
    unique: dict[str, DocumentationSnippet] = {}
    for item in snippets:
        unique.setdefault(_evidence_id(item), item)
    segments: list[ContextSegment] = []
    used_chars = 0
    included: set[str] = set()
    for evidence_id, item in sorted(unique.items()):
        if len(segments) >= _MAX_REPAIR_SNIPPETS:
            break
        evidence = documentation_follow_up_evidence((item,))[0]
        size = len(evidence.content)
        if used_chars + size > max_chars:
            continue
        segments.append(
            ContextSegment(
                evidence.segment_id,
                ContextSegmentKind.TOOL_EVIDENCE,
                evidence.content,
                evidence.provenance,
            )
        )
        included.add(evidence_id)
        used_chars += size
    missing_required = sorted(required_ids - included)
    if missing_required:
        return RepairDocumentationContext(
            blocked_reason=(
                "repair documentation context budget cannot preserve required evidence: "
                + ", ".join(missing_required[:3])
            )
        )
    return RepairDocumentationContext(
        segments=tuple(segments),
        evidence_ids=tuple(item.segment_id for item in segments),
    )


def _evidence_id(item: DocumentationSnippet) -> str:
    return documentation_follow_up_evidence((item,))[0].segment_id


def _new_state() -> dict[str, object]:
    return {
        "schema_version": _REPAIR_SCHEMA_VERSION,
        "lookup_used": False,
        "lookup_labels": [],
        "lookup_query_sha256": None,
        "lookup_status": None,
        "lookup_message": None,
        "injected_evidence_ids": [],
        "materially_used_evidence_ids": [],
    }


def _load_or_new_state(path: Path) -> dict[str, object]:
    return _load_state(path) if path.exists() else _new_state()


def _load_state(path: Path) -> dict[str, object]:
    _require_real_file(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DocumentationEvidenceError("repair documentation state is invalid") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != _REPAIR_SCHEMA_VERSION:
        raise DocumentationEvidenceError("unsupported repair documentation state schema")
    lookup_used = raw.get("lookup_used")
    if not isinstance(lookup_used, bool):
        raise DocumentationEvidenceError("repair documentation lookup flag is invalid")
    labels = raw.get("lookup_labels")
    if not isinstance(labels, list) or any(not isinstance(item, str) for item in labels):
        raise DocumentationEvidenceError("repair documentation labels are malformed")
    if len(labels) != len(set(labels)):
        raise DocumentationEvidenceError("repair documentation labels contain duplicates")
    digest = raw.get("lookup_query_sha256")
    if digest is not None and (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise DocumentationEvidenceError("repair documentation query digest is malformed")
    status = raw.get("lookup_status")
    message = raw.get("lookup_message")
    if status is not None and not isinstance(status, str):
        raise DocumentationEvidenceError("repair documentation status is malformed")
    if message is not None and not isinstance(message, str):
        raise DocumentationEvidenceError("repair documentation message is malformed")
    if lookup_used:
        if not labels or not isinstance(digest, str) or not isinstance(status, str):
            raise DocumentationEvidenceError("repair documentation lookup state is incomplete")
    elif labels or digest is not None or status is not None or message is not None:
        raise DocumentationEvidenceError("unused repair documentation lookup has persisted state")
    for key in ("injected_evidence_ids", "materially_used_evidence_ids"):
        value = raw.get(key)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise DocumentationEvidenceError("repair documentation evidence IDs are malformed")
        if len(value) != len(set(value)):
            raise DocumentationEvidenceError("repair documentation evidence IDs contain duplicates")
    injected = set(cast(list[str], raw["injected_evidence_ids"]))
    material = set(cast(list[str], raw["materially_used_evidence_ids"]))
    if not material.issubset(injected):
        raise DocumentationEvidenceError(
            "repair material evidence must be a subset of injected evidence"
        )
    return cast(dict[str, object], raw)


def _persist_state(path: Path, state: dict[str, object]) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    _require_real_directory(parent)
    if path.exists() or path.is_symlink():
        _require_real_file(path)
    encoded = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(
        "utf-8"
    )
    temp = parent / f".{_REPAIR_STATE_FILE}.{secrets.token_hex(8)}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _extend_unique(target: list[str], values: tuple[str, ...]) -> None:
    seen = set(target)
    for value in values:
        if value not in seen:
            target.append(value)
            seen.add(value)


def _bounded_message(message: str) -> str:
    return " ".join(message.split())[:_MAX_MESSAGE_CHARS]


def _require_real_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise DocumentationEvidenceError("repair documentation directory is unavailable") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise DocumentationEvidenceError("repair documentation directory must be real")


def _require_real_file(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise DocumentationEvidenceError("repair documentation state is unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    ):
        raise DocumentationEvidenceError("repair documentation state must be a real file")


__all__ = [
    "RuntimeDocumentationOrchestrator",
    "RuntimeRepairDocumentation",
    "repair_documentation_report_payload",
]
