from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from threading import Event
from time import perf_counter
from typing import cast

from tools.metadata_inspection import (
    MetadataInspection,
    MetadataInspectionRequest,
    MetadataInspectionTools,
)
from tools.onec import (
    DEFAULT_CONTROLS,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    Diagnostic,
    FailureKind,
    MutationState,
    OneCTools,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceRef,
    Retryability,
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
)

from .effective_configuration import (
    EffectiveConfigurationError,
    EffectiveConfigurationManifest,
    ExistingExtensionInput,
    normalize_existing_extensions,
    source_tree_fingerprint,
)

_MAX_SEARCH_RESULTS = 50
_MAX_SEARCH_FILES = 4_000
_MAX_SEARCH_BYTES = 32 * 1024 * 1024
_MAX_SOURCE_FILE_BYTES = 1 * 1024 * 1024
_SEARCH_SUFFIXES = frozenset({".bsl", ".xml", ".mdo"})
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class EffectiveSourceTools:
    """Read-only effective-source overlay around the audited base 1C adapter.

    Pre-existing extension snapshots are immutable task inputs. Search/read may inspect
    them through ``Extensions/<name>/...`` paths, while every mutating capability stays
    owned by the underlying base adapter and rejects paths into these immutable layers.
    """

    def __init__(
        self,
        base: OneCTools,
        *,
        extensions: tuple[ExistingExtensionInput, ...],
        base_origin: str,
        base_revision: str,
        validated_extension_identity: bool = False,
    ) -> None:
        origin = base_origin.strip()
        revision = base_revision.strip()
        if not origin or not revision:
            raise ValueError("effective source base provenance must be explicit")
        if not isinstance(validated_extension_identity, bool):
            raise ValueError("validated extension identity flag must be a boolean")
        normalized_extensions = normalize_existing_extensions(extensions)
        if normalized_extensions:
            manifest = EffectiveConfigurationManifest(origin, revision, normalized_extensions)
            origin = manifest.base_source_origin
            revision = manifest.base_source_revision
            normalized_extensions = manifest.extensions
        self._base = base
        self._extensions = normalized_extensions
        self._by_name = {item.name.casefold(): item for item in self._extensions}
        self._base_origin = origin
        self._base_revision = revision
        self._reuse_validated_extension_identity = (
            validated_extension_identity or not normalized_extensions
        )

    def capabilities(self) -> CapabilityManifest:
        return self._base.capabilities()

    async def close(self) -> None:
        method = getattr(self._base, "close", None)
        if method is not None:
            await method()

    def source_provenance(self, path: SourcePath) -> tuple[str, str]:
        resolved = self._existing_extension_path(path)
        if resolved is None:
            return self._base_origin, self._base_revision
        extension, _ = resolved
        fingerprint = extension.source_fingerprint
        if fingerprint is None:
            raise ValueError("effective extension fingerprint is unavailable")
        return (
            extension.source_origin,
            f"{extension.source_revision}:sha256:{fingerprint}",
        )

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        started = perf_counter()
        base_result = await self._base.search_code(query, controls)
        if base_result.status is not OperationStatus.SUCCEEDED or base_result.value is None:
            return base_result
        if not self._extensions:
            return base_result
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return cast(
                OperationResult[tuple[SearchMatch, ...]],
                _failure(
                    CapabilityName.SEARCH_CODE,
                    OperationStatus.CANCELLED,
                    FailureKind.CANCELLED,
                    Retryability.NEVER,
                    "effective source search was cancelled",
                    perf_counter() - started,
                ),
            )
        remaining = _remaining_timeout(controls, perf_counter() - started)
        if remaining <= 0:
            return cast(
                OperationResult[tuple[SearchMatch, ...]],
                _failure(
                    CapabilityName.SEARCH_CODE,
                    OperationStatus.FAILED,
                    FailureKind.TIMEOUT,
                    Retryability.SAFE,
                    "effective source search exceeded its timeout/deadline",
                    perf_counter() - started,
                ),
            )
        stop = Event()
        worker = asyncio.create_task(
            asyncio.to_thread(self._search_extensions, query, controls, stop)
        )
        try:
            extension_matches = await asyncio.wait_for(
                asyncio.shield(worker),
                timeout=remaining,
            )
        except TimeoutError:
            stop.set()
            with suppress(BaseException):
                await worker
            return cast(
                OperationResult[tuple[SearchMatch, ...]],
                _failure(
                    CapabilityName.SEARCH_CODE,
                    OperationStatus.FAILED,
                    FailureKind.TIMEOUT,
                    Retryability.SAFE,
                    "effective source search exceeded its timeout/deadline",
                    perf_counter() - started,
                ),
            )
        except asyncio.CancelledError:
            stop.set()
            with suppress(BaseException):
                await worker
            raise
        except _EffectiveSourceCancelled:
            return cast(
                OperationResult[tuple[SearchMatch, ...]],
                _failure(
                    CapabilityName.SEARCH_CODE,
                    OperationStatus.CANCELLED,
                    FailureKind.CANCELLED,
                    Retryability.NEVER,
                    "effective source search was cancelled",
                    perf_counter() - started,
                ),
            )
        except EffectiveConfigurationError as exc:
            return cast(
                OperationResult[tuple[SearchMatch, ...]],
                _failure(
                    CapabilityName.SEARCH_CODE,
                    OperationStatus.FAILED,
                    FailureKind.SOURCE_VALIDATION,
                    Retryability.NEVER,
                    str(exc),
                    perf_counter() - started,
                ),
            )

        matches = _fair_bounded_matches(base_result.value, extension_matches, self._extensions)
        return OperationResult(
            CapabilityName.SEARCH_CODE,
            OperationStatus.SUCCEEDED,
            perf_counter() - started,
            OperationScope.full(),
            value=matches,
            diagnostics=base_result.diagnostics,
        )

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        started = perf_counter()
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        try:
            resolved = self._existing_extension_path(path)
        except EffectiveConfigurationError as exc:
            return cast(
                OperationResult[TextSnapshot],
                _failure(
                    CapabilityName.READ_TEXT,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    str(exc),
                    0.0,
                    scope=scope,
                ),
            )
        if resolved is None:
            return await self._base.read_text(path, controls)
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.CANCELLED,
                0.0,
                scope,
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "effective source read was cancelled",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        remaining = _remaining_timeout(controls, 0.0)
        if remaining <= 0:
            return cast(
                OperationResult[TextSnapshot],
                _failure(
                    CapabilityName.READ_TEXT,
                    OperationStatus.FAILED,
                    FailureKind.TIMEOUT,
                    Retryability.SAFE,
                    "effective source read exceeded its timeout/deadline",
                    0.0,
                    scope=scope,
                ),
            )
        extension, relative = resolved
        stop = Event()
        worker = asyncio.create_task(
            asyncio.to_thread(
                self._read_extension,
                extension,
                relative,
                path,
                controls,
                stop,
            )
        )
        try:
            snapshot = await asyncio.wait_for(
                asyncio.shield(worker),
                timeout=remaining,
            )
        except TimeoutError:
            stop.set()
            with suppress(BaseException):
                await worker
            return cast(
                OperationResult[TextSnapshot],
                _failure(
                    CapabilityName.READ_TEXT,
                    OperationStatus.FAILED,
                    FailureKind.TIMEOUT,
                    Retryability.SAFE,
                    "effective source read exceeded its timeout/deadline",
                    perf_counter() - started,
                    scope=scope,
                ),
            )
        except asyncio.CancelledError:
            stop.set()
            with suppress(BaseException):
                await worker
            raise
        except _EffectiveSourceCancelled:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.CANCELLED,
                perf_counter() - started,
                scope,
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "effective source read was cancelled",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        except EffectiveConfigurationError as exc:
            return cast(
                OperationResult[TextSnapshot],
                _failure(
                    CapabilityName.READ_TEXT,
                    OperationStatus.FAILED,
                    FailureKind.SOURCE_VALIDATION,
                    Retryability.NEVER,
                    str(exc),
                    perf_counter() - started,
                    scope=scope,
                ),
            )
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.CANCELLED,
                perf_counter() - started,
                scope,
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "effective source read was cancelled",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            perf_counter() - started,
            scope,
            value=snapshot,
        )

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]:
        method = getattr(self._base, "inspect_metadata", None)
        if method is None:
            raise AttributeError("configured base adapter does not expose inspect_metadata")
        return await cast(MetadataInspectionTools, self._base).inspect_metadata(request, controls)

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        try:
            resolved = self._existing_extension_path(path)
        except EffectiveConfigurationError as exc:
            return cast(
                OperationResult[None],
                _failure(
                    CapabilityName.WRITE_TEXT,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    str(exc),
                    0.0,
                    scope=OperationScope.partial((ResourceRef.from_source_path(path),)),
                ),
            )
        if resolved is not None:
            return cast(
                OperationResult[None],
                _immutable_failure(CapabilityName.WRITE_TEXT, path),
            )
        return await self._base.write_text(path, content, controls)

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        return await self._base.dump_objects(targets, scope, controls)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        try:
            immutable = next(
                (path for path in paths if self._existing_extension_path(path)),
                None,
            )
        except EffectiveConfigurationError as exc:
            return cast(
                OperationResult[None],
                _failure(
                    CapabilityName.LOAD_CHANGES,
                    OperationStatus.FAILED,
                    FailureKind.INVALID_INPUT,
                    Retryability.NEVER,
                    str(exc),
                    0.0,
                    scope=scope,
                ),
            )
        if immutable is not None:
            return cast(
                OperationResult[None],
                _immutable_failure(CapabilityName.LOAD_CHANGES, immutable, scope=scope),
            )
        return await self._base.load_changes(paths, scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._base.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._base.update_database(controls)

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        return await self._base.run_test(scenario, controls)

    def _existing_extension_path(
        self,
        path: SourcePath,
    ) -> tuple[ExistingExtensionInput, SourcePath] | None:
        parts = path.value.split("/")
        if not parts or parts[0].casefold() != "extensions":
            return None
        if len(parts) < 3:
            raise EffectiveConfigurationError(
                "pre-existing extension path must include a known layer and relative source path"
            )
        extension = self._by_name.get(parts[1].casefold())
        if extension is None:
            raise EffectiveConfigurationError(f"unknown pre-existing extension layer: {parts[1]}")
        return extension, SourcePath("/".join(parts[2:]))

    def _search_extensions(
        self,
        query: str,
        controls: OperationControls,
        stop: Event,
    ) -> tuple[SearchMatch, ...]:
        needle = query.casefold()
        if not needle:
            return ()
        self._verify_extensions(controls, stop)
        matches: list[SearchMatch] = []
        files_seen = 0
        bytes_seen = 0
        for extension in self._extensions:
            root = extension.source_root
            layer_matches = 0
            for current, directories, filenames in os.walk(root, followlinks=False):
                if _worker_cancelled(controls, stop):
                    raise _EffectiveSourceCancelled
                current_path = Path(current)
                _assert_real_directory(current_path)
                directories.sort(key=str.casefold)
                filenames.sort(key=str.casefold)
                for name in list(directories):
                    _assert_real_directory(current_path / name)
                for name in filenames:
                    if _worker_cancelled(controls, stop):
                        raise _EffectiveSourceCancelled
                    path = current_path / name
                    if path.suffix.casefold() not in _SEARCH_SUFFIXES:
                        continue
                    info = path.lstat()
                    if _link_like(info) or not stat.S_ISREG(info.st_mode):
                        raise EffectiveConfigurationError(
                            "immutable extension source contains an unsafe file"
                        )
                    files_seen += 1
                    bytes_seen += info.st_size
                    if (
                        files_seen > _MAX_SEARCH_FILES
                        or bytes_seen > _MAX_SEARCH_BYTES
                        or info.st_size > _MAX_SOURCE_FILE_BYTES
                    ):
                        raise EffectiveConfigurationError(
                            "immutable extension source exceeds bounded discovery limits"
                        )
                    try:
                        text = path.read_text(encoding="utf-8-sig")
                    except (OSError, UnicodeError) as exc:
                        raise EffectiveConfigurationError(
                            "immutable extension source file cannot be read as UTF-8"
                        ) from exc
                    relative = path.relative_to(root).as_posix()
                    logical = SourcePath(f"Extensions/{extension.name}/{relative}")
                    if layer_matches >= _MAX_SEARCH_RESULTS:
                        continue
                    for line_number, line in enumerate(text.splitlines(), start=1):
                        if needle in line.casefold():
                            matches.append(SearchMatch(logical, line[:400], line_number))
                            layer_matches += 1
                            if layer_matches >= _MAX_SEARCH_RESULTS:
                                break
        self._verify_extensions(controls, stop)
        return tuple(matches)

    def _read_extension(
        self,
        extension: ExistingExtensionInput,
        relative: SourcePath,
        logical: SourcePath,
        controls: OperationControls,
        stop: Event,
    ) -> TextSnapshot:
        self._verify_extensions(controls, stop)
        root = extension.source_root
        target = Path(os.path.abspath(root / Path(relative.value)))
        if target == root or not target.is_relative_to(root):
            raise EffectiveConfigurationError("immutable extension read escaped its source root")
        try:
            info = target.lstat()
        except OSError as exc:
            raise EffectiveConfigurationError(
                "immutable extension source file is unavailable"
            ) from exc
        if _link_like(info) or not stat.S_ISREG(info.st_mode):
            raise EffectiveConfigurationError("immutable extension source path is not a real file")
        if info.st_size > _MAX_SOURCE_FILE_BYTES:
            raise EffectiveConfigurationError("immutable extension source file exceeds read limit")
        try:
            data = target.read_bytes()
            content = data.decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise EffectiveConfigurationError(
                "immutable extension source file cannot be read as UTF-8"
            ) from exc
        self._verify_extensions(controls, stop)
        return TextSnapshot(logical, content, hashlib.sha256(data).hexdigest())

    def _verify_extensions(self, controls: OperationControls, stop: Event) -> None:
        if self._reuse_validated_extension_identity:
            if _worker_cancelled(controls, stop):
                raise _EffectiveSourceCancelled
            return
        for extension in self._extensions:
            expected = extension.source_fingerprint
            if expected is None:
                raise EffectiveConfigurationError(
                    f"pre-existing extension '{extension.name}' has no source fingerprint"
                )
            try:
                actual = source_tree_fingerprint(
                    extension.source_root,
                    cancelled=lambda: _worker_cancelled(controls, stop),
                )
            except EffectiveConfigurationError:
                if _worker_cancelled(controls, stop):
                    raise _EffectiveSourceCancelled from None
                raise
            if actual != expected:
                raise EffectiveConfigurationError(
                    f"pre-existing extension '{extension.name}' immutable source changed"
                )


class _EffectiveSourceCancelled(RuntimeError):
    pass


def _worker_cancelled(controls: OperationControls, stop: Event) -> bool:
    return stop.is_set() or (
        controls.cancellation is not None and controls.cancellation.is_cancelled
    )


def _fair_bounded_matches(
    base: tuple[SearchMatch, ...],
    extension: tuple[SearchMatch, ...],
    extensions: tuple[ExistingExtensionInput, ...],
) -> tuple[SearchMatch, ...]:
    groups: list[list[SearchMatch]] = [
        sorted(base, key=_match_key),
        *[
            sorted(
                [
                    item
                    for item in extension
                    if item.path.value.casefold().startswith(
                        f"extensions/{source.name}/".casefold()
                    )
                ],
                key=_match_key,
            )
            for source in extensions
        ],
    ]
    result: list[SearchMatch] = []
    index = 0
    while len(result) < _MAX_SEARCH_RESULTS and any(index < len(group) for group in groups):
        for group in groups:
            if index < len(group):
                result.append(group[index])
                if len(result) >= _MAX_SEARCH_RESULTS:
                    break
        index += 1
    return tuple(result)


def _match_key(item: SearchMatch) -> tuple[str, int, str]:
    return item.path.value.casefold(), item.line or 0, item.excerpt


def _immutable_failure(
    operation: CapabilityName,
    path: SourcePath,
    *,
    scope: OperationScope | None = None,
) -> OperationResult[object]:
    effective_scope = scope or OperationScope.partial((ResourceRef.from_source_path(path),))
    return OperationResult(
        operation,
        OperationStatus.FAILED,
        0.0,
        effective_scope,
        failure=OperationFailure(
            FailureKind.INVALID_INPUT,
            "pre-existing extension layers are immutable task inputs",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _failure(
    operation: CapabilityName,
    status: OperationStatus,
    kind: FailureKind,
    retryability: Retryability,
    message: str,
    duration: float,
    *,
    scope: OperationScope | None = None,
) -> OperationResult[object]:
    return OperationResult(
        operation,
        status,
        duration,
        scope or OperationScope.full(),
        diagnostics=(Diagnostic.bounded("effective_source.read_only", message),),
        failure=OperationFailure(
            kind,
            message,
            retryability,
            MutationState.NOT_MUTATED,
        ),
    )


def _remaining_timeout(controls: OperationControls, elapsed: float) -> float:
    values: list[float] = []
    if controls.timeout_seconds is not None:
        values.append(controls.timeout_seconds - elapsed)
    if controls.deadline is not None:
        values.append((controls.deadline - datetime.now(controls.deadline.tzinfo)).total_seconds())
    return min(values) if values else 0.0


def _assert_real_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise EffectiveConfigurationError(
            "immutable extension source directory is unavailable"
        ) from exc
    if _link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise EffectiveConfigurationError("immutable extension source contains an unsafe directory")


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


__all__ = ["EffectiveSourceTools"]
