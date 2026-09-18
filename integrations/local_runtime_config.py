from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path
from typing import Any

from agent.change_policy import ChangeMode
from agent.runtime import RuntimeControls, RuntimeIdentity
from agent.runtime_store import config_fingerprint
from tools.model import MODEL_STAGES, ModelControls, ModelStage
from tools.onec import OperationControls

from .effective_configuration import (
    EffectiveConfigurationError,
    EffectiveConfigurationManifest,
    ExistingExtensionInput,
    ExistingExtensionMutationTarget,
    normalize_existing_extensions,
    parse_existing_extension_mutation_target,
    parse_existing_extensions,
    resolve_existing_extension_mutation_target,
)
from .llm import provider_spec
from .model_profiles import ModelProfile
from .onec_cli.check_profile import (
    ConfigurationCheckProfile,
    bind_configuration_check_profile_to_source_origin,
)

_LEGACY_CONFIG_SCHEMA_VERSION = 1
_CHANGE_POLICY_CONFIG_SCHEMA_VERSION = 2
_MODEL_PROFILE_CONFIG_SCHEMA_VERSION = 3
_EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION = 4
_EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION = 5
_SUPPORTED_CONFIG_SCHEMA_VERSIONS = frozenset(
    {
        _LEGACY_CONFIG_SCHEMA_VERSION,
        _CHANGE_POLICY_CONFIG_SCHEMA_VERSION,
        _MODEL_PROFILE_CONFIG_SCHEMA_VERSION,
        _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION,
        _EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION,
    }
)
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_SECRET_KEYS = ("password", "secret", "token", "api_key")
_REPARSE_POINT = 0x400
_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "workspace_root",
        "task_root",
        "mcp_root",
        "skills_root",
        "python_executable",
        "onec_executable",
        "provider",
        "model",
        "api_key_env",
        "reasoning_effort",
        "model_profiles",
        "source_origin",
        "source_revision",
        "max_attempts",
        "model_timeout_seconds",
        "operation_timeout_seconds",
        "max_cycles",
        "change_mode",
        "allow_direct_fallback",
        "extension_source_root",
        "extension_name",
        "preexisting_extensions",
        "existing_extension_mutation_target",
    }
)
_PROFILE_KEYS = frozenset({"provider", "model", "api_key_env", "reasoning_effort"})


class LocalRuntimeConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LocalTaskPaths:
    task_dir: Path
    workspace_state_root: Path
    onec_run_root: Path
    evidence_root: Path
    extension_source_root: Path | None = None
    extension_state_root: Path | None = None
    effective_extension_source_root: Path | None = None


@dataclass(frozen=True, slots=True)
class LocalRuntimeConfig:
    workspace_root: Path
    task_root: Path
    mcp_root: Path
    skills_root: Path
    python_executable: Path
    onec_executable: Path | None
    provider: str
    model: str
    api_key_env: str
    reasoning_effort: str | None
    source_origin: str
    source_revision: str
    max_attempts: int = 3
    model_timeout_seconds: float = 120.0
    operation_timeout_seconds: float = 180.0
    max_cycles: int = 4
    change_mode: ChangeMode = ChangeMode.EXTENSION_FIRST
    allow_direct_fallback: bool = False
    extension_source_root: Path | None = None
    extension_name: str = "OneCAIAgent"
    schema_version: int = _CHANGE_POLICY_CONFIG_SCHEMA_VERSION
    model_profiles: tuple[tuple[ModelStage, ModelProfile], ...] = ()
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = ()
    existing_extension_mutation_target: ExistingExtensionMutationTarget | None = None
    configuration_check_profile: ConfigurationCheckProfile = ConfigurationCheckProfile.STRICT

    def __post_init__(self) -> None:
        if self.schema_version not in _SUPPORTED_CONFIG_SCHEMA_VERSIONS:
            raise LocalRuntimeConfigError("unsupported local runtime config schema version")
        if self.schema_version == _LEGACY_CONFIG_SCHEMA_VERSION and (
            self.change_mode is not ChangeMode.DIRECT
            or self.allow_direct_fallback
            or self.extension_source_root is not None
        ):
            raise LocalRuntimeConfigError(
                "schema version 1 preserves legacy direct mode; use schema version 2 for change policy"
            )
        if self.schema_version < _MODEL_PROFILE_CONFIG_SCHEMA_VERSION and self.model_profiles:
            raise LocalRuntimeConfigError(
                "model_profiles requires local runtime config schema version 3"
            )
        if (
            self.schema_version < _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION
            and self.preexisting_extensions
        ):
            raise LocalRuntimeConfigError(
                "preexisting_extensions requires local runtime config schema version 4"
            )
        if (
            self.schema_version < _EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION
            and self.existing_extension_mutation_target is not None
        ):
            raise LocalRuntimeConfigError(
                "existing_extension_mutation_target requires local runtime config schema version 5"
            )
        for name in ("provider", "model", "api_key_env", "source_origin", "source_revision"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise LocalRuntimeConfigError(f"{name} must be a non-empty string")
        if not isinstance(self.change_mode, ChangeMode):
            raise LocalRuntimeConfigError("change_mode must be a ChangeMode")
        if not isinstance(self.allow_direct_fallback, bool):
            raise LocalRuntimeConfigError("allow_direct_fallback must be a boolean")
        if not isinstance(self.configuration_check_profile, ConfigurationCheckProfile):
            raise LocalRuntimeConfigError(
                "configuration_check_profile must be a ConfigurationCheckProfile"
            )
        extension_name = self.extension_name.strip()
        if not re.fullmatch(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}", extension_name):
            raise LocalRuntimeConfigError("extension_name must be one safe 1C identifier")
        object.__setattr__(self, "extension_name", extension_name)

        provider = self.provider.strip().casefold()
        model = self.model.strip()
        api_key_env = self.api_key_env.strip()
        reasoning = self.reasoning_effort
        if reasoning is not None:
            reasoning = reasoning.strip().casefold()
        try:
            fallback = ModelProfile(provider, model, api_key_env, reasoning)
        except (TypeError, ValueError) as exc:
            raise LocalRuntimeConfigError(str(exc)) from None
        object.__setattr__(self, "provider", fallback.provider)
        object.__setattr__(self, "model", fallback.model)
        object.__setattr__(self, "api_key_env", fallback.api_key_env)
        object.__setattr__(self, "reasoning_effort", fallback.reasoning_effort)
        source_origin = self.source_origin.strip()
        object.__setattr__(self, "source_revision", self.source_revision.strip())
        try:
            bound_source_origin = bind_configuration_check_profile_to_source_origin(
                source_origin,
                self.configuration_check_profile,
            )
        except ValueError as exc:
            raise LocalRuntimeConfigError(str(exc)) from None
        object.__setattr__(self, "source_origin", bound_source_origin)
        try:
            normalized_profiles = _normalize_stage_profiles(self.model_profiles)
            normalized_extensions = normalize_existing_extensions(self.preexisting_extensions)
            if self.schema_version >= _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION:
                EffectiveConfigurationManifest(
                    self.source_origin,
                    self.source_revision,
                    normalized_extensions,
                )
        except (TypeError, ValueError, EffectiveConfigurationError) as exc:
            raise LocalRuntimeConfigError(str(exc)) from None
        object.__setattr__(self, "model_profiles", normalized_profiles)
        object.__setattr__(self, "preexisting_extensions", normalized_extensions)

        selected_existing: ExistingExtensionInput | None = None
        if self.existing_extension_mutation_target is not None:
            try:
                selected_existing = resolve_existing_extension_mutation_target(
                    self.existing_extension_mutation_target,
                    normalized_extensions,
                )
            except (TypeError, EffectiveConfigurationError) as exc:
                raise LocalRuntimeConfigError(str(exc)) from None
            if self.change_mode is ChangeMode.DIRECT:
                raise LocalRuntimeConfigError(
                    "existing extension mutation target requires an extension change mode"
                )
            if self.allow_direct_fallback:
                raise LocalRuntimeConfigError(
                    "existing extension mutation target cannot allow direct/base fallback"
                )
            if self.extension_source_root is not None:
                raise LocalRuntimeConfigError(
                    "existing extension mutation target cannot also use extension_source_root"
                )

        if self.max_attempts < 1 or self.max_attempts > 12:
            raise LocalRuntimeConfigError("max_attempts must be between 1 and 12")
        if self.max_cycles < 1 or self.max_cycles > 12:
            raise LocalRuntimeConfigError("max_cycles must be between 1 and 12")
        if (
            not isfinite(self.model_timeout_seconds)
            or not isfinite(self.operation_timeout_seconds)
            or self.model_timeout_seconds <= 0
            or self.operation_timeout_seconds <= 0
        ):
            raise LocalRuntimeConfigError("runtime timeouts must be finite and positive")
        if self.workspace_root == self.task_root or self.workspace_root in self.task_root.parents:
            raise LocalRuntimeConfigError("task_root must not be inside the mutable workspace")
        if self.task_root in self.workspace_root.parents:
            raise LocalRuntimeConfigError("task_root must not contain the mutable workspace")
        if (
            self.change_mode is not ChangeMode.DIRECT
            and self.extension_source_root is not None
            and _paths_overlap(self.extension_source_root, self.workspace_root)
        ):
            raise LocalRuntimeConfigError(
                "extension_source_root template must be separate from the base mutable workspace"
            )
        for item in normalized_extensions:
            if _paths_overlap(item.source_root, self.workspace_root) or _paths_overlap(
                item.source_root, self.task_root
            ):
                raise LocalRuntimeConfigError(
                    "pre-existing extension source must be separate from mutable base/task state"
                )
            if self.extension_source_root is not None and _paths_overlap(
                item.source_root, self.extension_source_root
            ):
                raise LocalRuntimeConfigError(
                    "pre-existing extension source must be separate from task extension template"
                )
            for dependency_label, dependency_root in (
                ("MCP", self.mcp_root),
                ("skills", self.skills_root),
            ):
                if _paths_overlap(item.source_root, dependency_root):
                    raise LocalRuntimeConfigError(
                        "pre-existing extension source must be separate from "
                        f"{dependency_label} dependency root"
                    )
        if (
            selected_existing is None
            and self.change_mode is not ChangeMode.DIRECT
            and any(
                item.name.casefold() == extension_name.casefold()
                for item in normalized_extensions
            )
        ):
            raise LocalRuntimeConfigError(
                "task-owned extension name collides with a pre-existing extension"
            )

    @property
    def selected_existing_extension(self) -> ExistingExtensionInput | None:
        target = self.existing_extension_mutation_target
        if target is None:
            return None
        try:
            return resolve_existing_extension_mutation_target(
                target,
                self.preexisting_extensions,
            )
        except (TypeError, EffectiveConfigurationError) as exc:
            raise LocalRuntimeConfigError(str(exc)) from None

    @property
    def mutation_extension_name(self) -> str:
        selected = self.selected_existing_extension
        return self.extension_name if selected is None else selected.name

    @property
    def mutation_extension_source_root(self) -> Path | None:
        selected = self.selected_existing_extension
        return self.extension_source_root if selected is None else selected.source_root

    @property
    def runtime_identity(self) -> RuntimeIdentity:
        return RuntimeIdentity(
            config_fingerprint(self.identity_payload()),
            self.source_origin,
            self.source_revision,
        )

    @property
    def runtime_controls(self) -> RuntimeControls:
        return RuntimeControls(
            model=ModelControls(timeout_seconds=self.model_timeout_seconds),
            operation=OperationControls(timeout_seconds=self.operation_timeout_seconds),
            max_cycles=self.max_cycles,
        )

    @property
    def effective_configuration_manifest(self) -> EffectiveConfigurationManifest:
        return EffectiveConfigurationManifest(
            self.source_origin,
            self.source_revision,
            self.preexisting_extensions,
        )

    def effective_model_profiles(self) -> dict[ModelStage, ModelProfile]:
        fallback = ModelProfile(
            self.provider,
            self.model,
            self.api_key_env,
            self.reasoning_effort,
        )
        result = {stage: fallback for stage in MODEL_STAGES}
        result.update(dict(self.model_profiles))
        return {stage: result[stage] for stage in MODEL_STAGES}

    def identity_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "workspace_root": str(self.workspace_root),
            "task_root": str(self.task_root),
            "mcp_root": str(self.mcp_root),
            "skills_root": str(self.skills_root),
            "python_executable": str(self.python_executable),
            "onec_executable": None if self.onec_executable is None else str(self.onec_executable),
            "source_origin": self.source_origin,
            "source_revision": self.source_revision,
            "max_attempts": self.max_attempts,
            "model_timeout_seconds": self.model_timeout_seconds,
            "operation_timeout_seconds": self.operation_timeout_seconds,
            "max_cycles": self.max_cycles,
        }
        if self.schema_version < _MODEL_PROFILE_CONFIG_SCHEMA_VERSION:
            payload.update(
                {
                    "provider": self.provider,
                    "model": self.model,
                    "api_key_env": self.api_key_env,
                    "reasoning_effort": self.reasoning_effort,
                }
            )
        if self.schema_version >= _CHANGE_POLICY_CONFIG_SCHEMA_VERSION:
            payload.update(
                {
                    "change_mode": self.change_mode.value,
                    "allow_direct_fallback": self.allow_direct_fallback,
                    "extension_source_root": (
                        None
                        if self.extension_source_root is None
                        else str(self.extension_source_root)
                    ),
                    "extension_name": self.extension_name,
                }
            )
        if self.schema_version >= _MODEL_PROFILE_CONFIG_SCHEMA_VERSION:
            payload["model_profiles"] = {
                stage.value: profile.identity_payload()
                for stage, profile in self.effective_model_profiles().items()
            }
        if self.schema_version >= _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION:
            payload["effective_configuration"] = self.effective_configuration_manifest.to_dict()
        if self.schema_version >= _EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION:
            payload["existing_extension_mutation_target"] = (
                None
                if self.existing_extension_mutation_target is None
                else self.existing_extension_mutation_target.to_dict()
            )
        if self.configuration_check_profile is not ConfigurationCheckProfile.STRICT:
            payload["configuration_check_profile"] = self.configuration_check_profile.value
        return payload

    def with_overrides(
        self,
        *,
        workspace_root: Path | None = None,
        task_root: Path | None = None,
        provider: str | None = None,
        model: str | None = None,
        api_key_env: str | None = None,
        reasoning_effort: str | None = None,
        max_attempts: int | None = None,
        model_timeout_seconds: float | None = None,
        operation_timeout_seconds: float | None = None,
        max_cycles: int | None = None,
        change_mode: ChangeMode | None = None,
        allow_direct_fallback: bool | None = None,
        extension_source_root: Path | None = None,
        extension_name: str | None = None,
        preexisting_extensions: tuple[ExistingExtensionInput, ...] | None = None,
        existing_extension_mutation_target: ExistingExtensionMutationTarget | None = None,
        configuration_check_profile: ConfigurationCheckProfile | None = None,
    ) -> LocalRuntimeConfig:
        if (
            self.schema_version >= _MODEL_PROFILE_CONFIG_SCHEMA_VERSION
            and self.model_profiles
            and any(value is not None for value in (provider, model, api_key_env, reasoning_effort))
        ):
            raise LocalRuntimeConfigError(
                "global model overrides cannot be combined with explicit model_profiles"
            )
        selected_provider = self.provider if provider is None else provider.strip().casefold()
        try:
            spec = provider_spec(selected_provider)
        except ValueError as exc:
            raise LocalRuntimeConfigError(str(exc)) from None
        provider_changed = selected_provider != self.provider
        selected_model = (
            spec.default_model
            if provider_changed and model is None
            else (self.model if model is None else model)
        )
        selected_api_key_env = (
            spec.default_api_key_env
            if provider_changed and api_key_env is None
            else (self.api_key_env if api_key_env is None else api_key_env)
        )
        selected_reasoning = (
            None
            if provider_changed and reasoning_effort is None
            else (self.reasoning_effort if reasoning_effort is None else reasoning_effort)
        )
        selected_change_mode = self.change_mode if change_mode is None else change_mode
        selected_fallback = (
            self.allow_direct_fallback if allow_direct_fallback is None else allow_direct_fallback
        )
        selected_extension_source = (
            self.extension_source_root
            if extension_source_root is None
            else Path(os.path.abspath(extension_source_root))
        )
        selected_existing = (
            self.preexisting_extensions
            if preexisting_extensions is None
            else normalize_existing_extensions(preexisting_extensions)
        )
        selected_check_profile = (
            self.configuration_check_profile
            if configuration_check_profile is None
            else configuration_check_profile
        )
        selected_schema = self.schema_version
        if self.schema_version == _LEGACY_CONFIG_SCHEMA_VERSION and (
            selected_change_mode is not ChangeMode.DIRECT
            or selected_fallback
            or selected_extension_source is not None
        ):
            selected_schema = _CHANGE_POLICY_CONFIG_SCHEMA_VERSION
        selected_existing_target = (
            self.existing_extension_mutation_target
            if existing_extension_mutation_target is None
            else existing_extension_mutation_target
        )
        if selected_existing and selected_schema < _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION:
            selected_schema = _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION
        if (
            selected_existing_target is not None
            and selected_schema < _EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION
        ):
            selected_schema = _EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION
        updated = replace(
            self,
            workspace_root=(
                self.workspace_root
                if workspace_root is None
                else Path(os.path.abspath(workspace_root))
            ),
            task_root=(self.task_root if task_root is None else Path(os.path.abspath(task_root))),
            provider=selected_provider,
            model=selected_model,
            api_key_env=selected_api_key_env,
            reasoning_effort=selected_reasoning,
            max_attempts=self.max_attempts if max_attempts is None else max_attempts,
            model_timeout_seconds=(
                self.model_timeout_seconds
                if model_timeout_seconds is None
                else model_timeout_seconds
            ),
            operation_timeout_seconds=(
                self.operation_timeout_seconds
                if operation_timeout_seconds is None
                else operation_timeout_seconds
            ),
            max_cycles=self.max_cycles if max_cycles is None else max_cycles,
            change_mode=selected_change_mode,
            allow_direct_fallback=selected_fallback,
            extension_source_root=selected_extension_source,
            extension_name=self.extension_name if extension_name is None else extension_name,
            schema_version=selected_schema,
            preexisting_extensions=selected_existing,
            existing_extension_mutation_target=selected_existing_target,
            configuration_check_profile=selected_check_profile,
        )
        _validate_input_paths(updated)
        return updated

    def task_paths(self, task_id: str) -> LocalTaskPaths:
        if not _TASK_ID.fullmatch(task_id):
            raise LocalRuntimeConfigError("task_id is not a safe local task identity")
        root = self.task_root
        task_dir = root / task_id
        return LocalTaskPaths(
            task_dir=task_dir,
            workspace_state_root=root / f".workspace-{task_id}",
            onec_run_root=root / f".onec-test-{task_id}",
            evidence_root=task_dir / "evidence",
            extension_source_root=root / f".extension-source-{task_id}",
            extension_state_root=root / f".extension-workspace-{task_id}",
            effective_extension_source_root=root / f".effective-extensions-{task_id}",
        )


def load_local_runtime_config(path: Path) -> LocalRuntimeConfig:
    config_path = Path(path).resolve(strict=True)
    try:
        value: Any = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LocalRuntimeConfigError("local runtime config must be valid UTF-8 JSON") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise LocalRuntimeConfigError("local runtime config must be a JSON object")
    secret_fields = sorted(
        key
        for key in value
        if key != "api_key_env" and any(marker in key.casefold() for marker in _SECRET_KEYS)
    )
    if secret_fields:
        raise LocalRuntimeConfigError(
            "secrets must come from environment variables, not runtime config fields"
        )
    unknown = sorted(set(value) - _ALLOWED_KEYS)
    if unknown:
        raise LocalRuntimeConfigError(f"unknown local runtime config fields: {unknown}")
    schema = _integer(value, "schema_version", default=_LEGACY_CONFIG_SCHEMA_VERSION)
    if schema not in _SUPPORTED_CONFIG_SCHEMA_VERSIONS:
        raise LocalRuntimeConfigError("unsupported local runtime config schema version")
    if schema < _MODEL_PROFILE_CONFIG_SCHEMA_VERSION and "model_profiles" in value:
        raise LocalRuntimeConfigError(
            "model_profiles requires local runtime config schema version 3"
        )
    if (
        schema < _EFFECTIVE_CONFIGURATION_CONFIG_SCHEMA_VERSION
        and "preexisting_extensions" in value
    ):
        raise LocalRuntimeConfigError(
            "preexisting_extensions requires local runtime config schema version 4"
        )
    if (
        schema < _EXISTING_EXTENSION_TARGET_CONFIG_SCHEMA_VERSION
        and "existing_extension_mutation_target" in value
    ):
        raise LocalRuntimeConfigError(
            "existing_extension_mutation_target requires local runtime config schema version 5"
        )
    base = config_path.parent
    workspace = _path(value, "workspace_root", base=base, required=True)
    task_root = _path(value, "task_root", base=base, required=True)
    mcp_root = _path(value, "mcp_root", base=base, required=True)
    skills_root = _path(value, "skills_root", base=base, required=True)
    python_executable = _path(
        value,
        "python_executable",
        base=base,
        default=Path(sys.executable),
    )
    onec_executable = _optional_path(value, "onec_executable", base=base)
    provider = _string(value, "provider", default="openai").casefold()
    try:
        spec = provider_spec(provider)
    except ValueError as exc:
        raise LocalRuntimeConfigError(str(exc)) from None
    model = _string(value, "model", default=spec.default_model)
    api_key_env = _string(value, "api_key_env", default=spec.default_api_key_env)
    reasoning = value.get("reasoning_effort")
    if reasoning is not None and not isinstance(reasoning, str):
        raise LocalRuntimeConfigError("reasoning_effort must be a string or null")
    try:
        fallback_profile = ModelProfile(provider, model, api_key_env, reasoning)
    except (TypeError, ValueError) as exc:
        raise LocalRuntimeConfigError(str(exc)) from None
    profiles = _parse_model_profiles(
        value.get("model_profiles"),
        fallback=fallback_profile,
    )
    try:
        existing_extensions = parse_existing_extensions(
            value.get("preexisting_extensions"),
            base=base,
        )
        existing_extension_target = parse_existing_extension_mutation_target(
            value.get("existing_extension_mutation_target")
        )
    except EffectiveConfigurationError as exc:
        raise LocalRuntimeConfigError(str(exc)) from None
    source_origin = _string(value, "source_origin", default="local-workspace")
    source_revision = _string(value, "source_revision", default="local")
    default_mode = (
        ChangeMode.DIRECT if schema == _LEGACY_CONFIG_SCHEMA_VERSION else ChangeMode.EXTENSION_FIRST
    )
    try:
        change_mode = ChangeMode(_string(value, "change_mode", default=default_mode.value))
    except ValueError as exc:
        configured = value.get("change_mode")
        raise LocalRuntimeConfigError(f"unsupported change_mode: {configured}") from exc
    allow_direct_fallback = _boolean(value, "allow_direct_fallback", default=False)
    extension_source_root = _optional_path(value, "extension_source_root", base=base)
    extension_name = _string(value, "extension_name", default="OneCAIAgent")
    config = LocalRuntimeConfig(
        workspace_root=workspace,
        task_root=task_root,
        mcp_root=mcp_root,
        skills_root=skills_root,
        python_executable=python_executable,
        onec_executable=onec_executable,
        provider=fallback_profile.provider,
        model=fallback_profile.model,
        api_key_env=fallback_profile.api_key_env,
        reasoning_effort=fallback_profile.reasoning_effort,
        source_origin=source_origin,
        source_revision=source_revision,
        max_attempts=_integer(value, "max_attempts", default=3),
        model_timeout_seconds=_number(value, "model_timeout_seconds", default=120.0),
        operation_timeout_seconds=_number(value, "operation_timeout_seconds", default=180.0),
        max_cycles=_integer(value, "max_cycles", default=4),
        change_mode=change_mode,
        allow_direct_fallback=allow_direct_fallback,
        extension_source_root=extension_source_root,
        extension_name=extension_name,
        schema_version=schema,
        model_profiles=profiles,
        preexisting_extensions=existing_extensions,
        existing_extension_mutation_target=existing_extension_target,
    )
    _validate_input_paths(config)
    return config


def _parse_model_profiles(
    raw: object,
    *,
    fallback: ModelProfile,
) -> tuple[tuple[ModelStage, ModelProfile], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise LocalRuntimeConfigError("model_profiles must be an object keyed by model stage")
    result: list[tuple[ModelStage, ModelProfile]] = []
    for stage_name, profile_value in raw.items():
        try:
            stage = ModelStage(stage_name)
        except ValueError:
            raise LocalRuntimeConfigError(f"unknown model profile stage: {stage_name}") from None
        if not isinstance(profile_value, dict) or any(
            not isinstance(key, str) for key in profile_value
        ):
            raise LocalRuntimeConfigError(f"model profile {stage.value} must be an object")
        secret_fields = sorted(
            key
            for key in profile_value
            if key != "api_key_env" and any(marker in key.casefold() for marker in _SECRET_KEYS)
        )
        if secret_fields:
            raise LocalRuntimeConfigError(
                f"model profile {stage.value} must reference credentials by environment variable"
            )
        unknown = sorted(set(profile_value) - _PROFILE_KEYS)
        if unknown:
            raise LocalRuntimeConfigError(
                f"unknown model profile fields for {stage.value}: {unknown}"
            )
        try:
            result.append((stage, _stage_profile(profile_value, fallback=fallback)))
        except (TypeError, ValueError) as exc:
            raise LocalRuntimeConfigError(f"invalid model profile {stage.value}: {exc}") from None
    return tuple(result)


def _stage_profile(raw: dict[str, object], *, fallback: ModelProfile) -> ModelProfile:
    raw_provider = raw.get("provider")
    if raw_provider is not None and (not isinstance(raw_provider, str) or not raw_provider.strip()):
        raise ValueError("provider must be a non-empty string")
    provider = fallback.provider if raw_provider is None else raw_provider.strip().casefold()
    spec = provider_spec(provider)
    provider_changed = provider != fallback.provider

    raw_model = raw.get("model")
    if raw_model is not None and (not isinstance(raw_model, str) or not raw_model.strip()):
        raise ValueError("model must be a non-empty string")
    model = (
        spec.default_model
        if provider_changed and raw_model is None
        else fallback.model
        if raw_model is None
        else raw_model.strip()
    )

    raw_env = raw.get("api_key_env")
    if raw_env is not None and (not isinstance(raw_env, str) or not raw_env.strip()):
        raise ValueError("api_key_env must be a non-empty string")
    api_key_env = (
        spec.default_api_key_env
        if provider_changed and raw_env is None
        else fallback.api_key_env
        if raw_env is None
        else raw_env.strip()
    )

    if "reasoning_effort" in raw:
        raw_reasoning = raw["reasoning_effort"]
        if raw_reasoning is not None and not isinstance(raw_reasoning, str):
            raise ValueError("reasoning_effort must be a string or null")
        reasoning = raw_reasoning
    elif provider_changed:
        reasoning = None
    else:
        reasoning = fallback.reasoning_effort
    return ModelProfile(provider, model, api_key_env, reasoning)


def _normalize_stage_profiles(
    profiles: tuple[tuple[ModelStage, ModelProfile], ...],
) -> tuple[tuple[ModelStage, ModelProfile], ...]:
    seen: set[ModelStage] = set()
    normalized: dict[ModelStage, ModelProfile] = {}
    for item in profiles:
        if not isinstance(item, tuple) or len(item) != 2:
            raise LocalRuntimeConfigError("model_profiles entries must be stage/profile pairs")
        stage, profile = item
        if not isinstance(stage, ModelStage) or not isinstance(profile, ModelProfile):
            raise LocalRuntimeConfigError("model_profiles entries use invalid stage/profile values")
        if stage in seen:
            raise LocalRuntimeConfigError(f"duplicate model profile stage: {stage.value}")
        seen.add(stage)
        normalized[stage] = profile
    return tuple((stage, normalized[stage]) for stage in MODEL_STAGES if stage in normalized)


def _validate_input_paths(config: LocalRuntimeConfig) -> None:
    for label, path in (
        ("workspace_root", config.workspace_root),
        ("mcp_root", config.mcp_root),
        ("skills_root", config.skills_root),
    ):
        if not _is_real_directory(path):
            raise LocalRuntimeConfigError(f"{label} must be an existing real directory: {path}")
    if not config.python_executable.is_file():
        raise LocalRuntimeConfigError("python_executable is unavailable")
    if config.onec_executable is not None and not config.onec_executable.is_file():
        raise LocalRuntimeConfigError("onec_executable is unavailable")
    parent = config.task_root.parent
    if not parent.is_dir():
        raise LocalRuntimeConfigError("task_root parent must already exist")
    if config.task_root.exists() and not _is_real_directory(config.task_root):
        raise LocalRuntimeConfigError("task_root must be a real directory when it already exists")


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


def _paths_overlap(left: Path, right: Path) -> bool:
    left_real = Path(os.path.realpath(os.path.abspath(left)))
    right_real = Path(os.path.realpath(os.path.abspath(right)))
    return (
        left_real == right_real
        or left_real in right_real.parents
        or right_real in left_real.parents
    )


def _path(
    payload: dict[str, object],
    key: str,
    *,
    base: Path,
    required: bool = False,
    default: Path | None = None,
) -> Path:
    raw = payload.get(key)
    if raw is None:
        if required or default is None:
            raise LocalRuntimeConfigError(f"missing local runtime config field: {key}")
        path = default
    elif isinstance(raw, str) and raw.strip():
        path = Path(raw)
    else:
        raise LocalRuntimeConfigError(f"{key} must be a non-empty path string")
    if not path.is_absolute():
        path = base / path
    return Path(os.path.abspath(path))


def _optional_path(payload: dict[str, object], key: str, *, base: Path) -> Path | None:
    raw = payload.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise LocalRuntimeConfigError(f"{key} must be a path string or null")
    path = Path(raw)
    if not path.is_absolute():
        path = base / path
    return Path(os.path.abspath(path))


def _string(payload: dict[str, object], key: str, *, default: str) -> str:
    value = payload.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise LocalRuntimeConfigError(f"{key} must be a non-empty string")
    return value.strip()


def _integer(payload: dict[str, object], key: str, *, default: int) -> int:
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise LocalRuntimeConfigError(f"{key} must be an integer")
    return value


def _number(payload: dict[str, object], key: str, *, default: float) -> float:
    value = payload.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LocalRuntimeConfigError(f"{key} must be a number")
    return float(value)


def _boolean(payload: dict[str, object], key: str, *, default: bool) -> bool:
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise LocalRuntimeConfigError(f"{key} must be a boolean")
    return value


__all__ = [
    "LocalRuntimeConfig",
    "LocalRuntimeConfigError",
    "LocalTaskPaths",
    "load_local_runtime_config",
]
