from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent._planner_types import Plan
from agent.authoring import InitialEditAuthor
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
    build_final_report,
    persist_final_report,
)
from agent.retry import RetryController
from agent.runtime import InterruptedRunRecovery, RuntimeIdentity, RuntimeRunResult, TaskRunner
from agent.runtime_store import MutationWindowStatus, TaskRunStore, config_fingerprint
from agent.state import TaskState
from tools.onec import OperationControls, OneCTools
from tools.workspace import Workspace

from .cc_1c_skills import SkillCatalog
from .cc_1c_skills.metadata import PinnedMetadataEditor
from .disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from .llm.openai import OpenAIResponsesModel, OpenAIResponsesSettings
from .local_runtime_config import LocalRuntimeConfig, LocalTaskPaths
from .onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from .onec_cli.process import AsyncOwnedProcessRunner
from .onec_mcp import OneCMcpSettings, OneCMcpTools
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
    mcp: OneCMcpTools
    cli: OneCCliAdapter


class _LocalRecovery(InterruptedRunRecovery):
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
    def mcp(self) -> OneCMcpTools:
        return self._bindings.mcp

    async def recover_disposable_environment(
        self,
        state: TaskState,
        plan: Plan,
        *,
        now: str,
        controls: OperationControls,
    ) -> str:
        del state, plan, now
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
        return "fresh-disposable-test"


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
    model: OpenAIResponsesModel
    recovery: _LocalRecovery
    initialized: bool

    @property
    def model_provenance(self) -> ModelReportProvenance:
        provenance = self.model.provenance()
        return ModelReportProvenance(
            provenance.provider,
            provenance.model,
            provenance.sdk_version,
        )

    async def ensure_environment(self) -> None:
        marker = self.store.mutation_window_status()
        if marker is MutationWindowStatus.AMBIGUOUS:
            return
        await self.environment.ensure(self.config.runtime_controls.operation)

    async def run(self, *, now: Callable[[], str]) -> RuntimeRunResult:
        try:
            await self.ensure_environment()
        # Runtime adapters can fail outside repository error types; emit only a sanitized boundary.
        except Exception:  # noqa: BLE001
            return RuntimeRunResult(
                self.store.load_state(),
                "disposable TEST environment setup failed",
                runtime_blocked=True,
            )
        return await self.runner.run(
            self.store,
            self.request,
            now=now,
            controls=self.config.runtime_controls,
        )

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization:
        manifest = self.store.load_manifest()
        diff = self.workspace.diff(manifest.baseline)
        report = build_final_report(
            result.state,
            diff,
            self.model_provenance,
            runtime_blocked=result.runtime_blocked,
            ambiguous_mutation=result.ambiguous_mutation,
        )
        path = persist_final_report(self.paths.task_dir, report)
        return LocalSessionFinalization(report, path)

    def cleanup_terminal(self, result: RuntimeRunResult) -> None:
        if not result.state.is_terminal or result.ambiguous_mutation:
            return
        if self.environment.settings.run_root.exists():
            self.environment.cleanup()
        self.workspace.cleanup()

    async def close(self) -> None:
        await self.recovery.mcp.close()
        await self.model.close()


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
        path.exists()
        for path in (paths.task_dir, paths.workspace_state_root, paths.onec_run_root)
    ):
        raise LocalRuntimeError("new task paths already exist; refusing to overwrite runtime state")
    workspace = ResumableFilesystemWorkspace(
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
    except BaseException as exc:  # noqa: BLE001
        try:
            workspace.cleanup()
        except Exception as cleanup_exc:  # noqa: BLE001
            exc.add_note(f"workspace cleanup also failed: {type(cleanup_exc).__name__}")
        raise


def resume_local_session(config: LocalRuntimeConfig, task_dir: Path) -> LocalRuntimeSession:
    store = TaskRunStore(task_dir)
    state = store.load_state()
    paths = config.task_paths(state.task_id)
    supplied = Path(os.path.abspath(task_dir))
    if supplied != paths.task_dir or not _is_real_directory(supplied):
        raise LocalRuntimeError("resume task path does not match configured task-root identity")
    manifest = store.load_manifest()
    workspace = ResumableFilesystemWorkspace.reopen(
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
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        raise LocalRuntimeError(reason or "1C executable is not configured")
    catalog = SkillCatalog(config.skills_root)
    skill_context = _selected_skill_context(catalog, goal)
    metadata = PinnedMetadataEditor(
        workspace.root,
        config.skills_root,
        AsyncOwnedProcessRunner(),
    )
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(
            executable,
            workspace.root,
            paths.onec_run_root,
            paths.evidence_root / "bootstrap",
        )
    )
    bindings = _build_onec_bindings(config, paths, workspace, environment)
    tools = ProductOneCTools(mcp=bindings.mcp, cli=bindings.cli, workspace=workspace)
    model = OpenAIResponsesModel(
        OpenAIResponsesSettings(
            config.model,
            api_key_env=config.api_key_env,
            reasoning_effort=config.reasoning_effort,
        )
    )
    retry = RetryController(model)
    recovery = _LocalRecovery(environment, tools, config, paths, workspace, bindings)
    task_runner = TaskRunner(
        DiscoveryEngine(
            tools,
            source_revision=config.source_revision,
            source_origin=config.source_origin,
        ),
        Planner(model, tools, metadata_tools=metadata),
        InitialEditAuthor(model, workspace),
        RepairOrchestrator(tools, workspace, retry, metadata_tools=metadata),
        workspace,
        _effective_runtime_identity(config, executable),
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
    )


def _effective_runtime_identity(
    config: LocalRuntimeConfig,
    onec_executable: Path,
) -> RuntimeIdentity:
    payload = dict(config.identity_payload())
    payload["resolved_onec_executable"] = str(onec_executable.resolve(strict=True))
    return RuntimeIdentity(
        config_fingerprint(payload),
        config.source_origin,
        config.source_revision,
    )


def _build_onec_bindings(
    config: LocalRuntimeConfig,
    paths: LocalTaskPaths,
    workspace: Workspace,
    environment: DisposableOneCEnvironment,
) -> _EnvironmentBindings:
    executable, reason = resolve_onec_executable(config.onec_executable)
    if executable is None:
        raise LocalRuntimeError(reason or "1C executable is not configured")
    mcp = OneCMcpTools(
        OneCMcpSettings(
            upstream_root=config.mcp_root,
            python_executable=config.python_executable,
            source_root=workspace.root,
            workspace_root=workspace.root,
            evidence_root=paths.evidence_root / "mcp",
            onec_executable=executable,
            disposable_test_infobase=environment.infobase_path,
        )
    )
    cli = OneCCliAdapter(
        OneCCliSettings(
            infobase_path=environment.infobase_path,
            evidence_root=paths.evidence_root / "cli",
            executable=executable,
            disposable_test_infobase=True,
        )
    )
    return _EnvironmentBindings(mcp, cli)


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
