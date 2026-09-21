from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from agent._planner_types import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResourceKind,
)
from agent.authoring import InitialAuthoringDecision, InitialAuthoringResult
from agent.change_policy import (
    ChangeMode,
    ExtensionEligibility,
    MutationTarget,
    select_change_target,
)
from agent.form_intent import validate_form_plan
from agent.runtime_store import RuntimeStoreError
from agent.state import TaskState, TaskStatus
from tools.metadata import MetadataOperationName
from tools.model import DEFAULT_MODEL_CONTROLS, ModelControls
from tools.onec import CapabilityName, ConfigurationTarget, SourcePath
from tools.workspace import WorkspaceError, WorkspacePath, WorkspaceSnapshot

from .effective_configuration import (
    ExistingExtensionInput,
    ExistingExtensionMutationTarget,
    parse_existing_extension_mutation_target,
)
from .extension_form_target import (
    ExtensionFormTargetBinding,
    assess_extension_form_target,
)
from .extension_metadata_target import (
    ExtensionMetadataTargetBinding,
    assess_extension_metadata_target,
)
from .extension_module_policy import (
    ExtensionModuleBinding,
    ExtensionModuleClass,
    assess_extension_module,
)
from .scoped_workspace import ScopedRuntimeWorkspace

_LEGACY_TARGET_SCHEMA_VERSION = 1
_TARGET_SCHEMA_VERSION = 2
_METADATA_TARGET_SCHEMA_VERSION = 3
_EXISTING_EXTENSION_TARGET_SCHEMA_VERSION = 4
_FORM_TARGET_SCHEMA_VERSION = 5
_TARGET_FILE = "change-target.json"
_LEGACY_EXTENSION_SOURCE = "ext/managedapplicationmodule.bsl"


class ChangeModeError(RuntimeError):
    pass


class _InitialAuthor(Protocol):
    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult: ...


class _CheckpointStore(Protocol):
    def save_checkpoint(
        self,
        state: TaskState,
        checkpoint: WorkspaceSnapshot,
        *,
        updated_at: str,
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class ChangeTargetRecord:
    task_id: str
    change_mode: ChangeMode
    mutation_target: MutationTarget | None
    plan_id: str
    plan_revision: int
    reason: str
    extension_bindings: tuple[ExtensionModuleBinding, ...] = ()
    extension_metadata_bindings: tuple[ExtensionMetadataTargetBinding, ...] = ()
    extension_form_bindings: tuple[ExtensionFormTargetBinding, ...] = ()
    existing_extension_target: ExistingExtensionMutationTarget | None = None
    schema_version: int = _LEGACY_TARGET_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version not in {
            _LEGACY_TARGET_SCHEMA_VERSION,
            _TARGET_SCHEMA_VERSION,
            _METADATA_TARGET_SCHEMA_VERSION,
            _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION,
            _FORM_TARGET_SCHEMA_VERSION,
        }:
            raise ValueError("unsupported change-target schema version")
        if not self.task_id.strip() or not self.plan_id.strip() or not self.reason.strip():
            raise ValueError("change-target record requires non-empty identity and reason")
        if self.plan_revision < 1:
            raise ValueError("change-target plan revision must be positive")
        if self.mutation_target is not None and not isinstance(
            self.mutation_target,
            MutationTarget,
        ):
            raise TypeError("mutation_target must be a MutationTarget or None")
        if any(not isinstance(item, ExtensionModuleBinding) for item in self.extension_bindings):
            raise TypeError("extension_bindings must contain ExtensionModuleBinding values")
        if any(
            not isinstance(item, ExtensionMetadataTargetBinding)
            for item in self.extension_metadata_bindings
        ):
            raise TypeError(
                "extension_metadata_bindings must contain ExtensionMetadataTargetBinding values"
            )
        if any(
            not isinstance(item, ExtensionFormTargetBinding)
            for item in self.extension_form_bindings
        ):
            raise TypeError(
                "extension_form_bindings must contain ExtensionFormTargetBinding values"
            )
        if self.existing_extension_target is not None and not isinstance(
            self.existing_extension_target,
            ExistingExtensionMutationTarget,
        ):
            raise TypeError(
                "existing_extension_target must be an ExistingExtensionMutationTarget or None"
            )
        normalized = tuple(
            sorted(
                self.extension_bindings,
                key=lambda item: (item.logical_source.value.casefold(), item.logical_source.value),
            )
        )
        metadata_normalized = tuple(
            sorted(
                self.extension_metadata_bindings,
                key=lambda item: (
                    item.target.reference.casefold(),
                    item.target.reference,
                    item.operation.value,
                ),
            )
        )
        form_normalized = tuple(
            sorted(
                self.extension_form_bindings,
                key=lambda item: (
                    item.target.reference.casefold(),
                    item.target.reference,
                    item.form_name.casefold(),
                    item.form_name,
                ),
            )
        )
        identities = tuple(item.logical_source.value.casefold() for item in normalized)
        if len(identities) != len(set(identities)):
            raise ValueError("extension bindings must have unique logical source paths")
        metadata_identities = tuple(
            (item.target.reference.casefold(), item.operation.value) for item in metadata_normalized
        )
        if len(metadata_identities) != len(set(metadata_identities)):
            raise ValueError(
                "extension metadata bindings must have unique target/operation identities"
            )
        form_identities = tuple(
            (item.target.reference.casefold(), item.form_name.casefold())
            for item in form_normalized
        )
        if len(form_identities) != len(set(form_identities)):
            raise ValueError("extension form bindings must have unique target/form identities")
        object.__setattr__(self, "extension_bindings", normalized)
        object.__setattr__(self, "extension_metadata_bindings", metadata_normalized)
        object.__setattr__(self, "extension_form_bindings", form_normalized)
        if (
            self.schema_version != _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION
            and self.existing_extension_target is not None
        ):
            raise ValueError(
                "legacy change-target schemas cannot contain an existing extension target"
            )
        if self.schema_version == _LEGACY_TARGET_SCHEMA_VERSION:
            if normalized or metadata_normalized or form_normalized:
                raise ValueError("legacy change-target records cannot contain extension bindings")
        elif self.schema_version == _TARGET_SCHEMA_VERSION:
            if metadata_normalized or form_normalized:
                raise ValueError("schema-v2 records cannot contain metadata/form bindings")
            if self.mutation_target is MutationTarget.EXTENSION and not normalized:
                raise ValueError("schema-v2 extension target requires durable module bindings")
            if self.mutation_target is not MutationTarget.EXTENSION and normalized:
                raise ValueError("extension bindings require an extension mutation target")
        elif self.schema_version == _METADATA_TARGET_SCHEMA_VERSION:
            if normalized or form_normalized:
                raise ValueError("schema-v3 records cannot mix module/form and metadata bindings")
            if self.mutation_target is MutationTarget.EXTENSION and not metadata_normalized:
                raise ValueError("schema-v3 extension target requires durable metadata bindings")
            if self.mutation_target is not MutationTarget.EXTENSION and metadata_normalized:
                raise ValueError("extension metadata bindings require an extension mutation target")
        elif self.schema_version == _FORM_TARGET_SCHEMA_VERSION:
            if normalized or metadata_normalized:
                raise ValueError("schema-v5 records cannot mix form and module/metadata bindings")
            if self.mutation_target is MutationTarget.EXTENSION and not form_normalized:
                raise ValueError("schema-v5 extension target requires durable form bindings")
            if self.mutation_target is not MutationTarget.EXTENSION and form_normalized:
                raise ValueError("extension form bindings require an extension mutation target")
        else:
            if form_normalized:
                raise ValueError("selected existing extension cannot contain form bindings")
            if self.existing_extension_target is None:
                raise ValueError("schema-v4 record requires a selected existing extension target")
            if self.mutation_target is MutationTarget.BASE_CONFIGURATION:
                raise ValueError("selected existing extension cannot bind a base mutation target")
            if normalized and metadata_normalized:
                raise ValueError(
                    "selected existing extension cannot mix module and metadata bindings"
                )
            if self.mutation_target is MutationTarget.EXTENSION and not (
                normalized or metadata_normalized
            ):
                raise ValueError(
                    "selected existing extension mutation target requires a durable binding"
                )
            if self.mutation_target is None and (normalized or metadata_normalized):
                raise ValueError("blocked selected existing extension cannot contain bindings")


class ChangeTargetStore:
    """Durable repository-owned policy decision outside provider/model task state."""

    def __init__(self, task_dir: Path) -> None:
        self._path = Path(task_dir).resolve(strict=False) / _TARGET_FILE

    def load(self) -> ChangeTargetRecord | None:
        if not os.path.lexists(self._path):
            return None
        try:
            info = self._path.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise ChangeModeError("change-target state must be a regular file")
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ChangeModeError("durable change-target state is unreadable") from exc
        if not isinstance(raw, dict):
            raise ChangeModeError("durable change-target state has an invalid schema")
        try:
            schema_version = _integer(raw, "schema_version")
        except (KeyError, TypeError, ValueError) as exc:
            raise ChangeModeError("durable change-target state has an invalid schema") from exc
        legacy_keys = {
            "schema_version",
            "task_id",
            "change_mode",
            "mutation_target",
            "plan_id",
            "plan_revision",
            "reason",
        }
        if schema_version == _LEGACY_TARGET_SCHEMA_VERSION:
            expected_keys = legacy_keys
        elif schema_version == _TARGET_SCHEMA_VERSION:
            expected_keys = {*legacy_keys, "extension_bindings"}
        elif schema_version == _METADATA_TARGET_SCHEMA_VERSION:
            expected_keys = {
                *legacy_keys,
                "extension_bindings",
                "extension_metadata_bindings",
            }
        elif schema_version == _FORM_TARGET_SCHEMA_VERSION:
            expected_keys = {
                *legacy_keys,
                "extension_bindings",
                "extension_metadata_bindings",
                "extension_form_bindings",
            }
        elif schema_version == _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION:
            expected_keys = {
                *legacy_keys,
                "extension_bindings",
                "extension_metadata_bindings",
                "existing_extension_target",
            }
        else:
            expected_keys = set()
        if set(raw) != expected_keys:
            raise ChangeModeError("durable change-target state has an invalid schema")
        raw_target = raw["mutation_target"]
        if raw_target is not None and not isinstance(raw_target, str):
            raise ChangeModeError("durable mutation_target must be text or null")
        try:
            bindings = (
                ()
                if schema_version == _LEGACY_TARGET_SCHEMA_VERSION
                else _bindings_from_payload(raw["extension_bindings"])
            )
            metadata_bindings = (
                ()
                if schema_version
                not in {
                    _METADATA_TARGET_SCHEMA_VERSION,
                    _FORM_TARGET_SCHEMA_VERSION,
                    _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION,
                }
                else _metadata_bindings_from_payload(raw["extension_metadata_bindings"])
            )
            form_bindings = (
                ()
                if schema_version != _FORM_TARGET_SCHEMA_VERSION
                else _form_bindings_from_payload(raw["extension_form_bindings"])
            )
            existing_extension_target = (
                None
                if schema_version != _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION
                else parse_existing_extension_mutation_target(raw["existing_extension_target"])
            )
            return ChangeTargetRecord(
                task_id=_text(raw, "task_id"),
                change_mode=ChangeMode(_text(raw, "change_mode")),
                mutation_target=(None if raw_target is None else MutationTarget(raw_target)),
                plan_id=_text(raw, "plan_id"),
                plan_revision=_integer(raw, "plan_revision"),
                reason=_text(raw, "reason"),
                extension_bindings=bindings,
                extension_metadata_bindings=metadata_bindings,
                extension_form_bindings=form_bindings,
                existing_extension_target=existing_extension_target,
                schema_version=schema_version,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ChangeModeError(
                "durable change-target state is invalid; checkpointed policy provenance "
                "cannot be trusted"
            ) from exc

    def record_decision(
        self,
        *,
        task_id: str,
        mode: ChangeMode,
        target: MutationTarget | None,
        plan: Plan,
        reason: str,
        extension_bindings: tuple[ExtensionModuleBinding, ...] = (),
        extension_metadata_bindings: tuple[ExtensionMetadataTargetBinding, ...] = (),
        extension_form_bindings: tuple[ExtensionFormTargetBinding, ...] = (),
        existing_extension_target: ExistingExtensionMutationTarget | None = None,
    ) -> ChangeTargetRecord:
        current = self.load()
        if current is not None and current.existing_extension_target != existing_extension_target:
            raise ChangeModeError(
                "resume/change policy would select a different existing extension target"
            )
        schema_version = _record_schema(
            current,
            target,
            extension_bindings,
            extension_metadata_bindings,
            extension_form_bindings,
            existing_extension_target,
        )
        bindings = extension_bindings
        if schema_version == _LEGACY_TARGET_SCHEMA_VERSION:
            _assert_legacy_binding_compatible(target, extension_bindings)
            bindings = ()
        requested = ChangeTargetRecord(
            task_id=task_id,
            change_mode=mode,
            mutation_target=target,
            plan_id=plan.plan_id,
            plan_revision=plan.revision,
            reason=reason,
            extension_bindings=bindings,
            extension_metadata_bindings=extension_metadata_bindings,
            extension_form_bindings=extension_form_bindings,
            existing_extension_target=existing_extension_target,
            schema_version=schema_version,
        )
        if current is not None:
            if (
                current.task_id != requested.task_id
                or current.change_mode is not requested.change_mode
            ):
                raise ChangeModeError("change policy identity changed since task creation")
            if current.mutation_target is not None:
                if requested.mutation_target is not current.mutation_target:
                    raise ChangeModeError(
                        "resume/change policy would select a different durable mutation target"
                    )
                if (
                    current.schema_version
                    in {
                        _TARGET_SCHEMA_VERSION,
                        _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION,
                    }
                    and current.extension_bindings
                    and _binding_identities(current.extension_bindings)
                    != _binding_identities(requested.extension_bindings)
                ):
                    raise ChangeModeError(
                        "resume/change policy would select different durable extension modules"
                    )
                if (
                    current.schema_version
                    in {
                        _METADATA_TARGET_SCHEMA_VERSION,
                        _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION,
                    }
                    and current.extension_metadata_bindings
                    and _metadata_binding_identities(current.extension_metadata_bindings)
                    != _metadata_binding_identities(requested.extension_metadata_bindings)
                ):
                    raise ChangeModeError(
                        "resume/change policy would select different durable extension metadata"
                    )
                if (
                    current.schema_version == _FORM_TARGET_SCHEMA_VERSION
                    and current.extension_form_bindings
                    and _form_binding_identities(current.extension_form_bindings)
                    != _form_binding_identities(requested.extension_form_bindings)
                ):
                    raise ChangeModeError(
                        "resume/change policy would select different durable extension forms"
                    )
                if current.schema_version in {
                    _TARGET_SCHEMA_VERSION,
                    _METADATA_TARGET_SCHEMA_VERSION,
                    _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION,
                    _FORM_TARGET_SCHEMA_VERSION,
                }:
                    requested = ChangeTargetRecord(
                        task_id=requested.task_id,
                        change_mode=requested.change_mode,
                        mutation_target=requested.mutation_target,
                        plan_id=requested.plan_id,
                        plan_revision=requested.plan_revision,
                        reason=requested.reason,
                        extension_bindings=current.extension_bindings,
                        extension_metadata_bindings=current.extension_metadata_bindings,
                        extension_form_bindings=current.extension_form_bindings,
                        existing_extension_target=current.existing_extension_target,
                        schema_version=current.schema_version,
                    )
                if current.plan_id == plan.plan_id and current.plan_revision > plan.revision:
                    raise ChangeModeError("change-target state is ahead of the persisted plan")
                self._write(requested)
                return requested
            if current.plan_id == plan.plan_id and current.plan_revision > plan.revision:
                raise ChangeModeError("change-target state is ahead of the persisted plan")
        self._write(requested)
        return requested

    def assert_resume(
        self,
        *,
        state: TaskState,
        mode: ChangeMode,
        workspace: ScopedRuntimeWorkspace,
        existing_extension_target: ExistingExtensionMutationTarget | None = None,
    ) -> ChangeTargetRecord | None:
        current = self.load()
        if current is None:
            if workspace.policy_fingerprint is not None:
                raise ChangeModeError("persisted policy checkpoint lost its change-target record")
            return None
        if current.task_id != state.task_id or current.change_mode is not mode:
            raise ChangeModeError("change mode changed since the durable task selected its target")
        if current.existing_extension_target != existing_extension_target:
            raise ChangeModeError(
                "trusted existing extension target changed since durable target selection"
            )
        if not state.plan_revisions:
            raise ChangeModeError("durable change target exists without persisted plan provenance")
        latest = state.plan_revisions[-1]
        latest_identity = (latest.plan_id, latest.revision)
        current_identity = (current.plan_id, current.plan_revision)
        if current.mutation_target is None:
            if workspace.policy_fingerprint is not None:
                raise ChangeModeError("blocked change target cannot own a mutation checkpoint")
            if current_identity != latest_identity:
                raise ChangeModeError(
                    "durable blocked target does not match the latest persisted plan provenance"
                )
            return current

        if not any(
            item.plan_id == current.plan_id and item.revision == current.plan_revision
            for item in state.plan_revisions
        ):
            raise ChangeModeError("selected mutation target has no durable plan provenance")
        safe_pre_mutation = _safe_pre_mutation_state(state)
        if current_identity != latest_identity and not safe_pre_mutation:
            raise ChangeModeError(
                "selected mutation target does not match the latest persisted plan provenance"
            )
        if mode is ChangeMode.DIRECT and (
            current.mutation_target is not MutationTarget.BASE_CONFIGURATION
        ):
            raise ChangeModeError("direct mode cannot resume an extension mutation target")
        if mode is ChangeMode.EXTENSION_ONLY and (
            current.mutation_target is not MutationTarget.EXTENSION
        ):
            raise ChangeModeError("extension-only mode cannot resume a base mutation target")

        fingerprint = change_target_fingerprint(current)
        if workspace.policy_fingerprint is None:
            if not safe_pre_mutation:
                raise ChangeModeError(
                    "durable change target is missing checkpointed policy provenance"
                )
            return current
        if workspace.policy_fingerprint != fingerprint:
            raise ChangeModeError(
                "durable change target disagrees with checkpointed policy provenance"
            )
        try:
            workspace.bind_policy(fingerprint, current.mutation_target)
        except WorkspaceError as exc:
            raise ChangeModeError(
                "checkpointed mutation target conflicts with the active workspace target"
            ) from exc
        return current

    def _write(self, record: ChangeTargetRecord) -> None:
        directory = self._path.parent
        if not directory.is_dir():
            raise ChangeModeError("task directory is unavailable for change-target persistence")
        payload = _record_payload(record)
        data = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        temp = directory / f".{_TARGET_FILE}.{uuid4().hex}.tmp"
        try:
            with temp.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self._path)
        except OSError as exc:
            raise ChangeModeError("cannot persist durable change-target state") from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


class PolicyAwareInitialAuthor:
    """Select and checkpoint a repository-owned mutation target before model authoring."""

    def __init__(
        self,
        inner: _InitialAuthor,
        workspace: ScopedRuntimeWorkspace,
        target_store: ChangeTargetStore,
        checkpoint_store: _CheckpointStore,
        *,
        mode: ChangeMode,
        allow_direct_fallback: bool,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
        existing_extension_target: ExistingExtensionMutationTarget | None = None,
    ) -> None:
        self._inner = inner
        self._workspace = workspace
        self._store = target_store
        self._checkpoint_store = checkpoint_store
        self._mode = mode
        self._allow_direct_fallback = allow_direct_fallback
        self._preexisting_extensions = preexisting_extensions
        self._existing_extension_target = existing_extension_target

    async def prepare_target(
        self,
        state: TaskState,
        plan: Plan,
    ) -> InitialAuthoringResult:
        """Durably select/checkpoint the mutation target without invoking the inner author."""

        eligibility: ExtensionEligibility
        bindings: tuple[ExtensionModuleBinding, ...]
        metadata_bindings: tuple[ExtensionMetadataTargetBinding, ...]
        form_bindings: tuple[ExtensionFormTargetBinding, ...]
        direct_fallback_safe: bool
        try:
            if (
                self._existing_extension_target is not None
                and plan.change_class is not PlanChangeClass.CODE_ONLY
            ):
                eligibility = ExtensionEligibility(
                    False,
                    "selected existing extension target currently supports only "
                    "repository-certified #94 code-only BSL mutations",
                )
                bindings = ()
                metadata_bindings = ()
                form_bindings = ()
                direct_fallback_safe = False
            else:
                (
                    eligibility,
                    bindings,
                    metadata_bindings,
                    form_bindings,
                    direct_fallback_safe,
                ) = await asyncio.to_thread(
                    _extension_assessment_details,
                    plan,
                    self._workspace,
                    self._preexisting_extensions,
                    skip=self._mode is ChangeMode.DIRECT,
                )
            decision = select_change_target(
                self._mode,
                eligibility,
                allow_direct_fallback=(self._allow_direct_fallback and direct_fallback_safe),
            )
            selected_bindings = bindings if decision.target is MutationTarget.EXTENSION else ()
            selected_metadata_bindings = (
                metadata_bindings if decision.target is MutationTarget.EXTENSION else ()
            )
            selected_form_bindings = (
                form_bindings if decision.target is MutationTarget.EXTENSION else ()
            )
            record = self._store.record_decision(
                task_id=state.task_id,
                mode=self._mode,
                target=decision.target,
                plan=plan,
                reason=decision.reason,
                extension_bindings=selected_bindings,
                extension_metadata_bindings=selected_metadata_bindings,
                extension_form_bindings=selected_form_bindings,
                existing_extension_target=self._existing_extension_target,
            )
            if decision.target is not None:
                fingerprint = change_target_fingerprint(record)
                self._workspace.bind_policy(fingerprint, decision.target)
                checkpoint = self._workspace.create_attempt_snapshot()
                self._checkpoint_store.save_checkpoint(
                    state,
                    checkpoint,
                    updated_at=state.updated_at,
                )
        except (ChangeModeError, RuntimeStoreError, WorkspaceError) as exc:
            return InitialAuthoringResult(
                InitialAuthoringDecision.BLOCKED,
                (),
                f"change-mode target binding failed: {exc}",
            )
        if decision.target is None:
            return InitialAuthoringResult(
                InitialAuthoringDecision.BLOCKED,
                (),
                decision.reason,
            )
        return InitialAuthoringResult(
            InitialAuthoringDecision.SUCCEEDED,
            (),
            decision.reason,
        )

    async def author(
        self,
        state: TaskState,
        plan: Plan,
        *,
        controls: ModelControls = DEFAULT_MODEL_CONTROLS,
    ) -> InitialAuthoringResult:
        prepared = await self.prepare_target(state, plan)
        if prepared.decision is not InitialAuthoringDecision.SUCCEEDED:
            return prepared
        return await self._inner.author(state, plan, controls=controls)


def extension_eligibility(
    plan: Plan,
    workspace: ScopedRuntimeWorkspace,
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = (),
) -> ExtensionEligibility:
    eligibility, _, _, _ = _extension_assessment(
        plan,
        workspace,
        preexisting_extensions,
        skip=False,
    )
    return eligibility


def _extension_assessment(
    plan: Plan,
    workspace: ScopedRuntimeWorkspace,
    preexisting_extensions: tuple[ExistingExtensionInput, ...],
    *,
    skip: bool,
) -> tuple[
    ExtensionEligibility,
    tuple[ExtensionModuleBinding, ...],
    tuple[ExtensionMetadataTargetBinding, ...],
    bool,
]:
    eligibility, module_bindings, metadata_bindings, _, safe = _extension_assessment_details(
        plan,
        workspace,
        preexisting_extensions,
        skip=skip,
    )
    return eligibility, module_bindings, metadata_bindings, safe


def _extension_assessment_details(
    plan: Plan,
    workspace: ScopedRuntimeWorkspace,
    preexisting_extensions: tuple[ExistingExtensionInput, ...],
    *,
    skip: bool,
) -> tuple[
    ExtensionEligibility,
    tuple[ExtensionModuleBinding, ...],
    tuple[ExtensionMetadataTargetBinding, ...],
    tuple[ExtensionFormTargetBinding, ...],
    bool,
]:
    if skip:
        return (
            ExtensionEligibility(False, "direct mode does not require extension eligibility"),
            (),
            (),
            (),
            True,
        )
    if plan.change_class is PlanChangeClass.METADATA:
        eligibility, metadata_modules, metadata_bindings, safe = _metadata_extension_assessment(
            plan, workspace, preexisting_extensions
        )
        return eligibility, metadata_modules, metadata_bindings, (), safe
    if plan.change_class is PlanChangeClass.FORM:
        try:
            intent = validate_form_plan(plan)
        except (TypeError, ValueError) as exc:
            return (
                ExtensionEligibility(False, f"semantic form plan is invalid: {exc}"),
                (),
                (),
                (),
                False,
            )
        if intent is None:
            return (
                ExtensionEligibility(False, "form plan has no semantic intent"),
                (),
                (),
                (),
                False,
            )
        assessment = assess_extension_form_target(
            workspace.root,
            workspace.extension_root,
            intent.request.target,
            intent.request.form_name,
            preexisting_extensions=preexisting_extensions,
        )
        if not assessment.supported or assessment.binding is None:
            return (
                ExtensionEligibility(False, assessment.reason),
                (),
                (),
                (),
                assessment.direct_fallback_safe,
            )
        return (
            ExtensionEligibility(True, assessment.reason),
            (),
            (),
            (assessment.binding,),
            assessment.direct_fallback_safe,
        )
    if plan.change_class is not PlanChangeClass.CODE_ONLY:
        return (
            ExtensionEligibility(
                False,
                f"{plan.change_class.value} plans are not extension-safe in the current policy",
            ),
            (),
            (),
            (),
            True,
        )
    if plan.expected_mutation is not ExpectedMutationClass.SOURCE_EDIT:
        return (
            ExtensionEligibility(
                False,
                f"{plan.expected_mutation.value} mutation is not an extension source edit",
            ),
            (),
            (),
            (),
            True,
        )
    mutating = tuple(item for item in plan.resources if item.mutating)
    if not mutating:
        return ExtensionEligibility(False, "plan has no mutating resource"), (), (), (), True
    used = {capability for step in plan.implementation_steps for capability in step.capabilities}
    if CapabilityName.DUMP_OBJECTS in used:
        return (
            ExtensionEligibility(
                False,
                "extension execution cannot use base-source mutation capability dump-objects",
            ),
            (),
            (),
            (),
            True,
        )

    module_bindings: list[ExtensionModuleBinding] = []
    seen: set[str] = set()
    for item in mutating:
        if item.kind is not PlannedResourceKind.SOURCE_PATH:
            return (
                ExtensionEligibility(
                    False,
                    f"mutating resource {item.resource_id} is not a source path",
                ),
                (),
                (),
                (),
                True,
            )
        if not item.reference.casefold().endswith(".bsl"):
            return (
                ExtensionEligibility(
                    False,
                    f"mutating source {item.reference} is not a BSL module",
                ),
                (),
                (),
                (),
                True,
            )
        try:
            source = SourcePath(item.reference)
        except ValueError:
            return (
                ExtensionEligibility(False, f"mutating source path is unsafe: {item.reference}"),
                (),
                (),
                (),
                False,
            )
        key = source.value.casefold()
        if key in seen:
            return (
                ExtensionEligibility(False, "plan repeats one mutating extension source"),
                (),
                (),
                (),
                False,
            )
        seen.add(key)
        module_assessment = assess_extension_module(
            workspace.root,
            workspace.extension_root,
            source,
            preexisting_extensions=preexisting_extensions,
        )
        if not module_assessment.supported or module_assessment.binding is None:
            return (
                ExtensionEligibility(
                    False,
                    f"mutating source {source.value} is not certified for safe extension "
                    f"attachment mode: {module_assessment.reason}",
                ),
                (),
                (),
                (),
                module_assessment.direct_fallback_safe,
            )
        module_bindings.append(module_assessment.binding)

    normalized = tuple(
        sorted(
            module_bindings,
            key=lambda item: (item.logical_source.value.casefold(), item.logical_source.value),
        )
    )
    classes = ", ".join(sorted({item.module_class.value for item in normalized}))
    return (
        ExtensionEligibility(
            True,
            f"all mutating sources have repository-certified typed extension bindings ({classes})",
        ),
        normalized,
        (),
        (),
        True,
    )


def _metadata_extension_assessment(
    plan: Plan,
    workspace: ScopedRuntimeWorkspace,
    preexisting_extensions: tuple[ExistingExtensionInput, ...],
) -> tuple[
    ExtensionEligibility,
    tuple[ExtensionModuleBinding, ...],
    tuple[ExtensionMetadataTargetBinding, ...],
    bool,
]:
    if plan.expected_mutation is not ExpectedMutationClass.CONFIGURATION_CHANGE:
        return (
            ExtensionEligibility(
                False,
                f"{plan.expected_mutation.value} mutation is not structural metadata",
            ),
            (),
            (),
            True,
        )
    if len(plan.metadata_requests) != 1:
        return (
            ExtensionEligibility(False, "metadata plan lacks one typed semantic request"),
            (),
            (),
            False,
        )
    planned = plan.metadata_requests[0]
    mutating = tuple(item for item in plan.resources if item.mutating)
    if (
        len(mutating) != 1
        or mutating[0].kind is not PlannedResourceKind.CONFIGURATION_TARGET
        or mutating[0].reference != planned.request.target.reference
    ):
        return (
            ExtensionEligibility(
                False,
                "metadata plan mutation scope does not exactly match its typed target",
            ),
            (),
            (),
            False,
        )
    assessment = assess_extension_metadata_target(
        workspace.root,
        workspace.extension_root,
        planned.operation,
        planned.request.target,
        preexisting_extensions=preexisting_extensions,
    )
    if not assessment.supported or assessment.binding is None:
        return (
            ExtensionEligibility(False, assessment.reason),
            (),
            (),
            assessment.direct_fallback_safe,
        )
    return (
        ExtensionEligibility(True, assessment.reason),
        (),
        (assessment.binding,),
        True,
    )


def change_target_fingerprint(record: ChangeTargetRecord) -> str:
    payload: dict[str, object] = {
        "schema_version": record.schema_version,
        "task_id": record.task_id,
        "change_mode": record.change_mode.value,
        "mutation_target": (
            None if record.mutation_target is None else record.mutation_target.value
        ),
    }
    if record.schema_version == _TARGET_SCHEMA_VERSION:
        payload["extension_binding_identities"] = list(
            _binding_identities(record.extension_bindings)
        )
    elif record.schema_version == _METADATA_TARGET_SCHEMA_VERSION:
        payload["extension_metadata_binding_identities"] = list(
            _metadata_binding_identities(record.extension_metadata_bindings)
        )
    elif record.schema_version == _FORM_TARGET_SCHEMA_VERSION:
        payload["extension_form_binding_identities"] = list(
            _form_binding_identities(record.extension_form_bindings)
        )
    elif record.schema_version == _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION:
        target = record.existing_extension_target
        if target is None:
            raise ValueError("selected existing extension target fingerprint is unavailable")
        payload["existing_extension_target"] = target.to_dict()
        if record.extension_bindings:
            payload["extension_binding_identities"] = list(
                _binding_identities(record.extension_bindings)
            )
        if record.extension_metadata_bindings:
            payload["extension_metadata_binding_identities"] = list(
                _metadata_binding_identities(record.extension_metadata_bindings)
            )
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _record_schema(
    current: ChangeTargetRecord | None,
    target: MutationTarget | None,
    bindings: tuple[ExtensionModuleBinding, ...],
    metadata_bindings: tuple[ExtensionMetadataTargetBinding, ...],
    form_bindings: tuple[ExtensionFormTargetBinding, ...],
    existing_extension_target: ExistingExtensionMutationTarget | None,
) -> int:
    populated = sum(bool(items) for items in (bindings, metadata_bindings, form_bindings))
    if populated > 1:
        raise ChangeModeError("one change target cannot mix module, metadata, and form bindings")
    if current is None:
        if existing_extension_target is not None:
            return _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION
        if form_bindings:
            return _FORM_TARGET_SCHEMA_VERSION
        if metadata_bindings:
            return _METADATA_TARGET_SCHEMA_VERSION
        return _TARGET_SCHEMA_VERSION if bindings else _LEGACY_TARGET_SCHEMA_VERSION
    if current.schema_version == _LEGACY_TARGET_SCHEMA_VERSION and current.mutation_target is None:
        if target is MutationTarget.EXTENSION and form_bindings:
            return _FORM_TARGET_SCHEMA_VERSION
        if target is MutationTarget.EXTENSION and metadata_bindings:
            return _METADATA_TARGET_SCHEMA_VERSION
        if target is MutationTarget.EXTENSION and bindings:
            return _TARGET_SCHEMA_VERSION
    return current.schema_version


def _assert_legacy_binding_compatible(
    target: MutationTarget | None,
    bindings: tuple[ExtensionModuleBinding, ...],
) -> None:
    if target is not MutationTarget.EXTENSION or not bindings:
        return
    if len(bindings) != 1:
        raise ChangeModeError("legacy extension target cannot widen to multiple bound modules")
    binding = bindings[0]
    if (
        binding.module_class is not ExtensionModuleClass.MANAGED_APPLICATION
        or binding.logical_source.value.casefold() != _LEGACY_EXTENSION_SOURCE
    ):
        raise ChangeModeError(
            "legacy extension target cannot widen beyond ManagedApplicationModule"
        )


def _binding_identities(bindings: tuple[ExtensionModuleBinding, ...]) -> tuple[str, ...]:
    return tuple(item.identity_sha256 for item in bindings)


def _metadata_binding_identities(
    bindings: tuple[ExtensionMetadataTargetBinding, ...],
) -> tuple[str, ...]:
    return tuple(item.identity_sha256 for item in bindings)


def _form_binding_identities(
    bindings: tuple[ExtensionFormTargetBinding, ...],
) -> tuple[str, ...]:
    return tuple(item.identity_sha256 for item in bindings)


def _bindings_from_payload(raw: object) -> tuple[ExtensionModuleBinding, ...]:
    if not isinstance(raw, list):
        raise TypeError("extension_bindings must be an array")
    return tuple(_binding_from_payload(item) for item in raw)


def _binding_from_payload(raw: object) -> ExtensionModuleBinding:
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise TypeError("extension binding must be an object")
    expected = {
        "logical_source",
        "physical_source",
        "module_class",
        "base_module_sha256",
        "extension_module_sha256",
        "base_metadata_sha256",
        "extension_metadata_sha256",
        "base_object_uuid",
        "extension_object_uuid",
        "identity_sha256",
    }
    if set(raw) != expected:
        raise ValueError("extension binding has an invalid schema")
    binding = ExtensionModuleBinding(
        SourcePath(_binding_text(raw, "logical_source")),
        SourcePath(_binding_text(raw, "physical_source")),
        ExtensionModuleClass(_binding_text(raw, "module_class")),
        _binding_text(raw, "base_module_sha256"),
        _binding_text(raw, "extension_module_sha256"),
        _optional_binding_text(raw, "base_metadata_sha256"),
        _optional_binding_text(raw, "extension_metadata_sha256"),
        _optional_binding_text(raw, "base_object_uuid"),
        _optional_binding_text(raw, "extension_object_uuid"),
    )
    if binding.identity_sha256 != _binding_text(raw, "identity_sha256"):
        raise ValueError("extension binding identity digest does not match its payload")
    return binding


def _metadata_bindings_from_payload(
    raw: object,
) -> tuple[ExtensionMetadataTargetBinding, ...]:
    if not isinstance(raw, list):
        raise TypeError("extension_metadata_bindings must be an array")
    return tuple(_metadata_binding_from_payload(item) for item in raw)


def _metadata_binding_from_payload(raw: object) -> ExtensionMetadataTargetBinding:
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise TypeError("extension metadata binding must be an object")
    expected = {
        "operation",
        "target",
        "source_path",
        "base_source_sha256",
        "base_object_uuid",
        "identity_sha256",
    }
    if set(raw) != expected:
        raise ValueError("extension metadata binding has an invalid schema")
    target_raw = raw["target"]
    if not isinstance(target_raw, dict) or set(target_raw) != {
        "object_type",
        "name",
        "child_path",
    }:
        raise ValueError("extension metadata binding target has an invalid schema")
    child_path_raw = target_raw["child_path"]
    if not isinstance(child_path_raw, list) or any(
        not isinstance(item, str) for item in child_path_raw
    ):
        raise TypeError("extension metadata binding child_path must contain strings")
    binding = ExtensionMetadataTargetBinding(
        MetadataOperationName(_binding_text(raw, "operation")),
        ConfigurationTarget(
            _binding_text(target_raw, "object_type"),
            _binding_text(target_raw, "name"),
            tuple(child_path_raw),
        ),
        WorkspacePath(_binding_text(raw, "source_path")),
        _binding_text(raw, "base_source_sha256"),
        _binding_text(raw, "base_object_uuid"),
    )
    if binding.identity_sha256 != _binding_text(raw, "identity_sha256"):
        raise ValueError("extension metadata binding identity digest does not match its payload")
    return binding


def _form_bindings_from_payload(raw: object) -> tuple[ExtensionFormTargetBinding, ...]:
    if not isinstance(raw, list):
        raise TypeError("extension_form_bindings must be an array")
    result: list[ExtensionFormTargetBinding] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {
            "target",
            "form_name",
            "base_representation_sha256",
            "base_parent_uuid",
            "base_form_uuid",
            "identity_sha256",
        }:
            raise ValueError("extension form binding has an invalid schema")
        target_raw = item["target"]
        if not isinstance(target_raw, dict) or set(target_raw) != {
            "object_type",
            "name",
            "child_path",
        }:
            raise ValueError("extension form binding target has an invalid schema")
        child_path = target_raw["child_path"]
        if not isinstance(child_path, list) or any(
            not isinstance(part, str) for part in child_path
        ):
            raise TypeError("extension form binding child_path must contain strings")
        binding = ExtensionFormTargetBinding(
            ConfigurationTarget(
                _binding_text(target_raw, "object_type"),
                _binding_text(target_raw, "name"),
                tuple(child_path),
            ),
            _binding_text(item, "form_name"),
            _binding_text(item, "base_representation_sha256"),
            _binding_text(item, "base_parent_uuid"),
            _binding_text(item, "base_form_uuid"),
        )
        if binding.identity_sha256 != _binding_text(item, "identity_sha256"):
            raise ValueError("extension form binding identity digest does not match its payload")
        result.append(binding)
    return tuple(result)


def _safe_pre_mutation_state(state: TaskState) -> bool:
    return state.status is TaskStatus.EXECUTING and state.current_attempt is None


def _record_payload(record: ChangeTargetRecord) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": record.schema_version,
        "task_id": record.task_id,
        "change_mode": record.change_mode.value,
        "mutation_target": (
            None if record.mutation_target is None else record.mutation_target.value
        ),
        "plan_id": record.plan_id,
        "plan_revision": record.plan_revision,
        "reason": record.reason,
    }
    if record.schema_version == _TARGET_SCHEMA_VERSION:
        payload["extension_bindings"] = [item.to_dict() for item in record.extension_bindings]
    elif record.schema_version == _METADATA_TARGET_SCHEMA_VERSION:
        payload["extension_bindings"] = []
        payload["extension_metadata_bindings"] = [
            item.to_dict() for item in record.extension_metadata_bindings
        ]
    elif record.schema_version == _FORM_TARGET_SCHEMA_VERSION:
        payload["extension_bindings"] = []
        payload["extension_metadata_bindings"] = []
        payload["extension_form_bindings"] = [
            item.to_dict() for item in record.extension_form_bindings
        ]
    elif record.schema_version == _EXISTING_EXTENSION_TARGET_SCHEMA_VERSION:
        target = record.existing_extension_target
        if target is None:
            raise ValueError("selected existing extension target payload is unavailable")
        payload["extension_bindings"] = [item.to_dict() for item in record.extension_bindings]
        payload["extension_metadata_bindings"] = [
            item.to_dict() for item in record.extension_metadata_bindings
        ]
        payload["existing_extension_target"] = target.to_dict()
    return payload


def _text(payload: dict[str, object], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be non-empty text")
    return value


def _integer(payload: dict[str, object], key: str) -> int:
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return value


def _binding_text(payload: dict[str, object], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"extension binding {key} must be non-empty text")
    return value


def _optional_binding_text(payload: dict[str, object], key: str) -> str | None:
    value = payload[key]
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"extension binding {key} must be text or null")
    return value


__all__ = [
    "ChangeModeError",
    "ChangeTargetRecord",
    "ChangeTargetStore",
    "PolicyAwareInitialAuthor",
    "change_target_fingerprint",
    "extension_eligibility",
]
