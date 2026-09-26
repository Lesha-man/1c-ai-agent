from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from time import perf_counter
from typing import Protocol

from agent.change_policy import MutationTarget
from tools.acceptance import AcceptanceScenario
from tools.metadata_inspection import MetadataInspection, MetadataInspectionRequest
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
from tools.runtime_diagnostics import (
    EventLogRequest,
    EventLogResult,
    ReadOnlyQueryRequest,
    ReadOnlyQueryResult,
)
from tools.workspace import ChangeKind, WorkspaceDiff, WorkspaceError, WorkspacePath

from .cc_1c_skills.extension_forms import (
    ExtensionFormMaterializationFailureKind,
    ExtensionFormMaterializationReceipt,
    ExtensionFormMaterializationResult,
)
from .cc_1c_skills.extension_metadata import (
    ExtensionMetadataMaterializationFailureKind,
    ExtensionMetadataMaterializationResult,
)
from .cow_runtime_tools import prepare_cow_dump_workspace
from .effective_configuration import ExistingExtensionInput
from .extension_form_target import ExtensionFormTargetBinding, assert_materialized_form_binding
from .form_extension_policy import is_semantically_empty_form_module
from .extension_metadata_policy import ExtensionMetadataPolicyError
from .extension_metadata_target import (
    ExtensionMetadataTargetBinding,
    assert_materialized_target_binding,
)
from .onec_extension import OneCExtensionAdapter
from .runtime_tools import ProductOneCTools
from .scoped_workspace import ScopedRuntimeWorkspace


class ExtensionFormMaterializer(Protocol):
    async def ensure_adopted(
        self,
        binding: ExtensionFormTargetBinding,
        *,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExtensionFormMaterializationResult: ...


class ExtensionMetadataMaterializer(Protocol):
    async def ensure_adopted(
        self,
        target: ConfigurationTarget,
        *,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> ExtensionMetadataMaterializationResult: ...


class ChangeModeOneCTools:
    """Route infobase mutation/check operations to the durably selected source target."""

    def __init__(
        self,
        base: ProductOneCTools,
        extension: OneCExtensionAdapter | None,
        workspace: ScopedRuntimeWorkspace,
        *,
        extension_metadata_materializer: ExtensionMetadataMaterializer | None = None,
        extension_form_materializer: ExtensionFormMaterializer | None = None,
        extension_form_binding: Callable[[ConfigurationTarget], ExtensionFormTargetBinding | None]
        | None = None,
        extension_metadata_binding: Callable[
            [ConfigurationTarget], ExtensionMetadataTargetBinding | None
        ]
        | None = None,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
    ) -> None:
        self._base = base
        self._extension = extension
        self._workspace = workspace
        self._extension_metadata_materializer = extension_metadata_materializer
        self._extension_form_materializer = extension_form_materializer
        self._extension_form_binding = extension_form_binding
        self._extension_metadata_binding = extension_metadata_binding
        self._preexisting_extensions = preexisting_extensions

    def replace_test_environment(self, *, mcp: OneCTools, cli: OneCTools) -> None:
        self._base.replace_test_environment(mcp=mcp, cli=cli)

    def capabilities(self) -> CapabilityManifest:
        base = self._base.capabilities()
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return base
        if self._extension is None:
            return CapabilityManifest(
                tuple(
                    _extension_unavailable(item)
                    if item.name
                    in {
                        CapabilityName.LOAD_CHANGES,
                        CapabilityName.CHECK_CONFIGURATION,
                        CapabilityName.UPDATE_DATABASE,
                    }
                    else item
                    for item in base.capabilities
                )
            )
        extension = self._extension.capabilities()
        replacements = {item.name: item for item in extension.capabilities}
        return CapabilityManifest(
            tuple(replacements.get(item.name, item) for item in base.capabilities)
        )

    async def search_code(
        self,
        query: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SearchMatch, ...]]:
        return await self._base.search_code(query, controls)

    async def read_text(
        self,
        path: SourcePath,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TextSnapshot]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.read_text(path, controls)
        started = perf_counter()
        if controls.cancellation is not None and controls.cancellation.is_cancelled:
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.CANCELLED,
                0.0,
                OperationScope.partial((ResourceRef.from_source_path(path),)),
                failure=OperationFailure(
                    FailureKind.CANCELLED,
                    "extension source read cancelled before I/O",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        try:
            raw = self._workspace.read_bytes(WorkspacePath(path.value))
            content = raw.decode("utf-8")
        except (WorkspaceError, UnicodeError):
            return OperationResult(
                CapabilityName.READ_TEXT,
                OperationStatus.FAILED,
                max(0.0, perf_counter() - started),
                OperationScope.partial((ResourceRef.from_source_path(path),)),
                failure=OperationFailure(
                    FailureKind.SOURCE_VALIDATION,
                    "selected extension source is unavailable or not UTF-8",
                    Retryability.NEVER,
                    MutationState.NOT_MUTATED,
                ),
            )
        return OperationResult(
            CapabilityName.READ_TEXT,
            OperationStatus.SUCCEEDED,
            max(0.0, perf_counter() - started),
            OperationScope.partial((ResourceRef.from_source_path(path),)),
            value=TextSnapshot(path, content, hashlib.sha256(raw).hexdigest()),
        )

    async def inspect_metadata(
        self,
        request: MetadataInspectionRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[MetadataInspection]:
        return await self._base.inspect_metadata(request, controls)

    async def read_only_query(
        self,
        request: ReadOnlyQueryRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[ReadOnlyQueryResult]:
        return await self._base.read_only_query(request, controls)

    async def read_event_log(
        self,
        request: EventLogRequest,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[EventLogResult]:
        return await self._base.read_event_log(request, controls)

    async def write_text(
        self,
        path: SourcePath,
        content: str,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        return await self._base.write_text(path, content, controls)

    async def dump_objects(
        self,
        targets: Sequence[ConfigurationTarget],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[tuple[SourcePath, ...]]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.dump_objects(targets, scope, controls)
        if self._extension is None:
            return _extension_unavailable_dump(scope)

        requested = tuple(targets)
        prepared_controls, preparation_failure = await prepare_cow_dump_workspace(
            self._workspace,
            requested,
            scope,
            controls,
            additional_paths=(WorkspacePath("Configuration.xml"),),
        )
        if preparation_failure is not None:
            return preparation_failure
        controls = prepared_controls

        form_binding: ExtensionFormTargetBinding | None = None
        if len(requested) == 1 and self._extension_form_binding is not None:
            try:
                form_binding = self._extension_form_binding(requested[0])
            except (ValueError, TypeError) as exc:
                return _extension_metadata_input_failure(scope, str(exc))
        if form_binding is not None and self._extension_form_materializer is not None:
            try:
                materialization_snapshot = self._workspace.create_attempt_snapshot()
            except WorkspaceError:
                return _extension_metadata_input_failure(
                    scope,
                    "cannot snapshot task extension before managed-form adoption",
                )
            materialized_form = await self._extension_form_materializer.ensure_adopted(
                form_binding,
                preexisting_extensions=self._preexisting_extensions,
                controls=controls,
            )
            try:
                materialization_diff = self._workspace.diff(
                    materialization_snapshot,
                    max_patch_chars=1,
                )
            except WorkspaceError:
                if materialized_form.succeeded:
                    form_receipt = materialized_form.receipt
                    assert form_receipt is not None
                    reported_mutated = form_receipt.created
                else:
                    failure = materialized_form.failure
                    assert failure is not None
                    reported_mutated = failure.mutation_state is not MutationState.NOT_MUTATED
                return _form_materialization_diff_failure(
                    materialized_form,
                    scope,
                    "cannot attest managed-form adoption diff",
                    mutated=reported_mutated,
                )
            if not materialized_form.succeeded:
                return _form_materialization_failure(
                    materialized_form,
                    scope,
                    observed_mutated=not materialization_diff.is_empty,
                )
            form_receipt = materialized_form.receipt
            assert form_receipt is not None
            materialization_error = _form_materialization_diff_error(
                form_binding,
                materialized_form,
                materialization_diff,
            )
            if materialization_error is None:
                materialization_error = _changed_form_module_error(
                    self._workspace,
                    form_binding,
                    materialization_diff,
                    label="managed-form adoption",
                )
            if materialization_error is not None:
                return _form_materialization_diff_failure(
                    materialized_form,
                    scope,
                    materialization_error,
                    mutated=not materialization_diff.is_empty,
                )
            try:
                assert_materialized_form_binding(
                    form_binding,
                    base_representation_sha256=form_receipt.representation.base_representation_sha256,
                    base_form_uuid=form_receipt.representation.base_form_uuid,
                )
            except (ValueError, TypeError) as exc:
                return _form_materialization_diff_failure(
                    materialized_form,
                    scope,
                    str(exc),
                    mutated=not materialization_diff.is_empty,
                )
            form_path = SourcePath(_form_source_path(form_binding))
            if form_receipt.created:
                return OperationResult(
                    CapabilityName.DUMP_OBJECTS,
                    OperationStatus.SUCCEEDED,
                    materialized_form.duration_seconds,
                    scope,
                    value=(form_path,),
                    affected_resources=scope.resources,
                    evidence=(_form_materializer_evidence(form_receipt),),
                    diagnostics=(
                        *materialized_form.diagnostics,
                        Diagnostic.bounded(
                            "extension.form.materialized",
                            (
                                f"target={form_binding.target.reference}; "
                                f"form={form_binding.form_name}; source={form_path.value}"
                            ),
                        ),
                    ),
                )
            dumped = await self._extension.dump_objects(requested, scope, controls)
            if not dumped.succeeded:
                return dumped
            try:
                authoritative_dump_diff = self._workspace.diff(
                    materialization_snapshot,
                    max_patch_chars=1,
                )
            except WorkspaceError:
                return _form_materialization_diff_failure(
                    materialized_form,
                    scope,
                    "cannot attest authoritative managed-form dump diff",
                    mutated=True,
                    additional_duration_seconds=dumped.duration_seconds,
                )
            dump_diff_error = _form_authoritative_dump_diff_error(
                form_binding,
                authoritative_dump_diff,
            )
            if dump_diff_error is None:
                dump_diff_error = _changed_form_module_error(
                    self._workspace,
                    form_binding,
                    authoritative_dump_diff,
                    label="authoritative managed-form dump",
                )
            if dump_diff_error is not None:
                return _form_materialization_diff_failure(
                    materialized_form,
                    scope,
                    dump_diff_error,
                    mutated=not authoritative_dump_diff.is_empty,
                    additional_duration_seconds=dumped.duration_seconds,
                )
            try:
                self._workspace.read_bytes(WorkspacePath(form_path.value))
            except WorkspaceError:
                return _extension_metadata_input_failure(
                    scope,
                    "authoritative extension dump did not reproduce the bound managed form",
                )
            try:
                post_dump_snapshot = self._workspace.create_attempt_snapshot()
            except WorkspaceError:
                return _form_materialization_diff_failure(
                    materialized_form,
                    scope,
                    "cannot snapshot authoritative managed form before revalidation",
                    mutated=not authoritative_dump_diff.is_empty,
                    additional_duration_seconds=dumped.duration_seconds,
                )
            post_dump = await self._extension_form_materializer.ensure_adopted(
                form_binding,
                preexisting_extensions=self._preexisting_extensions,
                controls=controls,
            )
            authoritative_dump_mutated = not authoritative_dump_diff.is_empty
            try:
                post_dump_diff = self._workspace.diff(
                    post_dump_snapshot,
                    max_patch_chars=1,
                )
            except WorkspaceError:
                return _form_materialization_diff_failure(
                    post_dump,
                    scope,
                    "cannot attest managed-form post-dump revalidation diff",
                    mutated=True,
                    additional_duration_seconds=(
                        dumped.duration_seconds + materialized_form.duration_seconds
                    ),
                )
            post_dump_mutated = authoritative_dump_mutated or not post_dump_diff.is_empty
            if not post_dump.succeeded:
                return _form_materialization_failure(
                    post_dump,
                    scope,
                    observed_mutated=post_dump_mutated,
                    additional_duration_seconds=(
                        dumped.duration_seconds + materialized_form.duration_seconds
                    ),
                )
            post_dump_receipt = post_dump.receipt
            assert post_dump_receipt is not None
            post_dump_error = _form_materialization_diff_error(
                form_binding,
                post_dump,
                post_dump_diff,
            )
            if post_dump_error is not None:
                return _form_materialization_diff_failure(
                    post_dump,
                    scope,
                    post_dump_error,
                    mutated=post_dump_mutated,
                    additional_duration_seconds=(
                        dumped.duration_seconds + materialized_form.duration_seconds
                    ),
                )
            try:
                assert_materialized_form_binding(
                    form_binding,
                    base_representation_sha256=(
                        post_dump_receipt.representation.base_representation_sha256
                    ),
                    base_form_uuid=post_dump_receipt.representation.base_form_uuid,
                )
            except (ValueError, TypeError) as exc:
                return _form_materialization_diff_failure(
                    post_dump,
                    scope,
                    str(exc),
                    mutated=post_dump_mutated,
                    additional_duration_seconds=(
                        dumped.duration_seconds + materialized_form.duration_seconds
                    ),
                )
            if post_dump_receipt.created:
                return _form_materialization_diff_failure(
                    post_dump,
                    scope,
                    "authoritative managed-form dump unexpectedly required re-adoption",
                    mutated=True,
                    additional_duration_seconds=(
                        dumped.duration_seconds + materialized_form.duration_seconds
                    ),
                )
            return OperationResult(
                CapabilityName.DUMP_OBJECTS,
                dumped.status,
                (
                    dumped.duration_seconds
                    + materialized_form.duration_seconds
                    + post_dump.duration_seconds
                ),
                scope,
                value=(form_path,),
                affected_resources=dumped.affected_resources,
                evidence=(*dumped.evidence, _form_materializer_evidence(form_receipt)),
                diagnostics=(*materialized_form.diagnostics, *dumped.diagnostics),
            )

        binding: ExtensionMetadataTargetBinding | None = None
        if len(requested) == 1 and self._extension_metadata_binding is not None:
            try:
                binding = self._extension_metadata_binding(requested[0])
            except (ValueError, TypeError) as exc:
                return _extension_metadata_input_failure(scope, str(exc))
        if binding is None or self._extension_metadata_materializer is None:
            return await self._extension.dump_objects(requested, scope, controls)

        materialized = await self._extension_metadata_materializer.ensure_adopted(
            requested[0],
            preexisting_extensions=self._preexisting_extensions,
            controls=controls,
        )
        if not materialized.succeeded:
            return _materialization_failure(materialized, scope)
        metadata_receipt = materialized.receipt
        assert metadata_receipt is not None
        try:
            if (
                metadata_receipt.binding.target != binding.target
                or metadata_receipt.binding.source_path != binding.source_path
            ):
                raise ExtensionMetadataPolicyError(
                    "materialized adopted object does not match the durable metadata target"
                )
            assert_materialized_target_binding(
                binding,
                base_source_sha256=metadata_receipt.binding.base_source_sha256,
                base_object_uuid=metadata_receipt.binding.base_object_uuid,
            )
        except (ExtensionMetadataPolicyError, ValueError) as exc:
            return _materialization_binding_failure(materialized, scope, str(exc))

        if not metadata_receipt.created:
            return await self._extension.dump_objects(requested, scope, controls)
        source = SourcePath(binding.source_path.value)
        provenance = metadata_receipt.provenance
        return OperationResult(
            CapabilityName.DUMP_OBJECTS,
            OperationStatus.SUCCEEDED,
            materialized.duration_seconds,
            scope,
            value=(source,),
            affected_resources=scope.resources,
            evidence=(
                EvidenceRef(
                    f"extension-metadata-materializer:{provenance.script_sha256[:16]}",
                    EvidenceKind.OTHER,
                    f"{provenance.repository}@{provenance.revision}:{provenance.script_path}",
                    provenance.script_sha256,
                    "text/x-powershell",
                ),
            ),
            diagnostics=(
                *materialized.diagnostics,
                Diagnostic.bounded(
                    "extension.metadata.materialized",
                    f"target={binding.target.reference}; source={binding.source_path.value}",
                ),
            ),
        )

    async def load_changes(
        self,
        paths: Sequence[SourcePath],
        scope: OperationScope,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.load_changes(paths, scope, controls)
        if self._extension is None:
            return _extension_unavailable_result(CapabilityName.LOAD_CHANGES, scope)
        return await self._extension.load_changes(tuple(paths), scope, controls)

    async def check_configuration(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.check_configuration(controls)
        if self._extension is None:
            return _extension_unavailable_result(
                CapabilityName.CHECK_CONFIGURATION,
                OperationScope.full(),
            )
        return await self._extension.check_configuration(controls)

    async def update_database(
        self,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[None]:
        if self._workspace.mutation_target is not MutationTarget.EXTENSION:
            return await self._base.update_database(controls)
        if self._extension is None:
            return _extension_unavailable_result(
                CapabilityName.UPDATE_DATABASE,
                OperationScope.full(),
            )
        return await self._extension.update_database(controls)

    async def run_test(
        self,
        scenario: TestScenarioId,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        return await self._base.run_test(scenario, controls)

    async def run_acceptance(
        self,
        scenario: AcceptanceScenario,
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OperationResult[TestObservation]:
        return await self._base.run_acceptance(scenario, controls)


def _extension_unavailable_dump(
    scope: OperationScope,
) -> OperationResult[tuple[SourcePath, ...]]:
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        OperationStatus.UNAVAILABLE,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            "no validated task extension source is configured",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _form_materializer_evidence(
    receipt: ExtensionFormMaterializationReceipt,
) -> EvidenceRef:
    script = receipt.provenance.scripts[0]
    return EvidenceRef(
        f"extension-form-materializer:{script.script_sha256[:16]}",
        EvidenceKind.OTHER,
        (f"{receipt.provenance.repository}@{receipt.provenance.revision}:{script.script_path}"),
        script.script_sha256,
        "text/x-powershell",
    )


def _form_source_path(binding: ExtensionFormTargetBinding) -> str:
    directory = "Catalogs" if binding.target.object_type == "Catalog" else "Documents"
    return f"{directory}/{binding.target.name}/Forms/{binding.form_name}/Ext/Form.xml"


def _form_materialization_allowed_paths(
    binding: ExtensionFormTargetBinding,
) -> frozenset[WorkspacePath]:
    directory = "Catalogs" if binding.target.object_type == "Catalog" else "Documents"
    object_root = f"extension/{directory}/{binding.target.name}"
    form_root = f"{object_root}/Forms/{binding.form_name}"
    return frozenset(
        {
            WorkspacePath("extension/Configuration.xml"),
            WorkspacePath(f"{object_root}.xml"),
            WorkspacePath(f"{form_root}.xml"),
            WorkspacePath(f"{form_root}/Ext/Form.xml"),
            WorkspacePath(f"{form_root}/Ext/Form/Module.bsl"),
        }
    )


def _changed_form_module_error(
    workspace: ScopedRuntimeWorkspace,
    binding: ExtensionFormTargetBinding,
    diff: WorkspaceDiff,
    *,
    label: str,
) -> str | None:
    directory = "Catalogs" if binding.target.object_type == "Catalog" else "Documents"
    relative = WorkspacePath(
        f"{directory}/{binding.target.name}/Forms/{binding.form_name}/Ext/Form/Module.bsl"
    )
    public = WorkspacePath(f"extension/{relative.value}")
    if all(item.path != public for item in diff.stats):
        return None
    try:
        raw = workspace.read_bytes(relative)
    except WorkspaceError:
        return f"{label} changed the form Module.bsl but its bytes are unavailable"
    if not is_semantically_empty_form_module(raw):
        return f"{label} changed a non-empty form Module.bsl"
    return None


def _form_materialization_diff_error(
    binding: ExtensionFormTargetBinding,
    result: ExtensionFormMaterializationResult,
    diff: WorkspaceDiff,
) -> str | None:
    receipt = result.receipt
    assert receipt is not None
    changed = tuple(item.path for item in diff.stats)
    if not receipt.created:
        if changed:
            return "managed-form adoption reported no mutation but changed the workspace"
        return None
    if not changed:
        return "managed-form adoption reported creation without a workspace diff"
    required_form = WorkspacePath(f"extension/{_form_source_path(binding)}")
    if required_form not in changed:
        return "managed-form adoption did not materialize the requested Form.xml"
    deleted = [item.path.value for item in diff.stats if item.kind is ChangeKind.DELETED]
    if deleted:
        return "managed-form adoption deleted source paths: " + ", ".join(deleted)
    allowed = _form_materialization_allowed_paths(binding)
    unrelated = [path.value for path in changed if path not in allowed]
    if unrelated:
        return "managed-form adoption changed unrelated source paths: " + ", ".join(unrelated)
    return None


def _form_authoritative_dump_diff_error(
    binding: ExtensionFormTargetBinding,
    diff: WorkspaceDiff,
) -> str | None:
    deleted = [item.path.value for item in diff.stats if item.kind is ChangeKind.DELETED]
    if deleted:
        return "authoritative managed-form dump deleted source paths: " + ", ".join(deleted)
    allowed = _form_materialization_allowed_paths(binding)
    unrelated = [item.path.value for item in diff.stats if item.path not in allowed]
    if unrelated:
        return "authoritative managed-form dump changed unrelated source paths: " + ", ".join(
            unrelated
        )
    return None


def _form_materialization_diff_failure(
    result: ExtensionFormMaterializationResult,
    scope: OperationScope,
    message: str,
    *,
    mutated: bool,
    additional_duration_seconds: float = 0.0,
) -> OperationResult[tuple[SourcePath, ...]]:
    state = MutationState.MUTATED if mutated else MutationState.NOT_MUTATED
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        OperationStatus.FAILED,
        result.duration_seconds + additional_duration_seconds,
        scope,
        affected_resources=scope.resources if mutated else (),
        diagnostics=result.diagnostics,
        failure=OperationFailure(
            FailureKind.DUMP if mutated else FailureKind.SOURCE_VALIDATION,
            message[:4096],
            Retryability.AFTER_RECONCILIATION if mutated else Retryability.NEVER,
            state,
        ),
    )


def _form_materialization_failure(
    result: ExtensionFormMaterializationResult,
    scope: OperationScope,
    *,
    observed_mutated: bool = False,
    additional_duration_seconds: float = 0.0,
) -> OperationResult[tuple[SourcePath, ...]]:
    failure = result.failure
    assert failure is not None
    kind = {
        ExtensionFormMaterializationFailureKind.INVALID_REQUEST: FailureKind.INVALID_INPUT,
        ExtensionFormMaterializationFailureKind.SOURCE_VALIDATION: FailureKind.SOURCE_VALIDATION,
        ExtensionFormMaterializationFailureKind.BORROW_STARTUP: FailureKind.TOOL_STARTUP,
        ExtensionFormMaterializationFailureKind.BORROW_FAILED: FailureKind.DUMP,
        ExtensionFormMaterializationFailureKind.TIMEOUT: FailureKind.TIMEOUT,
        ExtensionFormMaterializationFailureKind.CANCELLED: FailureKind.CANCELLED,
        ExtensionFormMaterializationFailureKind.UNKNOWN_STATE: FailureKind.UNKNOWN_STATE,
    }[failure.kind]
    state = failure.mutation_state
    retryability = failure.retryability
    status = result.status
    if state is not MutationState.UNKNOWN and observed_mutated:
        state = MutationState.MUTATED
        retryability = Retryability.AFTER_RECONCILIATION
    if state is MutationState.MUTATED and kind in {
        FailureKind.INVALID_INPUT,
        FailureKind.SOURCE_VALIDATION,
        FailureKind.TOOL_STARTUP,
        FailureKind.CANCELLED,
    }:
        kind = FailureKind.DUMP
        status = OperationStatus.FAILED
    affected = scope.resources if state is MutationState.MUTATED else ()
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        status,
        result.duration_seconds + additional_duration_seconds,
        scope,
        affected_resources=affected,
        diagnostics=result.diagnostics,
        failure=OperationFailure(
            kind,
            failure.message,
            retryability,
            state,
        ),
    )


def _extension_metadata_input_failure(
    scope: OperationScope,
    message: str,
) -> OperationResult[tuple[SourcePath, ...]]:
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        OperationStatus.FAILED,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.INVALID_INPUT,
            message[:4096] or "extension metadata binding is invalid",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


def _materialization_failure(
    result: ExtensionMetadataMaterializationResult,
    scope: OperationScope,
) -> OperationResult[tuple[SourcePath, ...]]:
    failure = result.failure
    assert failure is not None
    kind = {
        ExtensionMetadataMaterializationFailureKind.INVALID_REQUEST: FailureKind.INVALID_INPUT,
        ExtensionMetadataMaterializationFailureKind.SOURCE_VALIDATION: FailureKind.SOURCE_VALIDATION,
        ExtensionMetadataMaterializationFailureKind.BORROW_STARTUP: FailureKind.TOOL_STARTUP,
        ExtensionMetadataMaterializationFailureKind.BORROW_FAILED: FailureKind.DUMP,
        ExtensionMetadataMaterializationFailureKind.TIMEOUT: FailureKind.TIMEOUT,
        ExtensionMetadataMaterializationFailureKind.CANCELLED: FailureKind.CANCELLED,
        ExtensionMetadataMaterializationFailureKind.UNKNOWN_STATE: FailureKind.UNKNOWN_STATE,
    }[failure.kind]
    status = result.status
    retryability = failure.retryability
    if failure.mutation_state is MutationState.MUTATED and kind in {
        FailureKind.INVALID_INPUT,
        FailureKind.SOURCE_VALIDATION,
        FailureKind.CANCELLED,
    }:
        kind = FailureKind.DUMP
        status = OperationStatus.FAILED
    affected = scope.resources if failure.mutation_state is MutationState.MUTATED else ()
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        status,
        result.duration_seconds,
        scope,
        affected_resources=affected,
        diagnostics=result.diagnostics,
        failure=OperationFailure(
            kind,
            failure.message,
            retryability,
            failure.mutation_state,
        ),
    )


def _materialization_binding_failure(
    result: ExtensionMetadataMaterializationResult,
    scope: OperationScope,
    message: str,
) -> OperationResult[tuple[SourcePath, ...]]:
    receipt = result.receipt
    mutated = receipt is not None and receipt.created
    state = MutationState.MUTATED if mutated else MutationState.NOT_MUTATED
    return OperationResult(
        CapabilityName.DUMP_OBJECTS,
        OperationStatus.FAILED,
        result.duration_seconds,
        scope,
        affected_resources=scope.resources if mutated else (),
        diagnostics=result.diagnostics,
        failure=OperationFailure(
            FailureKind.DUMP if mutated else FailureKind.SOURCE_VALIDATION,
            message[:4096],
            Retryability.AFTER_RECONCILIATION if mutated else Retryability.NEVER,
            state,
        ),
    )


def _extension_unavailable(capability: Capability) -> Capability:
    return Capability(
        capability.name,
        False,
        capability.mutation_effect,
        capability.supports_partial,
        capability.requires_baseline,
        capability.supports_cancellation,
        limitations=capability.limitations,
        unavailable_reason="no validated task extension source is configured",
    )


def _extension_unavailable_result(
    operation: CapabilityName,
    scope: OperationScope,
) -> OperationResult[None]:
    return OperationResult(
        operation,
        OperationStatus.UNAVAILABLE,
        0.0,
        scope,
        failure=OperationFailure(
            FailureKind.CAPABILITY_UNAVAILABLE,
            "no validated task extension source is configured",
            Retryability.NEVER,
            MutationState.NOT_MUTATED,
        ),
    )


__all__ = ["ChangeModeOneCTools"]
