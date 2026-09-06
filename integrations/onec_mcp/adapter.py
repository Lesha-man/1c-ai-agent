from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from tools.onec import (
    DEFAULT_CONTROLS,
    Capability,
    CapabilityManifest,
    CapabilityName,
    ConfigurationTarget,
    Diagnostic,
    EvidenceKind,
    EvidenceRef,
    FailureKind,
    MutationEffect,
    MutationState,
    OperationControls,
    OperationFailure,
    OperationResult,
    OperationScope,
    OperationStatus,
    ResourceKind,
    ResourceRef,
    Retryability,
    ScopeKind,
    SearchMatch,
    SourcePath,
    TestObservation,
    TestScenarioId,
    TextSnapshot,
)

from .source_layout import metadata_root_source_path
from .transport import (
    MAX_STDERR_CHARS,
    McpServerSpec,
    McpTransport,
    McpTransportError,
    NativeReply,
    NativeServer,
    NativeTool,
    SdkStdioTransport,
    TransportFailureKind,
    merge_server_environment,
)

UPSTREAM_REPOSITORY = "Adam-Rubinstein/1C_mcp"
UPSTREAM_REVISION = "a838104bd9ed0083892fc5519d09662b821edeff"
MCP_SDK_VERSION = "1.29.0"
REVISION_MARKER = ".onec-mcp-revision"
MAX_SEARCH_RESULTS = 50
MAX_FILE_BYTES = 200_000
MAX_ARTIFACT_BYTES = 32_768

_SAFE_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
)
_NATIVE_ARTIFACT_KEYS = frozenset(
    {
        "ok",
        "step",
        "message",
        "warning",
        "error",
        "count",
        "truncated",
        "objectsToGet",
        "objectsToCapture",
        "missingForms",
        "missingExt",
        "exitCode",
        "storageOffline",
        "storageError",
        "storageAccessError",
    }
)
_NATIVE_FAILURE_STEP_CODES = {
    "fix_forms_incomplete": "mcp.native.forms-incomplete",
    "fix_configuration_ext_incomplete": "mcp.native.configuration-ext-incomplete",
    "require_storage_for_work": "mcp.native.storage-required",
    "refuse_dev_merge": "mcp.native.refuse-dev-merge",
}


@dataclass(frozen=True, slots=True)
class OneCMcpSettings:
    upstream_root: Path
    python_executable: Path
    source_root: Path
    workspace_root: Path
    evidence_root: Path
    onec_executable: Path | None = None
    disposable_test_infobase: Path | None = None

    def __post_init__(self) -> None:
        upstream = Path(os.path.abspath(self.upstream_root))
        python = Path(os.path.abspath(self.python_executable))
        source = Path(os.path.abspath(self.source_root))
        workspace = Path(os.path.abspath(self.workspace_root))
        evidence = Path(os.path.abspath(self.evidence_root))
        onec = None if self.onec_executable is None else Path(os.path.abspath(self.onec_executable))
        infobase = (
            None
            if self.disposable_test_infobase is None
            else Path(os.path.abspath(self.disposable_test_infobase))
        )
        if evidence == workspace or evidence.is_relative_to(workspace):
            raise ValueError("MCP evidence_root must be outside the mutable workspace")
        if infobase is not None and (evidence == infobase or evidence.is_relative_to(infobase)):
            raise ValueError("MCP evidence_root must be outside the disposable TEST infobase")
        object.__setattr__(self, "upstream_root", upstream)
        object.__setattr__(self, "python_executable", python)
        object.__setattr__(self, "source_root", source)
        object.__setattr__(self, "workspace_root", workspace)
        object.__setattr__(self, "evidence_root", evidence)
        object.__setattr__(self, "onec_executable", onec)
        object.__setattr__(self, "disposable_test_infobase", infobase)

    @property
    def disposable_test_enabled(self) -> bool:
        return self.onec_executable is not None and self.disposable_test_infobase is not None


class OneCMcpTools:
    """Audited 1C_mcp mapping behind the repository-owned OneCTools contract."""

    def __init__(
        self,
        settings: OneCMcpSettings,
        *,
        transport: McpTransport | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport or SdkStdioTransport()
        self._environ = dict(os.environ if environ is None else environ)
        self._materialization_reason = _materialization_reason(settings.upstream_root)
        self._probed: dict[NativeServer, frozenset[NativeTool]] = {}

    def capabilities(self) -> CapabilityManifest:
        materialized = self._materialization_reason is None
        source_available = materialized and self._settings.source_root.is_dir()
        mutation_available = (
            materialized
            and self._settings.disposable_test_enabled
            and self._settings.workspace_root.is_dir()
            and self._settings.onec_executable is not None
            and self._settings.onec_executable.is_file()
            and self._settings.disposable_test_infobase is not None
            and self._settings.disposable_test_infobase.is_dir()
        )
        base_reason = self._materialization_reason
        source_reason = base_reason
        if materialized and not self._settings.source_root.is_dir():
            source_reason = "configured source root does not exist"
        mutation_reason = base_reason
        if materialized and not mutation_available:
            mutation_reason = (
                "MCP mutation is restricted to an explicitly configured disposable TEST infobase"
            )
        unsupported = "1C_mcp adapter does not own this semantic capability"
        return CapabilityManifest(
            (
                Capability(
                    CapabilityName.SEARCH_CODE,
                    source_available,
                    MutationEffect.READ_ONLY,
                    True,
                    False,
                    True,
                    limitations=("audited files_search only",),
                    unavailable_reason=None if source_available else source_reason,
                ),
                Capability(
                    CapabilityName.READ_TEXT,
                    source_available,
                    MutationEffect.READ_ONLY,
                    True,
                    False,
                    True,
                    limitations=("audited files_read under configured source root",),
                    unavailable_reason=None if source_available else source_reason,
                ),
                Capability(
                    CapabilityName.WRITE_TEXT,
                    False,
                    MutationEffect.WORKSPACE,
                    False,
                    True,
                    False,
                    unavailable_reason=unsupported,
                ),
                Capability(
                    CapabilityName.DUMP_OBJECTS,
                    mutation_available,
                    MutationEffect.WORKSPACE,
                    True,
                    True,
                    True,
                    limitations=("targeted dump into disposable TEST workspace only",),
                    unavailable_reason=None if mutation_available else mutation_reason,
                ),
                Capability(
                    CapabilityName.LOAD_CHANGES,
                    mutation_available,
                    MutationEffect.INFOBASE,
                    True,
                    True,
                    True,
                    limitations=("targeted load into disposable TEST infobase only",),
                    unavailable_reason=None if mutation_available else mutation_reason,
                ),
                Capability(
                    CapabilityName.CHECK_CONFIGURATION,
                    False,
                    MutationEffect.READ_ONLY,
                    False,
                    False,
                    False,
                    unavailable_reason=unsupported,
                ),
                Capability(
                    CapabilityName.UPDATE_DATABASE,
                    False,
                    MutationEffect.INFOBASE,
                    False,
                    True,
                    False,
                    unavailable_reason=unsupported,
                ),
                Capability(
                    CapabilityName.RUN_TEST,
                    False,
                    MutationEffect.INFOBASE,
                    False,
                    True,
                    False,
                    unavailable_reason=unsupported,
                ),
            )
        )

    async def probe_capabilities(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> CapabilityManifest:
        for server in (NativeServer.FILES, NativeServer.DUMP, NativeServer.LOAD):
            if server is not NativeServer.FILES and not self._settings.disposable_test_enabled:
                continue
            try:
                self._probed[server] = await self._transport.list_tools(
                    self._server_spec(server), controls
                )
            except McpTransportError as exc:
                if exc.kind is TransportFailureKind.TERMINATION_UNCONFIRMED:
                    raise
                self._probed[server] = frozenset()
        manifest = self.capabilities()
        items: list[Capability] = []
        for item in manifest.capabilities:
            native = _native_for_capability(item.name)
            if native is None or not item.available:
                items.append(item)
                continue
            server, tool = native
            probed = self._probed.get(server)
            if probed is None or tool in probed:
                items.append(item)
            else:
                items.append(
                    Capability(
                        item.name,
                        False,
                        item.mutation_effect,
                        item.supports_partial,
                        item.requires_baseline,
                        item.supports_cancellation,
                        limitations=item.limitations,
                        unavailable_reason="pinned MCP server is missing the audited mapped tool",
                    )
                )
        return CapabilityManifest(tuple(items))

    async def close(self) -> None:
        await self._transport.close()

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        if not query.strip():
            return _invalid_input(
                CapabilityName.SEARCH_CODE, OperationScope.full(), "query is empty"
            )
        unavailable = self._require_available(CapabilityName.SEARCH_CODE, OperationScope.full())
        if unavailable is not None:
            return unavailable
        try:
            reply = await self._transport.call(
                self._server_spec(NativeServer.FILES),
                NativeTool.FILES_SEARCH,
                {
                    "pattern": query,
                    "glob": "*.{bsl,xml,mdo}",
                    "max_results": MAX_SEARCH_RESULTS,
                    "case_insensitive": True,
                },
                controls,
            )
            payload = _require_ok(reply, CapabilityName.SEARCH_CODE)
            hits = payload.get("hits")
            if not isinstance(hits, list):
                raise _protocol("files_search response must contain hits array")
            matches: list[SearchMatch] = []
            for item in hits:
                if not isinstance(item, dict):
                    raise _protocol("files_search hit must be an object")
                rel = item.get("rel")
                text = item.get("text")
                line = item.get("line")
                if not isinstance(rel, str) or not isinstance(text, str):
                    raise _protocol("files_search hit has invalid path/text")
                if isinstance(line, bool) or not isinstance(line, int) or line < 1:
                    raise _protocol("files_search hit has invalid line")
                matches.append(SearchMatch(SourcePath(rel), text[:400], line))
            return OperationResult(
                CapabilityName.SEARCH_CODE,
                OperationStatus.SUCCEEDED,
                reply.duration_seconds,
                OperationScope.full(),
                value=tuple(matches),
                diagnostics=_reply_diagnostics(reply),
            )
        except McpTransportError as exc:
            return _transport_failure(CapabilityName.SEARCH_CODE, OperationScope.full(), exc)

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        unavailable = self._require_available(CapabilityName.READ_TEXT, scope)
        if unavailable is not None:
            return unavailable
        try:
            native_path = _under_root(self._settings.source_root, path)
        except ValueError as exc:
            return _invalid_input(CapabilityName.READ_TEXT, scope, str(exc))
        try:
            reply = await self._transport.call(
                self._server_spec(NativeServer.FILES),
                NativeTool.FILES_READ,
                {"path": str(native_path), "max_bytes": MAX_FILE_BYTES},
                controls,
            )
            payload = _require_ok(reply, CapabilityName.READ_TEXT)
            content = payload.get("content")
            if not isinstance(content, str):
                raise _protocol("files_read response must contain string content")
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.SUCCEEDED,
                reply.duration_seconds,
                scope,
                value=TextSnapshot(path, content),
                diagnostics=_reply_diagnostics(reply),
            )
        except McpTransportError as exc:
            return _transport_failure(CapabilityName.READ_TEXT, scope, exc)

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del content, controls
        scope = OperationScope.partial((ResourceRef.from_source_path(path),))
        return self._unavailable(CapabilityName.WRITE_TEXT, scope)

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        unavailable = self._require_available(CapabilityName.DUMP_OBJECTS, scope)
        if unavailable is not None:
            return unavailable
        if not targets:
            return _invalid_input(CapabilityName.DUMP_OBJECTS, scope, "targets are empty")
        if not _scope_matches_targets(scope, targets):
            return _invalid_input(
                CapabilityName.DUMP_OBJECTS,
                scope,
                "dump scope must be partial and match the requested metadata targets",
            )
        try:
            reply = await self._transport.call(
                self._server_spec(NativeServer.DUMP),
                NativeTool.DUMP_OBJECTS,
                {
                    "objects": [item.reference for item in targets],
                    "target_dir": str(self._settings.workspace_root),
                    "merge_into_repo": False,
                    "confirm_merge_dev": False,
                    "force_full": False,
                    "target": "dev",
                    "manage_session": False,
                    "force_close": False,
                    "reopen_designer": False,
                },
                controls,
            )
            payload = _require_ok(reply, CapabilityName.DUMP_OBJECTS)
            dumped = payload.get("dumpedPaths")
            if not isinstance(dumped, list):
                raise _protocol("dump_objects response must contain dumpedPaths array")
            paths: list[SourcePath] = []
            for value in dumped:
                if not isinstance(value, str):
                    raise _protocol("dumped path must be a string")
                source_path = _workspace_relative(self._settings.workspace_root, Path(value))
                if source_path.value.endswith(
                    ("objects.txt", "designer.out", "ConfigDumpInfo.xml")
                ):
                    continue
                paths.append(source_path)
            if not paths:
                raise _protocol("successful dump_objects returned no source files")
            evidence = tuple(
                EvidenceRef(
                    f"onec-mcp-dump-{uuid4().hex}",
                    EvidenceKind.SOURCE_DUMP,
                    str(_under_root(self._settings.workspace_root, path)),
                )
                for path in paths
            )
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                OperationStatus.SUCCEEDED,
                reply.duration_seconds,
                scope,
                value=tuple(paths),
                affected_resources=scope.resources,
                evidence=evidence,
                diagnostics=_reply_diagnostics(reply),
            )
        except McpTransportError as exc:
            return _transport_failure(CapabilityName.DUMP_OBJECTS, scope, exc, mutating=True)

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        unavailable = self._require_available(CapabilityName.LOAD_CHANGES, scope)
        if unavailable is not None:
            return unavailable
        objects = _metadata_scope_objects(scope)
        if not objects:
            return _invalid_input(
                CapabilityName.LOAD_CHANGES,
                scope,
                "load scope must enumerate metadata objects",
            )
        if not paths:
            return _invalid_input(CapabilityName.LOAD_CHANGES, scope, "load paths are empty")
        try:
            for path in paths:
                _under_root(self._settings.workspace_root, path)
            reply = await self._transport.call(
                self._server_spec(NativeServer.LOAD),
                NativeTool.LOAD_OBJECTS,
                {
                    "objects": objects,
                    "source_dir": str(self._settings.workspace_root),
                    "confirm": True,
                    "storage_captured": False,
                    "storage_aligned": False,
                    "confirm_parent_object": _confirm_parent_object_load(paths, objects),
                    "target": "dev",
                    "manage_session": False,
                    "force_close": False,
                    "reopen_designer": False,
                    "restart_even_on_fail": False,
                },
                controls,
            )
            payload = _require_ok(reply, CapabilityName.LOAD_CHANGES)
            native_evidence = self._write_native_summary(CapabilityName.LOAD_CHANGES, payload)
            return OperationResult(
                CapabilityName.LOAD_CHANGES,
                OperationStatus.SUCCEEDED,
                reply.duration_seconds,
                scope,
                affected_resources=scope.resources,
                evidence=(native_evidence,),
                diagnostics=_reply_diagnostics(reply),
            )
        except McpTransportError as exc:
            return _transport_failure(CapabilityName.LOAD_CHANGES, scope, exc, mutating=True)

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del controls
        return self._unavailable(CapabilityName.CHECK_CONFIGURATION, OperationScope.full())

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        del controls
        return self._unavailable(CapabilityName.UPDATE_DATABASE, OperationScope.full())

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        del scenario, controls
        return self._unavailable(CapabilityName.RUN_TEST, OperationScope.full())

    def _require_available(
        self,
        capability: CapabilityName,
        scope: OperationScope,
    ) -> OperationResult[Any] | None:
        item = self.capabilities().get(capability)
        if item is None or not item.available:
            return self._unavailable(capability, scope)
        native = _native_for_capability(capability)
        if native is not None:
            server, tool = native
            probed = self._probed.get(server)
            if probed is not None and tool not in probed:
                return self._unavailable(capability, scope)
        return None

    def _unavailable(
        self,
        capability: CapabilityName,
        scope: OperationScope,
    ) -> OperationResult[Any]:
        item = self.capabilities().get(capability)
        reason = (
            item.unavailable_reason
            if item is not None and item.unavailable_reason
            else "mapped MCP capability is unavailable"
        )
        return OperationResult(
            capability,
            OperationStatus.UNAVAILABLE,
            0.0,
            scope,
            failure=OperationFailure(
                FailureKind.CAPABILITY_UNAVAILABLE,
                reason,
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )

    def _server_spec(self, server: NativeServer) -> McpServerSpec:
        scripts = {
            NativeServer.FILES: self._settings.upstream_root / "packages/mcp-1c-files/server.py",
            NativeServer.DUMP: self._settings.upstream_root / "packages/mcp-1c-dump/server.py",
            NativeServer.LOAD: self._settings.upstream_root / "packages/mcp-1c-load/server.py",
        }
        safe_env = {
            key: value for key, value in self._environ.items() if key.upper() in _SAFE_ENV_KEYS
        }
        safe_env["CONFIG_DUMP_DIR"] = str(self._settings.source_root)
        if server in {NativeServer.DUMP, NativeServer.LOAD}:
            assert self._settings.onec_executable is not None
            assert self._settings.disposable_test_infobase is not None
            safe_env.update(
                {
                    "ONEC_BIN": str(self._settings.onec_executable),
                    "ONEC_IB_DEV": str(self._settings.disposable_test_infobase),
                    "REPO_CF": str(self._settings.workspace_root),
                    "DUMP_TMP_ROOT": str(self._settings.evidence_root / "native-tmp"),
                }
            )
        shared = self._settings.upstream_root / "packages/shared"
        return McpServerSpec(
            server,
            self._settings.python_executable,
            scripts[server],
            self._settings.upstream_root,
            merge_server_environment(safe_env, shared_package=shared),
        )

    def _write_native_summary(
        self,
        capability: CapabilityName,
        payload: Mapping[str, object],
    ) -> EvidenceRef:
        self._settings.evidence_root.mkdir(parents=True, exist_ok=True)
        sanitized = {
            key: _sanitize_native_value(value)
            for key, value in payload.items()
            if key in _NATIVE_ARTIFACT_KEYS
        }
        data = json.dumps(
            sanitized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(data) > MAX_ARTIFACT_BYTES:
            data = json.dumps(
                {"ok": False, "error": "sanitized native summary exceeded artifact bound"},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        path = self._settings.evidence_root / f"{capability.value}-{uuid4().hex}.json"
        path.write_bytes(data)
        return EvidenceRef(
            f"onec-mcp-{capability.value}-{uuid4().hex}",
            EvidenceKind.NATIVE_RESULT,
            str(path),
            sha256=digest,
            media_type="application/json",
        )


def _materialization_reason(root: Path) -> str | None:
    marker = root / REVISION_MARKER
    if not marker.is_file():
        return "pinned 1C_mcp materialization marker is missing"
    try:
        revision = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return "pinned 1C_mcp materialization marker is unreadable"
    if revision != UPSTREAM_REVISION:
        return "materialized 1C_mcp revision does not match the repository pin"
    for relative in (
        "packages/mcp-1c-files/server.py",
        "packages/mcp-1c-dump/server.py",
        "packages/mcp-1c-load/server.py",
        "packages/shared/onec_mcp_shared/__init__.py",
        "LICENSE",
    ):
        if not (root / relative).is_file():
            return f"pinned 1C_mcp materialization is incomplete: {relative}"
    return None


def _native_for_capability(
    capability: CapabilityName,
) -> tuple[NativeServer, NativeTool] | None:
    return {
        CapabilityName.SEARCH_CODE: (NativeServer.FILES, NativeTool.FILES_SEARCH),
        CapabilityName.READ_TEXT: (NativeServer.FILES, NativeTool.FILES_READ),
        CapabilityName.DUMP_OBJECTS: (NativeServer.DUMP, NativeTool.DUMP_OBJECTS),
        CapabilityName.LOAD_CHANGES: (NativeServer.LOAD, NativeTool.LOAD_OBJECTS),
    }.get(capability)


def _scope_matches_targets(
    scope: OperationScope,
    targets: Sequence[ConfigurationTarget],
) -> bool:
    if scope.kind is not ScopeKind.PARTIAL:
        return False
    expected = {item.reference for item in targets}
    actual = {
        item.identifier for item in scope.resources if item.kind is ResourceKind.METADATA_OBJECT
    }
    return expected == actual and len(actual) == len(scope.resources)


def _metadata_scope_objects(scope: OperationScope) -> list[str]:
    if scope.kind is not ScopeKind.PARTIAL:
        return []
    objects = [
        item.identifier for item in scope.resources if item.kind is ResourceKind.METADATA_OBJECT
    ]
    if len(objects) != len(scope.resources):
        return []
    return objects


def _confirm_parent_object_load(paths: Sequence[SourcePath], objects: Sequence[str]) -> bool:
    expected_roots: list[str] = []
    for value in objects:
        parts = value.split(".")
        if len(parts) != 2:
            continue
        try:
            root = metadata_root_source_path(ConfigurationTarget(parts[0], parts[1]))
        except ValueError:
            return False
        expected_roots.append(root.value.casefold())
    if not expected_roots:
        return False
    root_source_paths = [
        path.value.casefold()
        for path in paths
        if len(path.value.split("/")) == 2 and path.value.casefold().endswith(".xml")
    ]
    return all(
        root_source_paths.count(root) >= expected_roots.count(root) for root in set(expected_roots)
    )


def _under_root(root: Path, path: SourcePath) -> Path:
    base = root.resolve(strict=False)
    candidate = (base / path.value).resolve(strict=False)
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError("source path escapes the configured root") from exc
    return candidate


def _workspace_relative(root: Path, value: Path) -> SourcePath:
    base = root.resolve(strict=False)
    candidate = value if value.is_absolute() else base / value
    resolved = candidate.resolve(strict=False)
    try:
        relative = resolved.relative_to(base)
    except ValueError as exc:
        raise _protocol("dumped path escapes the configured workspace") from exc
    return SourcePath(relative.as_posix())


def _native_failure_diagnostic_code(payload: Mapping[str, object]) -> str:
    step = payload.get("step")
    if isinstance(step, str):
        mapped = _NATIVE_FAILURE_STEP_CODES.get(step.strip().casefold())
        if mapped is not None:
            return mapped
    if payload.get("storageAccessError"):
        return "mcp.native.storage-access-error"
    if payload.get("storageError"):
        return "mcp.native.storage-error"
    if payload.get("storageOffline"):
        return "mcp.native.storage-offline"
    return "mcp.native.operation-failed"


def _require_ok(reply: NativeReply, capability: CapabilityName) -> Mapping[str, object]:
    ok = reply.payload.get("ok")
    if ok is True:
        return reply.payload
    if ok is not False:
        raise _protocol("native MCP response must contain boolean ok")
    message = (
        reply.payload.get("error") or reply.payload.get("message") or "native operation failed"
    )
    if not isinstance(message, str):
        message = "native operation failed"
    diagnostic_code = _native_failure_diagnostic_code(reply.payload)
    if capability in {CapabilityName.DUMP_OBJECTS, CapabilityName.LOAD_CHANGES}:
        raise McpTransportError(
            TransportFailureKind.PROTOCOL,
            message[:2048],
            request_started=True,
            diagnostic_code=diagnostic_code,
        )
    raise McpTransportError(
        TransportFailureKind.PROTOCOL,
        message[:2048],
        request_started=False,
        diagnostic_code=diagnostic_code,
    )


def _protocol(message: str) -> McpTransportError:
    return McpTransportError(TransportFailureKind.PROTOCOL, message, request_started=True)


def _invalid_input(
    capability: CapabilityName,
    scope: OperationScope,
    message: str,
) -> OperationResult[Any]:
    return OperationResult(
        capability,
        OperationStatus.FAILED,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.INVALID_INPUT,
            message[:4096],
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _transport_failure(
    capability: CapabilityName,
    scope: OperationScope,
    exc: McpTransportError,
    *,
    mutating: bool = False,
) -> OperationResult[Any]:
    diagnostics = (
        Diagnostic.bounded(
            exc.diagnostic_code or f"mcp.{exc.kind.value}",
            str(exc),
            exc.stderr_excerpt[-MAX_STDERR_CHARS:],
        ),
    )
    if mutating and exc.request_started:
        return OperationResult(
            capability,
            OperationStatus.UNKNOWN,
            0.0,
            scope,
            diagnostics=diagnostics,
            failure=OperationFailure(
                FailureKind.UNKNOWN_STATE,
                "MCP mutation outcome is unknown; reconcile before any retry",
                Retryability.AFTER_RECONCILIATION,
                MutationState.UNKNOWN,
            ),
        )
    if exc.kind is TransportFailureKind.MISSING_TOOL:
        return OperationResult(
            capability,
            OperationStatus.UNAVAILABLE,
            0.0,
            scope,
            diagnostics=diagnostics,
            failure=OperationFailure(
                FailureKind.CAPABILITY_UNAVAILABLE,
                str(exc)[:4096],
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )
    if exc.kind is TransportFailureKind.CANCELLED:
        return OperationResult(
            capability,
            OperationStatus.CANCELLED,
            0.0,
            scope,
            diagnostics=diagnostics,
            failure=OperationFailure(
                FailureKind.CANCELLED,
                str(exc)[:4096],
                Retryability.NEVER,
                MutationState.NOT_MUTATED,
            ),
        )
    kind = (
        FailureKind.TIMEOUT
        if exc.kind is TransportFailureKind.TIMEOUT
        else FailureKind.TOOL_STARTUP
    )
    retry = Retryability.SAFE
    if exc.kind in {TransportFailureKind.PROTOCOL, TransportFailureKind.CRASH}:
        kind = FailureKind.INTERNAL
    elif exc.kind is TransportFailureKind.TERMINATION_UNCONFIRMED:
        kind = FailureKind.INTERNAL
        retry = Retryability.AFTER_RECONCILIATION
    return OperationResult(
        capability,
        OperationStatus.FAILED,
        0.0,
        scope,
        diagnostics=diagnostics,
        failure=OperationFailure(kind, str(exc)[:4096], retry, MutationState.NOT_MUTATED),
    )


def _reply_diagnostics(reply: NativeReply) -> tuple[Diagnostic, ...]:
    if not reply.stderr_excerpt:
        return ()
    return (
        Diagnostic.bounded(
            "mcp.stderr",
            "pinned MCP server emitted stderr",
            reply.stderr_excerpt,
        ),
    )


def _sanitize_native_value(value: object) -> object:
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str):
            return value[:2048]
        return value
    if isinstance(value, list):
        return [_sanitize_native_value(item) for item in value[:64]]
    if isinstance(value, dict):
        return {
            str(key)[:128]: _sanitize_native_value(item)
            for key, item in list(value.items())[:64]
            if not any(token in str(key).lower() for token in ("password", "secret", "token"))
        }
    return f"<{type(value).__name__}>"
