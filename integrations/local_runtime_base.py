from __future__ import annotations

import asyncio
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent._planner_types import Plan
from agent.authoring import InitialEditAuthor
from agent.change_policy import ChangeMode, MutationTarget
from agent.discovery import (
    DiscoveryEngine,
    DiscoveryExternalContext,
    DiscoveryProvenance,
    DiscoveryRequest,
    DiscoverySourceKind,
)
from agent.orchestrator import RepairOrchestrator
from agent.planner import Planner
from agent.report import (
    FinalReport,
    ModelReportProvenance,
    ToolReportProvenance,
    build_final_report,
    persist_final_report,
)
from agent.retry import RetryController
from agent.runtime import InterruptedRunRecovery, RuntimeIdentity, RuntimeRunResult, TaskRunner
from agent.runtime_store import MutationWindowStatus, TaskRunStore, config_fingerprint
from agent.state import (
    EvidenceKind,
    EvidenceRef,
    MutationResolution,
    MutationState,
    TaskState,
    TaskStatus,
)
from tools.backends import BackendTrust, ToolBackendIdentity, ToolBackendSelectionManifest
from tools.onec import OperationControls
from tools.workspace import Workspace

from ._initial_baseline import InitialBaselineCancelled, capture_initial_baseline
from .cc_1c_skills import PINNED_REVISION as SKILLS_REVISION
from .cc_1c_skills import UPSTREAM_REPOSITORY as SKILLS_REPOSITORY
from .cc_1c_skills import SkillCatalog
from .cc_1c_skills.forms import PinnedFormEditor
from .cc_1c_skills.metadata import PinnedMetadataEditor
from .cc_1c_skills.support_policy import SupportedMetadataPolicyRunner
from .cow_initial_baseline import capture_cow_initial_baseline
from .cow_runtime_tools import CopyOnWriteProductOneCTools
from .cow_workspace import CopyOnWriteFilesystemWorkspace
from .disposable_onec import (
    DisposableOneCEnvironment,
    DisposableOneCError,
    DisposableOneCSettings,
)
from .effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionInput,
    cleanup_existing_extension_snapshot,
    prepare_existing_extension_snapshot,
    reopen_existing_extension_snapshot,
    source_tree_fingerprint,
)
from .effective_source import EffectiveSourceTools
from .enterprise import (
    EnterpriseAcceptanceAdapter,
    LocalCc1cWebTestBackend,
    resolve_managed_form_scenario,
)
from .llm import RuntimeModel, create_runtime_model
from .local_runtime_config import LocalRuntimeConfig, LocalTaskPaths
from .onec_cli import (
    OneCCliAdapter,
    OneCCliSettings,
    configuration_check_profile_for_source_origin,
    resolve_onec_executable,
)
from .onec_cli.process import AsyncOwnedProcessRunner
from .onec_mcp import UPSTREAM_REPOSITORY as MCP_REPOSITORY
from .onec_mcp import UPSTREAM_REVISION as MCP_REVISION
from .onec_mcp import OneCMcpSettings, OneCMcpTools
from .onec_runtime_diagnostics import (
    OneCRuntimeDiagnosticsSettings,
    PowerShellComRuntimeDiagnostics,
)
from .resumable_workspace import ResumableFilesystemWorkspace
from .runtime_tools import ProductOneCTools

_WORD = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_.]{2,}")
_MAX_SELECTED_SKILLS = 3
_MAX_SKILL_CONTEXT_BYTES = 48 * 1024
_REPARSE_POINT = 0x400


class LocalRuntimeError(RuntimeError):
    pass


@dataclass(slots=True)
class _EnvironmentBindings:
    mcp: EffectiveSourceTools
    cli: OneCCliAdapter
    invalidate_source_search: Callable[[], None]


class _LocalRecovery(InterruptedRunRecovery):
    """TEST-only crash and semantic-UNKNOWN reconciliation policy."""

    def __init__(
        self,
        environment: DisposableOneCEnvironment,
        tools: ProductOneCTools,
        config: LocalRuntimeConfig,
        paths: LocalTaskPaths,
        workspace: Workspace,
        bindings: _EnvironmentBindings,
    ) -> None:
        self._environment = environment
        self._tools = tools
        self._config = config
        self._paths = paths
        self._workspace = workspace
        self._bindings = bindings

    @property
    def mcp(self) -> EffectiveSourceTools:
        return self._bindings.mcp

    @property
    def backend_selection(self) -> ToolBackendSelectionManifest:
        return self._tools.backend_selection()

    def invalidate_source_search(self) -> None:
        self._bindings.invalidate_source_search()

    async def recover_disposable_environment(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        controls: OperationControls,
    ) -> str:
        del state, plan, now
        await self._recreate_test_environment(controls)
        return "fresh-disposable-test"

    async def reconcile(self, state: TaskState, plan: Plan, *, now: str) -> TaskState:
        """Resolve known abandoned UNKNOWN operations only after fresh TEST reconstruction."""

        del plan
        unresolved = _unresolved_unknown_mutations(state)
        if not unresolved:
            raise LocalRuntimeError("TEST reconciliation requires an unresolved unknown mutation")
        if state.status not in {TaskStatus.BLOCKED, TaskStatus.VERIFYING}:
            raise LocalRuntimeError(
                "TEST reconciliation requires blocked execution or active verification state"
            )

        execution_unknown = state.status is TaskStatus.BLOCKED
        if execution_unknown:
            await asyncio.to_thread(self._workspace.rollback_task)

        await self._recreate_test_environment(self._config.runtime_controls.operation)

        working = state
        for attempt_id, operation_id in unresolved:
            ordinal = 1 + sum(
                item.source == "integrations.local_runtime.reconcile"
                and item.attempt_id == attempt_id
                and item.operation_id == operation_id
                for item in working.evidence
            )
            evidence_id = f"local-runtime-reconcile:{attempt_id}:{operation_id}:{ordinal}"
            evidence = EvidenceRef(
                evidence_id=evidence_id,
                kind=EvidenceKind.IMPLEMENTATION,
                source="integrations.local_runtime.reconcile",
                recorded_at=now,
                summary=(
                    "fresh disposable TEST environment proves the abandoned unknown operation "
                    "is absent from the reconstructed authoritative state"
                ),
                artifact_ref=f"disposable-test-recreated:{state.task_id}",
                attempt_id=attempt_id,
                operation_id=operation_id,
            )
            working = working.add_evidence(evidence, updated_at=now)
            working = working.add_mutation_resolution(
                MutationResolution(
                    resolution_id=f"local-runtime-resolution:{attempt_id}:{operation_id}:{ordinal}",
                    attempt_id=attempt_id,
                    operation_id=operation_id,
                    resolved_state=MutationState.KNOWN_FAILED,
                    recorded_at=now,
                    evidence_ids=(evidence_id,),
                ),
                updated_at=now,
            )

        if execution_unknown:
            return working.transition(TaskStatus.PLANNING, updated_at=now)
        return working

    async def _recreate_test_environment(self, controls: OperationControls) -> None:
        await self._bindings.mcp.close()
        await self._environment.recreate(controls)
        bindings = _build_onec_bindings(
            self._config,
            self._paths,
            self._workspace,
            self._environment,
        )
        self._tools.replace_test_environment(mcp=bindings.mcp, cli=bindings.cli)
        self._bindings = bindings


@dataclass(frozen=True, slots=True)
class LocalSessionFinalization:
    report: FinalReport
    path: Path


@dataclass(slots=True)
class LocalRuntimeSession:
    config: LocalRuntimeConfig
    paths: LocalTaskPaths
    task_id: str
    goal: str
    store: TaskRunStore
    runner: TaskRunner
    request: DiscoveryRequest
    workspace: ResumableFilesystemWorkspace
    environment: DisposableOneCEnvironment
    model: RuntimeModel
    recovery: _LocalRecovery
    initialized: bool
    enterprise: EnterpriseAcceptanceAdapter | None = None

    @property
    def model_provenance(self) -> ModelReportProvenance:
        provenance = self.model.provenance()
        return ModelReportProvenance(
            provenance.provider,
            provenance.model,
            provenance.sdk_version,
        )

    @property
    def tool_provenance(self) -> tuple[ToolReportProvenance, ...]:
        recovery = getattr(self, "recovery", None)
        backend_selection = getattr(recovery, "backend_selection", None)
        if not isinstance(backend_selection, ToolBackendSelectionManifest):
            return (
                ToolReportProvenance("source/read/dump/load", MCP_REPOSITORY, MCP_REVISION),
                ToolReportProvenance("metadata-authoring", SKILLS_REPOSITORY, SKILLS_REVISION),
                ToolReportProvenance("form-authoring", SKILLS_REPOSITORY, SKILLS_REVISION),
                ToolReportProvenance("check/update", "official 1C CLI/Designer"),
                ToolReportProvenance(
                    "enterprise-acceptance",
                    SKILLS_REPOSITORY,
                    SKILLS_REVISION,
                ),
                ToolReportProvenance("workspace-write", "repository workspace adapter"),
            )
        selected = tuple(
            ToolReportProvenance(
                item.capability.value,
                item.backend.identity.provider,
                item.backend.identity.revision,
                backend_id=item.backend.identity.backend_id,
                implementation=item.backend.identity.implementation,
                capability_digest=item.backend.capability_digest,
                trust=item.backend.identity.trust.value,
            )
            for item in backend_selection.selections
        )
        return selected + (
            ToolReportProvenance("metadata-authoring", SKILLS_REPOSITORY, SKILLS_REVISION),
            ToolReportProvenance("form-authoring", SKILLS_REPOSITORY, SKILLS_REVISION),
        )

    async def ensure_environment(self) -> bool:
        marker = self.store.mutation_window_status()
        if marker is MutationWindowStatus.AMBIGUOUS:
            return False
        return await self.environment.ensure(self.config.runtime_controls.operation)

    async def run(self, *, now: Callable[[], str]) -> RuntimeRunResult:
        try:
            preflight = await self.runner.preflight_resume(self.store)
        except Exception:  # noqa: BLE001
            return _sanitized_runtime_failure(self.store, "runtime preflight failed")
        if preflight is not None:
            return preflight

        created_environment = False
        try:
            created_environment = await self.ensure_environment()
        except asyncio.CancelledError:
            try:
                return await self.runner.cancel_before_mutation(
                    self.store,
                    now=now(),
                    reason="cancelled while preparing disposable TEST environment",
                )
            except Exception:  # noqa: BLE001
                return _sanitized_runtime_failure(
                    self.store,
                    "cancellation persistence failed while preparing disposable TEST",
                )
        except Exception:  # noqa: BLE001
            return _sanitized_runtime_failure(
                self.store,
                "disposable TEST environment setup failed",
            )

        try:
            post_bootstrap = await self.runner.preflight_resume(self.store)
        except Exception:  # noqa: BLE001
            post_bootstrap = _sanitized_runtime_failure(
                self.store,
                "post-bootstrap runtime preflight failed",
            )
        if post_bootstrap is not None:
            if created_environment:
                cleanup_failure = _cleanup_created_environment(self.environment)
                if cleanup_failure is not None:
                    return _sanitized_runtime_failure(self.store, cleanup_failure)
            return post_bootstrap

        try:
            result = await self.runner.run(
                self.store,
                self.request,
                now=now,
                controls=self.config.runtime_controls,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            result = _sanitized_runtime_failure(self.store, "task runtime component failed")

        if created_environment and result.runtime_blocked and not result.ambiguous_mutation:
            cleanup_failure = _cleanup_created_environment(self.environment)
            if cleanup_failure is not None:
                return RuntimeRunResult(
                    result.state,
                    cleanup_failure,
                    runtime_blocked=True,
                )
        return result

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        try:
            self.environment.validate_immutable_sources()
        except DisposableOneCError as exc:
            raise LocalRuntimeError(
                "effective extension source validation failed before final report"
            ) from exc
        manifest = self.store.load_manifest()
        diff = self.workspace.diff(manifest.baseline)
        report = build_final_report(
            result.state,
            diff,
            self.model_provenance,
            tool_provenance=self.tool_provenance,
            runtime_blocked=result.runtime_blocked,
            ambiguous_mutation=result.ambiguous_mutation,
            runtime_reason=result.reason,
        )
        path = persist_final_report(self.paths.task_dir, report)
        return LocalSessionFinalization(report, path)

    def cleanup_terminal(self, result: RuntimeRunResult) -> None:
        if not result.state.is_terminal or result.ambiguous_mutation:
            return
        if self.environment.settings.run_root.exists():
            self.environment.cleanup()
        self.workspace.cleanup()
        _cleanup_effective_extension_snapshot(self.paths)

    async def close(self) -> None:
        errors: list[tuple[str, Exception]] = []
        try:
            await self.recovery.mcp.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(("MCP", exc))
        if self.enterprise is not None:
            try:
                await self.enterprise.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(("Enterprise", exc))
        try:
            await self.model.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(("model", exc))
        if errors:
            label, primary = errors[0]
            for extra_label, extra in errors[1:]:
                primary.add_note(f"{extra_label} close also failed: {type(extra).__name__}")
            primary.add_note(f"primary close failure: {label}")
            raise primary


def create_new_local_session(
    config: LocalRuntimeConfig,
    *,
    task_id: str,
    goal: str,
    now: str,
) -> LocalRuntimeSession:
    if not goal.strip():
        raise LocalRuntimeError("task goal must not be empty")
    _ensure_task_root(config)
    paths = config.task_paths(task_id)
    if any(
        path.exists() for path in (paths.task_dir, paths.workspace_state_root, paths.onec_run_root)
    ):
        raise LocalRuntimeError("new task paths already exist; refusing to overwrite runtime state")
    workspace = CopyOnWriteFilesystemWorkspace(
        config.workspace_root,
        state_root=paths.workspace_state_root,
    )
    try:
        session = _build_session(
            config,
            paths,
            task_id=task_id,
            goal=goal,
            workspace=workspace,
            initialized=False,
        )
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
            _cleanup_effective_extension_snapshot(paths)
        except Exception as cleanup_exc:  # noqa: BLE001
            exc.add_note(f"effective-extension cleanup also failed: {type(cleanup_exc).__name__}")
        raise


def resume_local_session(config: LocalRuntimeConfig, task_dir: Path) -> LocalRuntimeSession:
    store = TaskRunStore(task_dir)
    state = store.load_state()
    paths = config.task_paths(state.task_id)
    supplied = Path(os.path.abspath(task_dir))
    if supplied != paths.task_dir or not _is_real_directory(supplied):
        raise LocalRuntimeError("resume task path does not match configured task-root identity")
    manifest = store.load_manifest()
    workspace = CopyOnWriteFilesystemWorkspace.reopen(
        config.workspace_root,
        state_root=paths.workspace_state_root,
        workspace_id=manifest.workspace_id,
        snapshots=(manifest.baseline, manifest.checkpoint),
        task_baseline=manifest.baseline,
    )
    return _build_session(
        config,
        paths,
        task_id=state.task_id,
        goal=state.goal,
        workspace=workspace,
        initialized=True,
        store=store,
    )


def _build_session(
    config: LocalRuntimeConfig,
    paths: LocalTaskPaths,
    *,
    task_id: str,
    goal: str,
    workspace: ResumableFilesystemWorkspace,
    initialized: bool,
    store: TaskRunStore | None = None,
) -> LocalRuntimeSession:
    effective_extensions, created_snapshot = _materialize_effective_runtime_extensions(
        config,
        paths,
        initialized=initialized,
    )
    try:
        return _build_effective_session(
            config,
            paths,
            task_id=task_id,
            goal=goal,
            workspace=workspace,
            effective_extensions=effective_extensions,
            initialized=initialized,
            store=store,
        )
    except BaseException as exc:
        if created_snapshot:
            try:
                _cleanup_effective_extension_snapshot(paths)
            except Exception as cleanup_exc:  # noqa: BLE001
                exc.add_note(
                    "effective-extension cleanup after session build also failed: "
                    + type(cleanup_exc).__name__
                )
        raise


def _build_effective_session(
    config: LocalRuntimeConfig,
    paths: LocalTaskPaths,
    *,
    task_id: str,
    goal: str,
    workspace: ResumableFilesystemWorkspace,
    effective_extensions: tuple[ExistingExtensionInput, ...],
    initialized: bool,
    store: TaskRunStore | None = None,
) -> LocalRuntimeSession:
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        raise LocalRuntimeError(reason or "1C executable is not configured")
    if not initialized:
        try:
            if isinstance(workspace, CopyOnWriteFilesystemWorkspace):
                capture_cow_initial_baseline(workspace, config.runtime_controls.operation)
            else:
                capture_initial_baseline(workspace, config.runtime_controls.operation)
        except InitialBaselineCancelled as exc:
            raise LocalRuntimeError(f"initial workspace baseline {exc}") from exc
    catalog = SkillCatalog(config.skills_root)
    skill_context = _selected_skill_context(catalog, goal)
    metadata = PinnedMetadataEditor(
        workspace.root,
        config.skills_root,
        SupportedMetadataPolicyRunner(
            AsyncOwnedProcessRunner(),
            workspace.root,
            allow_supported_direct_edit=lambda: _metadata_supported_direct_edit_allowed(
                config,
                workspace,
            ),
        ),
    )
    forms = PinnedFormEditor(
        workspace.root,
        config.skills_root,
        SupportedMetadataPolicyRunner(
            AsyncOwnedProcessRunner(),
            workspace.root,
            allow_supported_direct_edit=lambda: _metadata_supported_direct_edit_allowed(
                config,
                workspace,
            ),
        ),
    )
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            workspace.root,
            paths.onec_run_root,
            paths.evidence_root / "bootstrap",
            effective_extensions,
            configuration_check_profile=config.configuration_check_profile,
        ),
        validated_extension_identity=True,
    )
    bindings = _build_onec_bindings(config, paths, workspace, environment)
    enterprise_evidence = paths.evidence_root / "enterprise"
    enterprise = EnterpriseAcceptanceAdapter(
        (),
        LocalCc1cWebTestBackend(
            run_root=environment.settings.run_root,
            infobase_path=environment.infobase_path,
            evidence_root=enterprise_evidence,
            python_executable=config.python_executable,
            onec_bin=executable.parent,
            prepare_script=Path(__file__).resolve().parents[1]
            / "scripts"
            / "ci"
            / "prepare-enterprise-web-test.ps1",
        ),
        evidence_root=enterprise_evidence,
        scenario_resolver=resolve_managed_form_scenario,
    )
    source_backend = ToolBackendIdentity(
        "onec-mcp-source",
        MCP_REPOSITORY,
        MCP_REVISION,
        "integrations.onec_mcp.OneCMcpTools",
        BackendTrust.EXTERNAL,
    )
    platform_backend = ToolBackendIdentity(
        "official-onec-platform",
        "1C:Enterprise",
        _platform_backend_revision(executable),
        "integrations.onec_cli.OneCCliAdapter",
        BackendTrust.OFFICIAL,
    )
    workspace_backend = ToolBackendIdentity(
        "repository-workspace",
        "Lesha-man/1c-ai-agent",
        "workspace-contract-v1",
        "tools.workspace.Workspace",
        BackendTrust.REPOSITORY,
    )
    enterprise_backend = ToolBackendIdentity(
        "cc1c-web-enterprise",
        SKILLS_REPOSITORY,
        SKILLS_REVISION,
        "integrations.enterprise.LocalCc1cWebTestBackend",
        BackendTrust.EXTERNAL,
    )
    runtime_diagnostics = PowerShellComRuntimeDiagnostics(
        OneCRuntimeDiagnosticsSettings(
            environment.infobase_path,
            paths.evidence_root / "runtime-diagnostics",
            _platform_backend_revision(executable),
            True,
            executable.parent,
        )
    )
    tools = (
        CopyOnWriteProductOneCTools(
            mcp=bindings.mcp,
            cli=bindings.cli,
            workspace=workspace,
            enterprise=enterprise,
            source_backend_identity=source_backend,
            platform_backend_identity=platform_backend,
            workspace_backend_identity=workspace_backend,
            enterprise_backend_identity=enterprise_backend,
            runtime_diagnostics=runtime_diagnostics,
        )
        if isinstance(workspace, CopyOnWriteFilesystemWorkspace)
        else ProductOneCTools(
            mcp=bindings.mcp,
            cli=bindings.cli,
            workspace=workspace,
            enterprise=enterprise,
            source_backend_identity=source_backend,
            platform_backend_identity=platform_backend,
            workspace_backend_identity=workspace_backend,
            enterprise_backend_identity=enterprise_backend,
            runtime_diagnostics=runtime_diagnostics,
        )
    )
    model = create_runtime_model(
        config.provider,
        config.model,
        api_key_env=config.api_key_env,
        reasoning_effort=config.reasoning_effort,
    )
    retry = RetryController(model)
    recovery = _LocalRecovery(environment, tools, config, paths, workspace, bindings)
    task_runner = TaskRunner(
        DiscoveryEngine(
            tools,
            source_revision=config.source_revision,
            source_origin=config.source_origin,
            source_provenance=bindings.mcp.source_provenance,
        ),
        Planner(model, tools, metadata_tools=metadata),
        InitialEditAuthor(model, workspace),
        RepairOrchestrator(
            tools,
            workspace,
            retry,
            metadata_tools=metadata,
            form_tools=forms,
            disposable_fixture_reconciler=recovery,
            source_search_invalidator=recovery.invalidate_source_search,
        ),
        workspace,
        _effective_runtime_identity(config, executable, tools),
        interrupted_recovery=recovery,
    )
    request = DiscoveryRequest(goal, _search_terms(goal), skill_context)
    return LocalRuntimeSession(
        config,
        paths,
        task_id,
        goal,
        store or TaskRunStore(paths.task_dir),
        task_runner,
        request,
        workspace,
        environment,
        model,
        recovery,
        initialized,
        enterprise,
    )


def _materialize_effective_runtime_extensions(
    config: LocalRuntimeConfig,
    paths: LocalTaskPaths,
    *,
    initialized: bool,
) -> tuple[tuple[ExistingExtensionInput, ...], bool]:
    root = paths.effective_extension_source_root
    if root is None:
        if config.preexisting_extensions:
            raise LocalRuntimeError(
                "local task paths do not define an effective-extension snapshot root"
            )
        return (), False

    if not config.preexisting_extensions:
        if root.exists() or root.is_symlink():
            raise LocalRuntimeError(
                "effective-extension snapshot exists but the configured manifest is empty"
            )
        return (), False

    for extension in config.preexisting_extensions:
        expected = extension.source_fingerprint
        if expected is None:
            raise LocalRuntimeError(
                f"pre-existing extension '{extension.name}' has no source fingerprint"
            )
        try:
            actual = source_tree_fingerprint(extension.source_root)
        except EffectiveConfigurationError as exc:
            raise LocalRuntimeError(
                f"pre-existing extension '{extension.name}' source is unavailable or unsafe"
            ) from exc
        if actual != expected:
            raise LocalRuntimeError(
                f"pre-existing extension '{extension.name}' source changed since configuration capture"
            )

    try:
        prepared = (
            reopen_existing_extension_snapshot(config.preexisting_extensions, root)
            if initialized
            else prepare_existing_extension_snapshot(config.preexisting_extensions, root)
        )
    except EffectiveConfigurationError as exc:
        action = "reopen" if initialized else "capture"
        raise LocalRuntimeError(
            f"could not {action} immutable effective-extension snapshot: {exc}"
        ) from exc
    return prepared, not initialized


def _cleanup_effective_extension_snapshot(paths: LocalTaskPaths) -> None:
    root = paths.effective_extension_source_root
    if root is None or not (root.exists() or root.is_symlink()):
        return
    cleanup_existing_extension_snapshot(root)


def _effective_runtime_identity(
    config: LocalRuntimeConfig,
    onec_executable: Path,
    tools: ProductOneCTools,
) -> RuntimeIdentity:
    payload = dict(config.identity_payload())
    payload["resolved_onec_executable"] = str(onec_executable.resolve(strict=True))
    payload["tool_backends"] = tools.backend_selection().to_dict()
    return RuntimeIdentity(
        config_fingerprint(payload),
        config.source_origin,
        config.source_revision,
    )


def _platform_backend_revision(onec_executable: Path) -> str:
    version_directory = onec_executable.parent.parent.name.strip()
    return version_directory or "configured-executable"


def _build_onec_bindings(
    config: LocalRuntimeConfig,
    paths: LocalTaskPaths,
    workspace: Workspace,
    environment: DisposableOneCEnvironment,
) -> _EnvironmentBindings:
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        raise LocalRuntimeError(reason or "1C executable is not configured")
    base_mcp = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=config.mcp_root,
            python_executable=config.python_executable,
            source_root=workspace.root,
            workspace_root=workspace.root,
            evidence_root=paths.evidence_root / "mcp",
            onec_executable=executable,
            disposable_test_infobase=environment.infobase_path,
        ),
        source_revision=config.source_revision,
    )
    mcp = EffectiveSourceTools(
        base_mcp,
        extensions=environment.settings.preexisting_extensions,
        base_origin=config.source_origin,
        base_revision=config.source_revision,
        validated_extension_identity=True,
    )
    cli = OneCCliAdapter(
        OneCCliSettings(
            infobase_path=environment.infobase_path,
            evidence_root=paths.evidence_root / "cli",
            executable=executable,
            disposable_test_infobase=True,
            configuration_check_profile=configuration_check_profile_for_source_origin(
                config.source_origin
            ),
        )
    )
    return _EnvironmentBindings(mcp, cli, base_mcp.invalidate_source_search)


def _cleanup_created_environment(environment: DisposableOneCEnvironment) -> str | None:
    try:
        if environment.settings.run_root.exists():
            environment.cleanup()
    except Exception:  # noqa: BLE001
        return "owned disposable TEST cleanup failed after rejected runtime preflight"
    return None


def _sanitized_runtime_failure(store: TaskRunStore, reason: str) -> RuntimeRunResult:
    return RuntimeRunResult(store.load_state(), reason, runtime_blocked=True)


def _unresolved_unknown_mutations(state: TaskState) -> tuple[tuple[str, str], ...]:
    resolved = {(item.attempt_id, item.operation_id) for item in state.mutation_resolutions}
    return tuple(
        (attempt.attempt_id, outcome.operation_id)
        for attempt in state.attempts
        for outcome in attempt.tool_outcomes
        if outcome.mutation_state is MutationState.UNKNOWN
        and (attempt.attempt_id, outcome.operation_id) not in resolved
    )


def _metadata_supported_direct_edit_allowed(
    config: LocalRuntimeConfig,
    workspace: ResumableFilesystemWorkspace,
) -> bool:
    if config.change_mode is ChangeMode.DIRECT:
        return True
    return getattr(workspace, "mutation_target", None) is MutationTarget.BASE_CONFIGURATION


def _selected_skill_context(
    catalog: SkillCatalog,
    goal: str,
) -> tuple[DiscoveryExternalContext, ...]:
    terms = {item.casefold() for item in _WORD.findall(goal)}
    scored: list[tuple[int, str]] = []
    for item in catalog.list():
        haystack = " ".join((item.name, item.description, *item.tags)).casefold()
        score = sum(term in haystack for term in terms)
        if score:
            scored.append((score, item.skill_id))
    selected = [skill_id for _, skill_id in sorted(scored, key=lambda item: (-item[0], item[1]))]
    contexts: list[DiscoveryExternalContext] = []
    remaining = _MAX_SKILL_CONTEXT_BYTES
    for skill_id in selected[:_MAX_SELECTED_SKILLS]:
        loaded = catalog.load(skill_id, max_context_bytes=remaining)
        text_bytes = len(loaded.instruction.encode("utf-8"))
        remaining -= text_bytes
        provenance = loaded.descriptor.provenance
        contexts.append(
            DiscoveryExternalContext(
                context_id=f"skill:{loaded.descriptor.skill_id}",
                kind=DiscoverySourceKind.SKILL,
                text=loaded.instruction,
                provenance=DiscoveryProvenance(
                    provenance.repository,
                    provenance.revision,
                    provenance.source_path,
                    provenance.sha256,
                ),
                reason="selected by lexical overlap with the local task goal",
            )
        )
        if remaining <= 0:
            break
    return tuple(contexts)


def _search_terms(goal: str) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for term in _WORD.findall(goal):
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(term)
        if len(result) >= 8:
            break
    if not result:
        result.append(goal[:128].strip() or "task")
    return tuple(result)


def _ensure_task_root(config: LocalRuntimeConfig) -> None:
    config.task_root.mkdir(exist_ok=True)
    if not _is_real_directory(config.task_root):
        raise LocalRuntimeError("task_root is not a real directory")


def _is_real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    )


__all__ = [
    "LocalRuntimeError",
    "LocalRuntimeSession",
    "LocalSessionFinalization",
    "create_new_local_session",
    "resume_local_session",
]
