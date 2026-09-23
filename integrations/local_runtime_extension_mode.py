from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

from agent._executor_types import SourceEdit
from agent._orchestrator_types import OrchestrationResult
from agent._planner_types import Plan
from agent.change_policy import ChangeMode, MutationTarget
from agent.form_executor import FormExecutor
from agent.metadata_plan_executor import MetadataPlanExecutor
from agent.orchestrator import RepairOrchestrator
from agent.report import FinalReport, ToolReportProvenance, build_final_report, persist_final_report
from agent.runtime import RuntimeRunResult
from agent.runtime_store import TaskRunStore
from agent.state import TaskState
from tools.metadata import MetadataMutationRequest
from tools.onec import (
    DEFAULT_CONTROLS,
    ConfigurationTarget,
    OneCTools,
    OperationControls,
    OperationResult,
    OperationStatus,
    SourcePath,
)
from tools.workspace import Workspace, WorkspacePath

from . import local_runtime_base as _base
from .cc_1c_skills.extension_forms import PinnedExtensionFormMaterializer
from .cc_1c_skills.extension_metadata import PinnedExtensionMetadataMaterializer
from .cc_1c_skills.forms import PinnedFormEditor
from .cc_1c_skills.metadata import PinnedMetadataEditor
from .change_mode import ChangeModeError, ChangeTargetStore, PolicyAwareInitialAuthor
from .change_mode_tools import ChangeModeOneCTools
from .disposable_onec import DisposableOneCEnvironment, DisposableOneCError
from .effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionInput,
    ExistingExtensionMutationTarget,
    source_tree_fingerprint,
)
from .extension_form_target import ExtensionFormTargetBinding
from .extension_metadata_target import ExtensionMetadataTargetBinding
from .extension_scoped_workspace import ExtensionScopedRuntimeWorkspace
from .local_runtime_config import LocalRuntimeConfig, LocalTaskPaths
from .onec_cli import AsyncOwnedProcessRunner, resolve_onec_executable
from .onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from .resumable_workspace import ResumableFilesystemWorkspace
from .runtime_tools import ProductOneCTools
from .scoped_workspace import (
    ScopedRuntimeWorkspace,
    copy_extension_source,
    remove_task_extension_source,
)


class _LocalRecovery(_base._LocalRecovery):
    """Compatibility recovery using the public local_runtime binding hook."""

    def __init__(
        self,
        environment: DisposableOneCEnvironment,
        tools: ProductOneCTools | ChangeModeOneCTools,
        config: LocalRuntimeConfig,
        paths: LocalTaskPaths,
        workspace: Workspace,
        bindings: _base._EnvironmentBindings,
        extension: OneCExtensionAdapter | None = None,
    ) -> None:
        # The base recovery only requires replace_test_environment from _tools; the
        # change-mode router intentionally preserves that exact semantic surface.
        super().__init__(
            environment,
            cast(ProductOneCTools, tools),
            config,
            paths,
            workspace,
            bindings,
        )
        self._extension = extension

    async def _recreate_test_environment(self, controls: OperationControls) -> None:
        _assert_selected_existing_source(self._config)
        await self._bindings.mcp.close()
        await self._environment.recreate(controls)
        # Preserve the historical monkeypatch boundary used by recovery tests and integrators.
        from . import local_runtime as public_runtime

        bindings = public_runtime._build_onec_bindings(
            self._config,
            self._paths,
            self._workspace,
            self._environment,
        )
        self._tools.replace_test_environment(mcp=bindings.mcp, cli=bindings.cli)
        self._bindings = bindings

        if (
            isinstance(self._workspace, ScopedRuntimeWorkspace)
            and self._workspace.mutation_target is MutationTarget.EXTENSION
        ):
            if self._extension is None:
                raise _base.LocalRuntimeError(
                    "cannot reconcile extension mutation without the task-owned extension adapter"
                )
            loaded = await self._extension.reload_source(controls)
            if loaded.status is not OperationStatus.SUCCEEDED:
                raise _base.LocalRuntimeError(
                    "failed reloading the task-owned extension after TEST recreation"
                )
            checked = await self._extension.check_configuration(controls)
            if checked.status is not OperationStatus.SUCCEEDED:
                raise _base.LocalRuntimeError(
                    "reloaded extension failed CheckConfig after TEST recreation"
                )
            updated = await self._extension.update_database(controls)
            if updated.status is not OperationStatus.SUCCEEDED:
                raise _base.LocalRuntimeError(
                    "reloaded extension failed UpdateDBCfg after TEST recreation"
                )


class _RoutingOrchestrator:
    def __init__(
        self,
        base: RepairOrchestrator,
        extension: RepairOrchestrator,
        workspace: ScopedRuntimeWorkspace,
    ) -> None:
        self._base = base
        self._extension = extension
        self._workspace = workspace

    async def run(
        self,
        state: TaskState,
        plan: Plan,
        edits: tuple[SourceEdit, ...],
        *,
        now: Callable[[], str],
        controls: OperationControls = DEFAULT_CONTROLS,
    ) -> OrchestrationResult:
        selected = (
            self._extension
            if self._workspace.mutation_target is MutationTarget.EXTENSION
            else self._base
        )
        return await selected.run(state, plan, edits, now=now, controls=controls)


class LocalRuntimeSession(_base.LocalRuntimeSession):
    """Local runtime session with fail-closed durable change-target preflight/reporting."""

    @property
    def tool_provenance(self) -> tuple[ToolReportProvenance, ...]:
        return super().tool_provenance + (
            ToolReportProvenance(
                "extension-load/check/update",
                "official 1C CLI/Designer",
            ),
        )

    async def run(self, *, now: Callable[[], str]) -> RuntimeRunResult:
        if isinstance(self.workspace, ScopedRuntimeWorkspace):
            try:
                _assert_selected_existing_source(self.config)
                ChangeTargetStore(self.paths.task_dir).assert_resume(
                    state=self.store.load_state(),
                    mode=self.config.change_mode,
                    workspace=self.workspace,
                    existing_extension_target=_existing_extension_target(self.config),
                )
            except (ChangeModeError, _base.LocalRuntimeError):
                return _base._sanitized_runtime_failure(
                    self.store,
                    "change-mode resume preflight failed",
                )
        return await super().run(now=now)

    def finalize(self, result: RuntimeRunResult) -> _base.LocalSessionFinalization:
        if isinstance(self.workspace, ScopedRuntimeWorkspace):
            try:
                self.environment.validate_immutable_sources()
            except DisposableOneCError as exc:
                raise _base.LocalRuntimeError(
                    "effective extension source validation failed before final report"
                ) from exc
            manifest = self.store.load_manifest()
            diff, diff_scopes = self.workspace.diff_with_scope_summary(manifest.baseline)
            selected = _selected_existing_extension(self.config)
            if selected is not None:
                _assert_selected_existing_source(self.config)
            payload = build_final_report(
                result.state,
                diff,
                self.model_provenance,
                tool_provenance=self.tool_provenance,
                runtime_blocked=result.runtime_blocked,
                ambiguous_mutation=result.ambiguous_mutation,
                runtime_reason=result.reason,
            ).to_dict()
            payload["changed_resources"] = [item.path.value for item in diff.stats]
        else:
            finalized = super().finalize(result)
            payload = finalized.report.to_dict()
            diff_scopes = {
                MutationTarget.BASE_CONFIGURATION.value: {"changed_files": 0, "paths": []},
                MutationTarget.EXTENSION.value: {"changed_files": 0, "paths": []},
            }
        target = ChangeTargetStore(self.paths.task_dir).load()
        mode = getattr(self.config, "change_mode", ChangeMode.DIRECT)
        mutation_target = (
            None
            if target is None or target.mutation_target is None
            else target.mutation_target.value
        )
        attempts = payload.get("attempts")
        if mutation_target is not None and isinstance(attempts, list):
            for attempt in attempts:
                if isinstance(attempt, dict):
                    attempt["mutation_target"] = mutation_target
        payload.update(
            {
                "change_mode": mode.value,
                "mutation_target": mutation_target,
                "change_policy_reason": None if target is None else target.reason,
                "change_policy_provenance": (
                    None
                    if target is None
                    else {
                        "schema_version": target.schema_version,
                        "plan_id": target.plan_id,
                        "plan_revision": target.plan_revision,
                    }
                ),
                "extension_bindings": (
                    [] if target is None else [item.to_dict() for item in target.extension_bindings]
                ),
                "extension_metadata_bindings": (
                    []
                    if target is None
                    else [item.to_dict() for item in target.extension_metadata_bindings]
                ),
                "extension_form_bindings": (
                    []
                    if target is None
                    else [item.to_dict() for item in target.extension_form_bindings]
                ),
                "diff_scopes": diff_scopes,
                "selected_existing_extension": _selected_existing_extension_report(
                    self.config,
                    self.workspace if isinstance(self.workspace, ScopedRuntimeWorkspace) else None,
                ),
            }
        )
        report = FinalReport(payload)
        path = persist_final_report(self.paths.task_dir, report)
        return _base.LocalSessionFinalization(report, path)


def create_new_local_session(
    config: LocalRuntimeConfig,
    *,
    task_id: str,
    goal: str,
    now: str,
) -> LocalRuntimeSession:
    if not goal.strip():
        raise _base.LocalRuntimeError("task goal must not be empty")
    _base._ensure_task_root(config)
    paths = config.task_paths(task_id)
    extension_source, extension_state = _extension_task_paths(paths)
    if any(
        path.exists()
        for path in (
            paths.task_dir,
            paths.workspace_state_root,
            paths.onec_run_root,
            extension_source,
            extension_state,
        )
    ):
        raise _base.LocalRuntimeError(
            "new task paths already exist; refusing to overwrite runtime state"
        )

    copy_extension_source(_mutation_extension_source_root(config), extension_source)
    try:
        _assert_initial_selected_clone(config, extension_source)
        workspace = ExtensionScopedRuntimeWorkspace(
            config.workspace_root,
            extension_source,
            base_state_root=paths.workspace_state_root,
            extension_state_root=extension_state,
        )
    except BaseException:
        remove_task_extension_source(extension_source)
        raise

    try:
        base_session = _base._build_session(
            config,
            paths,
            task_id=task_id,
            goal=goal,
            workspace=cast(ResumableFilesystemWorkspace, workspace),
            initialized=False,
        )
        session = _upgrade_session(base_session, workspace)
        session.runner.initialize_task(
            session.store,
            task_id=task_id,
            goal=goal,
            now=now,
            max_attempts=config.max_attempts,
        )
        session.initialized = True
        return session
    except BaseException as exc:
        try:
            workspace.cleanup()
        except Exception as cleanup_exc:  # noqa: BLE001
            exc.add_note(f"workspace cleanup also failed: {type(cleanup_exc).__name__}")
        try:
            remove_task_extension_source(extension_source)
        except Exception as cleanup_exc:  # noqa: BLE001
            exc.add_note(f"extension-source cleanup also failed: {type(cleanup_exc).__name__}")
        try:
            _base._cleanup_effective_extension_snapshot(paths)
        except Exception as cleanup_exc:  # noqa: BLE001
            exc.add_note(f"effective-extension cleanup also failed: {type(cleanup_exc).__name__}")
        raise


def resume_local_session(
    config: LocalRuntimeConfig,
    task_dir: Path,
) -> LocalRuntimeSession:
    store = TaskRunStore(task_dir)
    state = store.load_state()
    paths = config.task_paths(state.task_id)
    extension_source, extension_state = _extension_task_paths(paths)
    supplied = Path(os.path.abspath(task_dir))
    if supplied != paths.task_dir or not _base._is_real_directory(supplied):
        raise _base.LocalRuntimeError(
            "resume task path does not match configured task-root identity"
        )
    _assert_selected_existing_source(config)
    manifest = store.load_manifest()
    workspace = ExtensionScopedRuntimeWorkspace.reopen(
        config.workspace_root,
        extension_source,
        base_state_root=paths.workspace_state_root,
        extension_state_root=extension_state,
        workspace_id=manifest.workspace_id,
        snapshots=(manifest.baseline, manifest.checkpoint),
        task_baseline=manifest.baseline,
    )
    try:
        ChangeTargetStore(paths.task_dir).assert_resume(
            state=state,
            mode=config.change_mode,
            workspace=workspace,
            existing_extension_target=_existing_extension_target(config),
        )
    except ChangeModeError as exc:
        raise _base.LocalRuntimeError(
            "durable change-mode target is incompatible with resume configuration"
        ) from exc
    base_session = _base._build_session(
        config,
        paths,
        task_id=state.task_id,
        goal=state.goal,
        workspace=cast(ResumableFilesystemWorkspace, workspace),
        initialized=True,
        store=store,
    )
    return _upgrade_session(base_session, workspace)


def _upgrade_session(
    session: _base.LocalRuntimeSession,
    workspace: ScopedRuntimeWorkspace,
) -> LocalRuntimeSession:
    base_recovery = session.recovery
    base_tools = base_recovery._tools
    extension = _extension_adapter(
        session.config,
        session.paths,
        workspace,
        session.environment,
    )
    policy_extensions = _policy_preexisting_extensions(
        session.config,
        session.environment.settings.preexisting_extensions,
    )
    target_store = ChangeTargetStore(session.paths.task_dir)
    extension_workspace = (
        workspace if isinstance(workspace, ExtensionScopedRuntimeWorkspace) else None
    )
    if (
        extension is not None
        and extension_workspace is None
        and isinstance(extension, OneCExtensionAdapter)
    ):
        raise _base.LocalRuntimeError(
            "extension metadata execution requires the extension-scoped workspace"
        )
    materializer = (
        None
        if extension is None or extension_workspace is None
        else PinnedExtensionMetadataMaterializer(
            extension_workspace.root,
            extension_workspace.extension_root,
            session.config.skills_root,
            AsyncOwnedProcessRunner(),
        )
    )
    form_materializer = (
        None
        if extension is None or extension_workspace is None
        else PinnedExtensionFormMaterializer(
            extension_workspace.root,
            extension_workspace.extension_root,
            session.config.skills_root,
            AsyncOwnedProcessRunner(),
        )
    )
    if isinstance(extension, OneCExtensionAdapter):
        tools = ChangeModeOneCTools(
            base_tools,
            extension,
            workspace,
            extension_metadata_materializer=materializer,
            extension_form_materializer=form_materializer,
            extension_form_binding=lambda target: _extension_form_binding(target_store, target),
            extension_metadata_binding=lambda target: _extension_metadata_binding(
                target_store, target
            ),
            preexisting_extensions=policy_extensions,
        )
    else:
        # Preserve the historical monkeypatch/integrator constructor seam. Production
        # extension mode always uses OneCExtensionAdapter and therefore the full
        # metadata-aware constructor above.
        tools = ChangeModeOneCTools(base_tools, extension, workspace)
    recovery = _LocalRecovery(
        session.environment,
        tools,
        session.config,
        session.paths,
        workspace,
        base_recovery._bindings,
        extension,
    )

    runner = session.runner
    runner._authoring = PolicyAwareInitialAuthor(
        runner._authoring,
        workspace,
        target_store,
        session.store,
        mode=session.config.change_mode,
        allow_direct_fallback=session.config.allow_direct_fallback,
        preexisting_extensions=policy_extensions,
        existing_extension_target=_existing_extension_target(session.config),
    )
    base_orchestrator = cast(RepairOrchestrator, runner._orchestrator)
    base_orchestrator._source_search_invalidator = recovery.invalidate_source_search
    extension_forms = (
        None
        if extension_workspace is None
        else PinnedFormEditor(
            extension_workspace.extension_root,
            session.config.skills_root,
            AsyncOwnedProcessRunner(),
            logical_base_root=extension_workspace.root,
        )
    )
    extension_orchestrator = RepairOrchestrator(
        cast(OneCTools, tools),
        workspace,
        base_orchestrator._retry,
        form_tools=extension_forms,
        disposable_fixture_reconciler=recovery,
        source_search_invalidator=recovery.invalidate_source_search,
    )
    if extension is not None and extension_workspace is not None:
        extension_metadata = PinnedMetadataEditor(
            extension_workspace.extension_root,
            session.config.skills_root,
            AsyncOwnedProcessRunner(),
        )
        extension_orchestrator._metadata_executor = MetadataPlanExecutor(
            extension_metadata,
            cast(OneCTools, tools),
            extension_workspace.metadata_mutation_workspace(),
            initial_dump_additional_paths=_extension_metadata_initial_dump_paths,
        )
    if extension_forms is not None and extension_workspace is not None:
        extension_orchestrator._form_executor = FormExecutor(
            extension_forms,
            cast(OneCTools, tools),
            extension_workspace.form_mutation_workspace(),
        )
    runner._orchestrator = _RoutingOrchestrator(
        base_orchestrator,
        extension_orchestrator,
        workspace,
    )
    runner._interrupted_recovery = recovery

    return LocalRuntimeSession(
        config=session.config,
        paths=session.paths,
        task_id=session.task_id,
        goal=session.goal,
        store=session.store,
        runner=runner,
        request=session.request,
        workspace=cast(ResumableFilesystemWorkspace, workspace),
        environment=session.environment,
        model=session.model,
        recovery=recovery,
        initialized=session.initialized,
        enterprise=session.enterprise,
    )


def _extension_form_binding(
    store: ChangeTargetStore,
    target: ConfigurationTarget,
) -> ExtensionFormTargetBinding | None:
    record = store.load()
    if record is None or record.mutation_target is not MutationTarget.EXTENSION:
        return None
    matches = tuple(item for item in record.extension_form_bindings if item.target == target)
    if len(matches) > 1:
        raise ValueError("durable change target contains duplicate extension form bindings")
    return None if not matches else matches[0]


def _extension_metadata_binding(
    store: ChangeTargetStore,
    target: ConfigurationTarget,
) -> ExtensionMetadataTargetBinding | None:
    record = store.load()
    if record is None or record.mutation_target is not MutationTarget.EXTENSION:
        return None
    matches = tuple(item for item in record.extension_metadata_bindings if item.target == target)
    if len(matches) > 1:
        raise ValueError("durable change target contains duplicate extension metadata bindings")
    return None if not matches else matches[0]


def _extension_metadata_initial_dump_paths(
    request: MetadataMutationRequest,
    result: OperationResult[tuple[SourcePath, ...]],
) -> tuple[WorkspacePath, ...]:
    del request
    if any(item.code == "extension.metadata.materialized" for item in result.diagnostics):
        return (WorkspacePath("Configuration.xml"),)
    return ()


def _extension_adapter(
    config: LocalRuntimeConfig,
    paths: LocalTaskPaths,
    workspace: ScopedRuntimeWorkspace,
    environment: DisposableOneCEnvironment,
) -> OneCExtensionAdapter | None:
    if _mutation_extension_source_root(config) is None:
        return None
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        raise _base.LocalRuntimeError(reason or "1C executable is not configured")
    return OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase_path=environment.infobase_path,
            source_root=workspace.extension_root,
            extension_name=_mutation_extension_name(config),
            evidence_root=paths.evidence_root / "extension-cli",
            executable=executable,
            disposable_test_infobase=True,
            configuration_check_profile=config.configuration_check_profile,
        )
    )


def _policy_preexisting_extensions(
    config: LocalRuntimeConfig,
    extensions: tuple[ExistingExtensionInput, ...],
) -> tuple[ExistingExtensionInput, ...]:
    selected = _selected_existing_extension(config)
    if selected is None:
        return extensions
    matches = tuple(item for item in extensions if item.name.casefold() == selected.name.casefold())
    if len(matches) != 1:
        raise _base.LocalRuntimeError(
            "selected existing extension immutable snapshot is absent or ambiguous"
        )
    if matches[0].manifest_payload() != selected.manifest_payload():
        raise _base.LocalRuntimeError(
            "selected existing extension immutable snapshot identity disagrees with trusted input"
        )
    return tuple(item for item in extensions if item.name.casefold() != selected.name.casefold())


def _selected_existing_extension(config: LocalRuntimeConfig) -> ExistingExtensionInput | None:
    selected = getattr(config, "selected_existing_extension", None)
    if selected is None:
        return None
    if not isinstance(selected, ExistingExtensionInput):
        raise _base.LocalRuntimeError("selected existing extension identity is invalid")
    return selected


def _existing_extension_target(
    config: LocalRuntimeConfig,
) -> ExistingExtensionMutationTarget | None:
    selected = _selected_existing_extension(config)
    if selected is None:
        return None
    fingerprint = selected.source_fingerprint
    if fingerprint is None:
        raise _base.LocalRuntimeError(
            "selected existing extension has no authoritative source fingerprint"
        )
    return ExistingExtensionMutationTarget(selected.name, fingerprint)


def _mutation_extension_source_root(config: LocalRuntimeConfig) -> Path | None:
    selected = _selected_existing_extension(config)
    if selected is not None:
        return selected.source_root
    return getattr(config, "extension_source_root", None)


def _mutation_extension_name(config: LocalRuntimeConfig) -> str:
    selected = _selected_existing_extension(config)
    if selected is not None:
        return selected.name
    value = getattr(config, "extension_name", "OneCAIAgent")
    if not isinstance(value, str) or not value.strip():
        raise _base.LocalRuntimeError("extension name is unavailable")
    return value.strip()


def _assert_selected_existing_source(config: LocalRuntimeConfig) -> ExistingExtensionInput | None:
    selected = _selected_existing_extension(config)
    if selected is None:
        return None
    expected = selected.source_fingerprint
    if expected is None:
        raise _base.LocalRuntimeError(
            "selected existing extension has no authoritative source fingerprint"
        )
    try:
        actual = source_tree_fingerprint(selected.source_root)
    except EffectiveConfigurationError as exc:
        raise _base.LocalRuntimeError(
            "selected existing extension source is unavailable or unsafe"
        ) from exc
    if actual != expected:
        raise _base.LocalRuntimeError(
            "selected existing extension source changed after trusted target selection"
        )
    return selected


def _assert_initial_selected_clone(config: LocalRuntimeConfig, clone_root: Path) -> None:
    selected = _assert_selected_existing_source(config)
    if selected is None:
        return
    expected = selected.source_fingerprint
    assert expected is not None
    try:
        actual = source_tree_fingerprint(clone_root)
    except EffectiveConfigurationError as exc:
        raise _base.LocalRuntimeError(
            "selected existing extension task-owned clone is unavailable or unsafe"
        ) from exc
    if actual != expected:
        raise _base.LocalRuntimeError(
            "selected existing extension task-owned clone differs from its immutable baseline"
        )


def _selected_existing_extension_report(
    config: LocalRuntimeConfig,
    workspace: ScopedRuntimeWorkspace | None,
) -> dict[str, object] | None:
    selected = _selected_existing_extension(config)
    if selected is None:
        return None
    baseline = selected.source_fingerprint
    if baseline is None:
        raise _base.LocalRuntimeError(
            "selected existing extension source fingerprint is unavailable"
        )
    candidate: str | None = None
    if workspace is not None:
        try:
            candidate = source_tree_fingerprint(workspace.extension_root)
        except EffectiveConfigurationError as exc:
            raise _base.LocalRuntimeError(
                "selected existing extension candidate fingerprint is unavailable"
            ) from exc
    return {
        "extension_name": selected.name,
        "source_origin": selected.source_origin,
        "source_revision": selected.source_revision,
        "source_fingerprint": baseline,
        "clone_baseline_fingerprint": baseline,
        "candidate_fingerprint": candidate,
        "effective_manifest_fingerprint": config.effective_configuration_manifest.fingerprint,
        "effective_configuration": config.effective_configuration_manifest.to_dict(),
    }


def _extension_task_paths(paths: LocalTaskPaths) -> tuple[Path, Path]:
    if paths.extension_source_root is None or paths.extension_state_root is None:
        raise _base.LocalRuntimeError("local task paths do not define isolated extension scopes")
    return paths.extension_source_root, paths.extension_state_root


__all__ = [
    "LocalRuntimeSession",
    "_LocalRecovery",
    "create_new_local_session",
    "resume_local_session",
]
