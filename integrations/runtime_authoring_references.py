from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from agent.authoring_references import (
    MAX_AUTHORING_REFERENCE_CHARS,
    MAX_AUTHORING_REFERENCES,
    MAX_ONE_AUTHORING_REFERENCE_CHARS,
    AuthoringReference,
    AuthoringReferenceBundle,
    AuthoringReferenceCategory,
    AuthoringReferenceStage,
    AuthoringReferenceTarget,
    bound_reference_bundle,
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
_MAX_SEARCH_TERM_CHARS = 128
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
        tools_getter: Callable[[], _ReferenceReadTools] | None = None,
    ) -> None:
        self._tools = tools
        self._tools_getter = tools_getter
        self._controls = controls
        self._logical_reader = logical_reader
        self._state_path = None if evidence_root is None else evidence_root / _STATE_FILE

    async def collect(
        self,
        *,
        stage: AuthoringReferenceStage,
        goal: str,
        targets: tuple[AuthoringReferenceTarget, ...],
        search_texts: tuple[str, ...] = (),
        max_chars: int = MAX_AUTHORING_REFERENCE_CHARS,
    ) -> AuthoringReferenceBundle:
        if not isinstance(stage, AuthoringReferenceStage):
            raise TypeError("authoring reference stage must be explicit")
        if not 0 <= max_chars <= MAX_AUTHORING_REFERENCE_CHARS:
            raise ValueError("authoring reference max_chars is outside the supported bound")
        if not targets:
            return AuthoringReferenceBundle()

        tools = self._current_tools()
        candidates: list[tuple[int, AuthoringReference]] = []
        target_paths = {item.path.value.casefold() for item in targets}
        target_classes = {_module_class(item.path) for item in targets}
        snapshot_cache: dict[str, TextSnapshot | None] = {}
        timed_out = False
        timeout_seconds = _reference_pass_timeout_seconds(self._controls)

        if timeout_seconds <= 0:
            timed_out = True
        else:
            try:
                async with asyncio.timeout(timeout_seconds):
                    for target in targets:
                        logical = await self._logical_base_reference(
                            target,
                            snapshot_cache,
                            tools=tools,
                        )
                        if logical is not None:
                            candidates.append((10_000, logical))

                    for term_index, term in enumerate(_search_terms(goal, search_texts)):
                        result = await tools.search_code(term, self._controls)
                        if result.status is OperationStatus.CANCELLED:
                            raise asyncio.CancelledError
                        if result.status is not OperationStatus.SUCCEEDED or result.value is None:
                            continue
                        for match_index, match in enumerate(
                            result.value[:_MAX_MATCHES_PER_TERM]
                        ):
                            if not match.path.value.casefold().endswith(".bsl"):
                                continue
                            if match.path.value.casefold() in target_paths:
                                continue
                            reference = await self._reference_from_match(
                                match,
                                term=term,
                                snapshot_cache=snapshot_cache,
                                tools=tools,
                            )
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
                            score = (
                                (2_000 if same_class else 1_000)
                                - term_index * 50
                                - match_index
                            )
                            candidates.append((score, reference))
            except TimeoutError:
                timed_out = True

        selected = _select_bounded(candidates)
        if timed_out and not selected.truncated:
            selected = AuthoringReferenceBundle(selected.references, True)
        bundle = bound_reference_bundle(selected, max_chars=max_chars)
        await asyncio.to_thread(self._record, bundle, stage=stage.value)
        return bundle

    def _current_tools(self) -> _ReferenceReadTools:
        if self._tools_getter is None:
            return self._tools
        return self._tools_getter()

    async def _logical_base_reference(
        self,
        target: AuthoringReferenceTarget,
        snapshot_cache: dict[str, TextSnapshot | None],
        *,
        tools: _ReferenceReadTools,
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
            origin, revision = tools.source_provenance(target.path)
            return _whole_file_reference(
                target.path,
                content,
                digest,
                origin,
                revision,
                AuthoringReferenceCategory.LOGICAL_BASE,
                "logical base counterpart differs from the authorized mutable source",
            )

        snapshot = await self._read_snapshot(target.path, snapshot_cache, tools=tools)
        if snapshot is None:
            return None
        digest = snapshot.sha256 or hashlib.sha256(snapshot.content.encode("utf-8")).hexdigest()
        if digest == target.sha256:
            return None
        origin, revision = tools.source_provenance(snapshot.path)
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
        snapshot_cache: dict[str, TextSnapshot | None],
        tools: _ReferenceReadTools,
    ) -> AuthoringReference | None:
        snapshot = await self._read_snapshot(match.path, snapshot_cache, tools=tools)
        if snapshot is None:
            return None
        digest = snapshot.sha256 or hashlib.sha256(snapshot.content.encode("utf-8")).hexdigest()
        origin, revision = tools.source_provenance(snapshot.path)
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

    async def _read_snapshot(
        self,
        path: SourcePath,
        cache: dict[str, TextSnapshot | None],
        *,
        tools: _ReferenceReadTools,
    ) -> TextSnapshot | None:
        key = path.value.casefold()
        if key in cache:
            return cache[key]
        result = await tools.read_text(path, self._controls)
        if result.status is OperationStatus.CANCELLED:
            raise asyncio.CancelledError
        snapshot = (
            result.value
            if result.status is OperationStatus.SUCCEEDED and result.value is not None
            else None
        )
        cache[key] = snapshot
        return snapshot

    def _record(self, bundle: AuthoringReferenceBundle, *, stage: str) -> None:
        if self._state_path is None:
            return
        state = _load_or_new_state(self._state_path)
        runs = state["runs"]
        assert isinstance(runs, list)
        references = [_reference_telemetry(item) for item in bundle.references]
        runs.append(
            {
                "stage": stage,
                "reference_ids": list(bundle.evidence_ids),
                "reference_count": len(bundle.references),
                "context_chars": bundle.context_chars,
                "categories": [item.category.value for item in bundle.references],
                "layers": [item.source_layer for item in bundle.references],
                "references": references,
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


def _reference_pass_timeout_seconds(controls: OperationControls) -> float:
    remaining: list[float] = []
    if controls.timeout_seconds is not None:
        remaining.append(controls.timeout_seconds)
    if controls.deadline is not None:
        remaining.append(
            (controls.deadline - datetime.now(timezone.utc)).total_seconds()
        )
    return max(0.0, min(remaining))


def _reference_telemetry(reference: AuthoringReference) -> dict[str, object]:
    return {
        "reference_id": reference.reference_id,
        "category": reference.category.value,
        "source_layer": reference.source_layer,
        "path": reference.path.value,
        "source_origin": reference.source_origin,
        "source_revision": reference.source_revision,
        "sha256": reference.sha256,
        "line_start": reference.line_start,
        "line_end": reference.line_end,
        "reason": reference.reason,
        "truncated": reference.truncated,
    }


def authoring_reference_report_payload(evidence_root: Path) -> dict[str, object] | None:
    path = evidence_root / _STATE_FILE
    if not path.exists() and not path.is_symlink():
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


def _search_terms(goal: str, search_texts: tuple[str, ...]) -> tuple[str, ...]:
    candidates: dict[str, tuple[str, int, int]] = {}
    ordinal = 0
    for piece in (*search_texts, goal):
        for match in _WORD.finditer(piece):
            term = match.group(0)
            if len(term) > _MAX_SEARCH_TERM_CHARS:
                continue
            folded = term.casefold()
            score = _search_term_score(piece, match.start(), match.end(), term)
            existing = candidates.get(folded)
            if existing is None:
                candidates[folded] = (term, score, ordinal)
                ordinal += 1
            elif score > existing[1]:
                candidates[folded] = (existing[0], score, existing[2])
    ordered = sorted(
        candidates.values(),
        key=lambda item: (-item[1], item[2], item[0].casefold()),
    )
    return tuple(item[0] for item in ordered[:_MAX_SEARCH_TERMS])


def _search_term_score(piece: str, start: int, end: int, term: str) -> int:
    score = 0
    before = piece[start - 1] if start else ""
    after = piece[end] if end < len(piece) else ""
    if before == "." or after == ".":
        score += 6
    if after == "(":
        score += 8
    if "_" in term or any(char.isdigit() for char in term):
        score += 4
    letters = [char for char in term if char.isalpha()]
    if letters:
        if any(char.islower() for char in letters) and any(char.isupper() for char in term[1:]):
            score += 4
        elif len(letters) >= 4 and all(char.isupper() for char in letters):
            score += 3
    if len(term) >= 8:
        score += 1
    return score


def _module_class(path: SourcePath) -> str:
    value = path.value.casefold()
    parts = value.split("/")
    if len(parts) >= 3 and parts[0] == "extensions":
        value = "/".join(parts[2:])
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
    line_end = max(1, min(len(lines), _visible_line_count(bounded)))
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
        end = min(end, start + _visible_line_count(bounded) - 1)
    return start, end, bounded, clipped


def _bounded_text(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _visible_line_count(value: str) -> int:
    return max(1, value.count("\n") + (0 if value.endswith("\n") else 1))


def _reference_id(path: SourcePath, digest: str, start: int, end: int, content: str) -> str:
    payload = f"{path.value}\n{digest}\n{start}:{end}\n{content}".encode()
    return "style-ref:" + hashlib.sha256(payload).hexdigest()[:24]


def _references_overlap(left: AuthoringReference, right: AuthoringReference) -> bool:
    return (
        left.path.value.casefold() == right.path.value.casefold()
        and left.sha256 == right.sha256
        and left.line_start <= right.line_end
        and right.line_start <= left.line_end
    )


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
    used_chars = 0
    truncated = False
    for _, item in ordered:
        if any(_references_overlap(item, existing) for existing in selected):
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
            line_end = min(
                item.line_end,
                item.line_start + _visible_line_count(bounded) - 1,
            )
            item = AuthoringReference(
                _reference_id(item.path, item.sha256, item.line_start, line_end, bounded),
                item.category,
                item.path,
                item.source_layer,
                item.source_origin,
                item.source_revision,
                item.sha256,
                item.line_start,
                line_end,
                bounded,
                item.reason,
                True,
            )
            truncated = True
        selected.append(item)
        used_chars += len(item.content)
    return AuthoringReferenceBundle(tuple(selected), truncated)


def _new_state() -> dict[str, object]:
    return {"schema_version": _STATE_SCHEMA_VERSION, "runs": []}


def _load_or_new_state(path: Path) -> dict[str, object]:
    return _load_state(path) if path.exists() or path.is_symlink() else _new_state()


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
    valid_stages = {stage.value for stage in AuthoringReferenceStage}
    valid_categories = {category.value for category in AuthoringReferenceCategory}
    for item in runs:
        if not isinstance(item, dict):
            raise TypeError("authoring reference telemetry run is invalid")
        expected = {
            "stage",
            "reference_ids",
            "reference_count",
            "context_chars",
            "categories",
            "layers",
            "references",
            "base_counterpart_included",
            "truncated",
        }
        if set(item) != expected:
            raise RuntimeError("authoring reference telemetry run schema is invalid")
        if item["stage"] not in valid_stages:
            raise RuntimeError("authoring reference telemetry stage is invalid")
        for key in ("reference_ids", "categories", "layers", "references"):
            if not isinstance(item[key], list):
                raise TypeError("authoring reference telemetry list is invalid")
        for key in ("reference_ids", "categories", "layers"):
            if any(not isinstance(value, str) for value in item[key]):
                raise RuntimeError("authoring reference telemetry list is invalid")
        for key in ("reference_count", "context_chars"):
            if isinstance(item[key], bool) or not isinstance(item[key], int) or item[key] < 0:
                raise RuntimeError("authoring reference telemetry count is invalid")
        reference_count = item["reference_count"]
        context_chars = item["context_chars"]
        assert isinstance(reference_count, int)
        assert isinstance(context_chars, int)
        if reference_count > MAX_AUTHORING_REFERENCES:
            raise RuntimeError("authoring reference telemetry count exceeds the bound")
        if context_chars > MAX_AUTHORING_REFERENCE_CHARS:
            raise RuntimeError("authoring reference telemetry context exceeds the bound")
        references = item["references"]
        reference_ids = item["reference_ids"]
        categories = item["categories"]
        layers = item["layers"]
        assert isinstance(references, list)
        assert isinstance(reference_ids, list)
        assert isinstance(categories, list)
        assert isinstance(layers, list)
        if not all(
            len(values) == reference_count
            for values in (references, reference_ids, categories, layers)
        ):
            raise RuntimeError("authoring reference telemetry selection counts disagree")
        for reference in references:
            _validate_reference_telemetry(reference, valid_categories=valid_categories)
        if reference_ids != [reference["reference_id"] for reference in references]:
            raise RuntimeError("authoring reference telemetry ids disagree")
        if categories != [reference["category"] for reference in references]:
            raise RuntimeError("authoring reference telemetry categories disagree")
        if layers != [reference["source_layer"] for reference in references]:
            raise RuntimeError("authoring reference telemetry layers disagree")
        for key in ("base_counterpart_included", "truncated"):
            if not isinstance(item[key], bool):
                raise TypeError("authoring reference telemetry flag is invalid")
    return raw


def _validate_reference_telemetry(
    value: object,
    *,
    valid_categories: set[str],
) -> None:
    if not isinstance(value, dict):
        raise TypeError("authoring reference telemetry provenance is invalid")
    expected = {
        "reference_id",
        "category",
        "source_layer",
        "path",
        "source_origin",
        "source_revision",
        "sha256",
        "line_start",
        "line_end",
        "reason",
        "truncated",
    }
    if set(value) != expected:
        raise RuntimeError("authoring reference telemetry provenance schema is invalid")
    for key in (
        "reference_id",
        "category",
        "source_layer",
        "path",
        "source_origin",
        "source_revision",
        "sha256",
        "reason",
    ):
        if not isinstance(value[key], str) or not value[key].strip():
            raise RuntimeError("authoring reference telemetry provenance text is invalid")
    if value["category"] not in valid_categories:
        raise RuntimeError("authoring reference telemetry category is invalid")
    try:
        SourcePath(value["path"])
    except ValueError as exc:
        raise RuntimeError("authoring reference telemetry path is invalid") from exc
    digest = value["sha256"].lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise RuntimeError("authoring reference telemetry fingerprint is invalid")
    line_start = value["line_start"]
    line_end = value["line_end"]
    if (
        isinstance(line_start, bool)
        or not isinstance(line_start, int)
        or line_start < 1
        or isinstance(line_end, bool)
        or not isinstance(line_end, int)
        or line_end < line_start
    ):
        raise RuntimeError("authoring reference telemetry line range is invalid")
    if not isinstance(value["truncated"], bool):
        raise TypeError("authoring reference telemetry truncation flag is invalid")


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
