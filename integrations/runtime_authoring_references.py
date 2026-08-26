from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from agent._planner_types import Plan
from agent.authoring_references import (
    MAX_AUTHORING_REFERENCE_CHARS,
    MAX_AUTHORING_REFERENCES,
    MAX_ONE_AUTHORING_REFERENCE_CHARS,
    AuthoringReference,
    AuthoringReferenceBundle,
    AuthoringReferenceCategory,
    AuthoringReferenceTarget,
)
from tools.onec import (
    OperationControls,
    OperationResult,
    OperationStatus,
    SearchMatch,
    SourcePath,
    TextSnapshot,
)
from tools.workspace import WorkspacePath

_WORD = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{3,}")
_MAX_SEARCH_TERMS = 4
_MAX_MATCHES_PER_TERM = 12
_WINDOW_LINES = 18
_STATE_SCHEMA_VERSION = 1
_STATE_FILE = "authoring-references.json"
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class _ReferenceReadTools(Protocol):
    async def search_code(
        self,
        query: str,
        controls: OperationControls,
    ) -> OperationResult[tuple[SearchMatch, ...]]: ...

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls,
    ) -> OperationResult[TextSnapshot]: ...

    def source_provenance(self, path: SourcePath) -> tuple[str, str]: ...


class _LogicalSourceReader(Protocol):
    def read_logical_bytes(self, path: WorkspacePath) -> bytes | None: ...


class RuntimeAuthoringReferences:
    """Bounded read-only project source retrieval for authoring and corrective repair."""

    def __init__(
        self,
        tools: _ReferenceReadTools,
        *,
        controls: OperationControls,
        evidence_root: Path | None = None,
        logical_reader: _LogicalSourceReader | None = None,
    ) -> None:
        self._tools = tools
        self._controls = controls
        self._logical_reader = logical_reader
        self._state_path = None if evidence_root is None else evidence_root / _STATE_FILE

    async def collect(
        self,
        *,
        goal: str,
        plan: Plan,
        targets: tuple[AuthoringReferenceTarget, ...],
    ) -> AuthoringReferenceBundle:
        if not targets:
            return AuthoringReferenceBundle()
        candidates: list[tuple[int, AuthoringReference]] = []
        target_paths = {item.path.value for item in targets}
        target_classes = {_module_class(item.path) for item in targets}

        for target in targets:
            logical = await self._logical_base_reference(target)
            if logical is not None:
                candidates.append((10_000, logical))

        for term_index, term in enumerate(_search_terms(goal, plan)):
            result = await self._tools.search_code(term, self._controls)
            if result.status is OperationStatus.CANCELLED:
                raise asyncio.CancelledError
            if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                continue
            for match_index, match in enumerate(result.value[:_MAX_MATCHES_PER_TERM]):
                if not match.path.value.casefold().endswith(".bsl"):
                    continue
                if match.path.value in target_paths:
                    continue
                reference = await self._reference_from_match(match, term=term)
                if reference is None:
                    continue
                same_class = _module_class(match.path) in target_classes
                category = (
                    AuthoringReferenceCategory.ANALOGOUS_MODULE
                    if same_class
                    else AuthoringReferenceCategory.PROJECT_USAGE
                )
                reference = AuthoringReference(
                    reference.reference_id,
                    category,
                    reference.path,
                    reference.source_layer,
                    reference.source_origin,
                    reference.source_revision,
                    reference.sha256,
                    reference.line_start,
                    reference.line_end,
                    reference.content,
                    (
                        "same BSL module class matched project-local term "
                        if same_class
                        else "project-local usage matched task/plan term "
                    )
                    + repr(term),
                    reference.truncated,
                )
                score = (2_000 if same_class else 1_000) - term_index * 50 - match_index
                candidates.append((score, reference))

        bundle = _select_bounded(candidates)
        self._record(bundle, stage="collect")
        return bundle

    async def _logical_base_reference(
        self,
        target: AuthoringReferenceTarget,
    ) -> AuthoringReference | None:
        raw: bytes | None = None
        if self._logical_reader is not None:
            raw = await asyncio.to_thread(
                self._logical_reader.read_logical_bytes,
                WorkspacePath(target.path.value),
            )
        if raw is not None:
            digest = hashlib.sha256(raw).hexdigest()
            if digest == target.sha256:
                return None
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                return None
            origin, revision = self._tools.source_provenance(target.path)
            return _whole_file_reference(
                target.path,
                content,
                digest,
                origin,
                revision,
                AuthoringReferenceCategory.LOGICAL_BASE,
                "logical base counterpart differs from the authorized mutable source",
            )

        result = await self._tools.read_text(target.path, self._controls)
        if result.status is OperationStatus.CANCELLED:
            raise asyncio.CancelledError
        if result.status is not OperationStatus.SUCCEEDED or result.value is None:
            return None
        snapshot = result.value
        digest = snapshot.sha256 or hashlib.sha256(snapshot.content.encode("utf-8")).hexdigest()
        if digest == target.sha256:
            return None
        origin, revision = self._tools.source_provenance(snapshot.path)
        return _whole_file_reference(
            snapshot.path,
            snapshot.content,
            digest,
            origin,
            revision,
            AuthoringReferenceCategory.LOGICAL_BASE,
            "effective read proves a distinct logical base counterpart for the mutable source",
        )

    async def _reference_from_match(
        self,
        match: SearchMatch,
        *,
        term: str,
    ) -> AuthoringReference | None:
        result = await self._tools.read_text(match.path, self._controls)
        if result.status is OperationStatus.CANCELLED:
            raise asyncio.CancelledError
        if result.status is not OperationStatus.SUCCEEDED or result.value is None:
            return None
        snapshot = result.value
        digest = snapshot.sha256 or hashlib.sha256(snapshot.content.encode("utf-8")).hexdigest()
        origin, revision = self._tools.source_provenance(snapshot.path)
        start, end, content, clipped = _window(snapshot.content, match.line, term)
        if not content:
            return None
        reference_id = _reference_id(snapshot.path, digest, start, end, content)
        return AuthoringReference(
            reference_id,
            AuthoringReferenceCategory.PROJECT_USAGE,
            snapshot.path,
            _source_layer(snapshot.path),
            origin,
            revision,
            digest,
            start,
            end,
            content,
            f"project-local source matched {term!r}",
            clipped,
        )

    def _record(self, bundle: AuthoringReferenceBundle, *, stage: str) -> None:
        if self._state_path is None:
            return
        state = _load_or_new_state(self._state_path)
        runs = state["runs"]
        assert isinstance(runs, list)
        runs.append(
            {
                "stage": stage,
                "reference_ids": list(bundle.evidence_ids),
                "reference_count": len(bundle.references),
                "context_chars": bundle.context_chars,
                "categories": [item.category.value for item in bundle.references],
                "layers": [item.source_layer for item in bundle.references],
                "base_counterpart_included": any(
                    item.category is AuthoringReferenceCategory.LOGICAL_BASE
                    for item in bundle.references
                ),
                "truncated": bundle.truncated,
            }
        )
        if len(runs) > 16:
            del runs[:-16]
        _persist_state(self._state_path, state)


def authoring_reference_report_payload(evidence_root: Path) -> dict[str, object] | None:
    path = evidence_root / _STATE_FILE
    if not path.exists():
        return None
    state = _load_state(path)
    runs = state["runs"]
    assert isinstance(runs, list)
    return {
        "schema_version": _STATE_SCHEMA_VERSION,
        "runs": runs,
        "total_reference_context_chars": sum(
            int(item["context_chars"]) for item in runs if isinstance(item, dict)
        ),
    }


def _search_terms(goal: str, plan: Plan) -> tuple[str, ...]:
    pieces = [goal, plan.rationale]
    pieces.extend(item.summary for item in plan.implementation_steps)
    result: list[str] = []
    seen: set[str] = set()
    for piece in pieces:
        for term in _WORD.findall(piece):
            folded = term.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            result.append(term)
            if len(result) >= _MAX_SEARCH_TERMS:
                return tuple(result)
    return tuple(result)


def _module_class(path: SourcePath) -> str:
    value = path.value.casefold()
    if value.endswith("managedapplicationmodule.bsl"):
        return "managed-application-module"
    if value.endswith("objectmodule.bsl"):
        return "object-module"
    if value.endswith("managermodule.bsl"):
        return "manager-module"
    if "/forms/" in value and value.endswith("/module.bsl"):
        return "form-module"
    if value.startswith("commonmodules/") and value.endswith("/module.bsl"):
        return "common-module"
    return Path(value).name


def _source_layer(path: SourcePath) -> str:
    parts = path.value.split("/")
    if len(parts) >= 3 and parts[0].casefold() == "extensions":
        return f"extension:{parts[1]}"
    return "base"


def _whole_file_reference(
    path: SourcePath,
    content: str,
    digest: str,
    origin: str,
    revision: str,
    category: AuthoringReferenceCategory,
    reason: str,
) -> AuthoringReference | None:
    if not content:
        return None
    lines = content.splitlines(keepends=True)
    bounded, clipped = _bounded_text(content, MAX_ONE_AUTHORING_REFERENCE_CHARS)
    line_end = max(1, min(len(lines), bounded.count("\n") + 1))
    return AuthoringReference(
        _reference_id(path, digest, 1, line_end, bounded),
        category,
        path,
        _source_layer(path),
        origin,
        revision,
        digest,
        1,
        line_end,
        bounded,
        reason,
        clipped,
    )


def _window(content: str, line: int | None, term: str) -> tuple[int, int, str, bool]:
    lines = content.splitlines(keepends=True)
    if not lines:
        return 1, 1, "", False
    center = line
    if center is None:
        folded = term.casefold()
        center = next(
            (index for index, value in enumerate(lines, start=1) if folded in value.casefold()),
            1,
        )
    center = min(max(1, center), len(lines))
    start = max(1, center - _WINDOW_LINES)
    end = min(len(lines), center + _WINDOW_LINES)
    text = "".join(lines[start - 1 : end])
    bounded, clipped = _bounded_text(text, MAX_ONE_AUTHORING_REFERENCE_CHARS)
    if clipped:
        visible_lines = max(1, bounded.count("\n") + 1)
        end = min(end, start + visible_lines - 1)
    return start, end, bounded, clipped


def _bounded_text(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _reference_id(path: SourcePath, digest: str, start: int, end: int, content: str) -> str:
    payload = f"{path.value}\n{digest}\n{start}:{end}\n{content}".encode("utf-8")
    return "style-ref:" + hashlib.sha256(payload).hexdigest()[:24]


def _select_bounded(
    candidates: list[tuple[int, AuthoringReference]],
) -> AuthoringReferenceBundle:
    ordered = sorted(
        candidates,
        key=lambda item: (
            -item[0],
            item[1].path.value.casefold(),
            item[1].line_start,
            item[1].reference_id,
        ),
    )
    selected: list[AuthoringReference] = []
    seen_windows: set[tuple[str, int, int]] = set()
    used_chars = 0
    truncated = False
    for _, item in ordered:
        window = (item.path.value, item.line_start, item.line_end)
        if window in seen_windows:
            continue
        if len(selected) >= MAX_AUTHORING_REFERENCES:
            truncated = True
            break
        room = MAX_AUTHORING_REFERENCE_CHARS - used_chars
        if room <= 0:
            truncated = True
            break
        if len(item.content) > room:
            if room < 256:
                truncated = True
                break
            bounded = item.content[:room]
            item = AuthoringReference(
                _reference_id(item.path, item.sha256, item.line_start, item.line_end, bounded),
                item.category,
                item.path,
                item.source_layer,
                item.source_origin,
                item.source_revision,
                item.sha256,
                item.line_start,
                item.line_end,
                bounded,
                item.reason,
                True,
            )
            truncated = True
        selected.append(item)
        seen_windows.add(window)
        used_chars += len(item.content)
    if len(selected) < len({(item[1].path.value, item[1].line_start, item[1].line_end) for item in ordered}):
        truncated = True
    return AuthoringReferenceBundle(tuple(selected), truncated)


def _new_state() -> dict[str, object]:
    return {"schema_version": _STATE_SCHEMA_VERSION, "runs": []}


def _load_or_new_state(path: Path) -> dict[str, object]:
    return _load_state(path) if path.exists() else _new_state()


def _load_state(path: Path) -> dict[str, object]:
    _require_real_file(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("authoring reference telemetry is unreadable") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != _STATE_SCHEMA_VERSION:
        raise RuntimeError("authoring reference telemetry schema is invalid")
    runs = raw.get("runs")
    if not isinstance(runs, list) or len(runs) > 16:
        raise RuntimeError("authoring reference telemetry runs are invalid")
    for item in runs:
        if not isinstance(item, dict):
            raise RuntimeError("authoring reference telemetry run is invalid")
        expected = {
            "stage",
            "reference_ids",
            "reference_count",
            "context_chars",
            "categories",
            "layers",
            "base_counterpart_included",
            "truncated",
        }
        if set(item) != expected:
            raise RuntimeError("authoring reference telemetry run schema is invalid")
        if not isinstance(item["stage"], str):
            raise RuntimeError("authoring reference telemetry stage is invalid")
        for key in ("reference_ids", "categories", "layers"):
            if not isinstance(item[key], list) or any(
                not isinstance(value, str) for value in item[key]
            ):
                raise RuntimeError("authoring reference telemetry list is invalid")
        for key in ("reference_count", "context_chars"):
            if isinstance(item[key], bool) or not isinstance(item[key], int) or item[key] < 0:
                raise RuntimeError("authoring reference telemetry count is invalid")
        for key in ("base_counterpart_included", "truncated"):
            if not isinstance(item[key], bool):
                raise RuntimeError("authoring reference telemetry flag is invalid")
    return raw


def _persist_state(path: Path, state: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _require_real_directory(path.parent)
    if path.exists() or path.is_symlink():
        _require_real_file(path)
    data = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    temp = path.parent / f".{_STATE_FILE}.{secrets.token_hex(8)}.tmp"
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _require_real_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError("authoring reference telemetry directory is unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or path.is_symlink() or _is_reparse(info):
        raise RuntimeError("authoring reference telemetry directory must be a real directory")


def _require_real_file(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError("authoring reference telemetry file is unavailable") from exc
    if not stat.S_ISREG(info.st_mode) or path.is_symlink() or _is_reparse(info):
        raise RuntimeError("authoring reference telemetry file must be a real file")


def _is_reparse(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & _REPARSE_POINT)


__all__ = [
    "RuntimeAuthoringReferences",
    "authoring_reference_report_payload",
]
