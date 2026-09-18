from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

from agent.change_policy import ChangeMode
from tools.onec import OperationControls

from .effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionMutationTarget,
    source_tree_fingerprint,
)
from .infobase_intake import (
    InfobaseCredentials,
    InfobaseIntakeSettings,
    PreparedInfobaseCapture,
    SelectedInfobase,
)
from .local_runtime_config import LocalRuntimeConfig, LocalRuntimeConfigError
from .runtime_platform_version import (
    PlatformVersionAttestationError,
    attest_onec_platform_build,
)

_RUNTIME_INPUT_SCHEMA_VERSION = 2
_RUNTIME_INPUT_MANIFEST = "runtime-input.json"
_RUNTIME_WORKSPACE = "workspace"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PLATFORM_BUILD = re.compile(r"\d+\.\d+\.\d+(?:\.\d+)?")
PlatformBuildResolver = Callable[[Path, OperationControls], Awaitable[str]]


class InfobaseRuntimeInputError(RuntimeError):
    """A captured infobase cannot be bound safely to the autonomous runtime."""


class InfobaseCaptureStore(Protocol):
    settings: InfobaseIntakeSettings

    async def prepare(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PreparedInfobaseCapture: ...

    def reopen(self) -> PreparedInfobaseCapture: ...

    def cleanup(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PreparedInfobaseRuntimeInput:
    capture: PreparedInfobaseCapture
    workspace_root: Path
    platform_build: str
    baseline_fingerprint: str
    schema_version: int = _RUNTIME_INPUT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != _RUNTIME_INPUT_SCHEMA_VERSION:
            raise ValueError("unsupported selected-infobase runtime-input schema")
        workspace = Path(os.path.realpath(os.path.abspath(self.workspace_root)))
        expected_workspace = self.capture.capture_root / _RUNTIME_WORKSPACE
        if workspace != expected_workspace:
            raise ValueError("selected-infobase runtime workspace is outside the owned capture")
        if _PLATFORM_BUILD.fullmatch(self.platform_build) is None:
            raise ValueError("selected-infobase platform build is invalid")
        if _SHA256.fullmatch(self.baseline_fingerprint) is None:
            raise ValueError("selected-infobase baseline fingerprint is invalid")
        expected = _baseline_fingerprint(self.capture, self.platform_build)
        if expected != self.baseline_fingerprint:
            raise ValueError("selected-infobase baseline fingerprint is stale")
        object.__setattr__(self, "workspace_root", workspace)

    @property
    def manifest_path(self) -> Path:
        return self.capture.capture_root / _RUNTIME_INPUT_MANIFEST

    @property
    def source_origin(self) -> str:
        return self.capture.source_origin

    @property
    def source_revision(self) -> str:
        return self.baseline_fingerprint

    def manifest_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "capture_fingerprint": self.capture.capture_fingerprint,
            "destination_identity": self.capture.destination_identity,
            "workspace": {"relative_root": _RUNTIME_WORKSPACE},
            "platform_build": self.platform_build,
            "baseline_fingerprint": self.baseline_fingerprint,
        }


async def prepare_infobase_runtime_input(
    intake: InfobaseCaptureStore,
    selected: SelectedInfobase,
    credentials: InfobaseCredentials,
    controls: OperationControls,
    *,
    platform_build_resolver: PlatformBuildResolver = attest_onec_platform_build,
) -> PreparedInfobaseRuntimeInput:
    """Capture one selected DEV/TEST base and bind it to an owned mutable workspace."""

    build = await _resolve_platform_build(
        intake.settings.onec_executable,
        controls,
        platform_build_resolver,
    )
    capture = await intake.prepare(selected, credentials, controls)
    try:
        workspace = _materialize_workspace(capture)
        prepared = PreparedInfobaseRuntimeInput(
            capture,
            workspace,
            build,
            _baseline_fingerprint(capture, build),
        )
        _persist_runtime_input(prepared)
    except BaseException as exc:
        try:
            intake.cleanup()
        except Exception as cleanup_exc:  # noqa: BLE001
            exc.add_note(
                "selected-infobase capture cleanup also failed after runtime-input preparation "
                f"failure: {type(cleanup_exc).__name__}"
            )
        raise
    return prepared


async def reopen_infobase_runtime_input(
    intake: InfobaseCaptureStore,
    controls: OperationControls,
    *,
    platform_build_resolver: PlatformBuildResolver = attest_onec_platform_build,
) -> PreparedInfobaseRuntimeInput:
    """Reopen the immutable baseline and its existing mutable workspace without recapture."""

    capture = intake.reopen()
    prepared = _read_runtime_input(capture)
    _validate_mutable_workspace(prepared.workspace_root)
    current_build = await _resolve_platform_build(
        intake.settings.onec_executable,
        controls,
        platform_build_resolver,
    )
    if current_build != prepared.platform_build:
        raise InfobaseRuntimeInputError(
            "configured 1C platform build changed since selected-infobase capture"
        )
    return prepared


def local_runtime_config_from_capture(
    template: LocalRuntimeConfig,
    capture: PreparedInfobaseCapture,
    *,
    selected_existing_extension_name: str | None = None,
    expected_source_fingerprint: str | None = None,
) -> LocalRuntimeConfig:
    """Bind one verified capture directly to the compatibility runtime contract.

    Product intake must use ``local_runtime_config_from_runtime_input`` so autonomous edits are
    isolated from the immutable capture baseline. Existing-extension selection is trusted intake
    input; when selected, its captured fingerprint fixes an extension-only mutation policy.
    """

    return _bind_capture_runtime_config(
        template,
        capture,
        capture.base_source_root,
        capture.source_revision,
        selected_existing_extension_name=selected_existing_extension_name,
        expected_source_fingerprint=expected_source_fingerprint,
    )


async def local_runtime_config_from_runtime_input(
    template: LocalRuntimeConfig,
    prepared: PreparedInfobaseRuntimeInput,
    controls: OperationControls,
    *,
    selected_existing_extension_name: str | None = None,
    expected_source_fingerprint: str | None = None,
    platform_build_resolver: PlatformBuildResolver = attest_onec_platform_build,
) -> LocalRuntimeConfig:
    """Bind the mutable owned workspace only when its immutable baseline remains compatible."""

    executable = template.onec_executable
    if executable is None:
        raise InfobaseRuntimeInputError(
            "selected-infobase runtime requires an explicit 1C executable"
        )
    current_build = await _resolve_platform_build(
        executable,
        controls,
        platform_build_resolver,
    )
    if current_build != prepared.platform_build:
        raise InfobaseRuntimeInputError(
            "runtime 1C platform build differs from the captured selected-infobase baseline"
        )
    _validate_mutable_workspace(prepared.workspace_root)
    return _bind_capture_runtime_config(
        template,
        prepared.capture,
        prepared.workspace_root,
        prepared.baseline_fingerprint,
        selected_existing_extension_name=selected_existing_extension_name,
        expected_source_fingerprint=expected_source_fingerprint,
    )


def _bind_capture_runtime_config(
    template: LocalRuntimeConfig,
    capture: PreparedInfobaseCapture,
    workspace_root: Path,
    source_revision: str,
    *,
    selected_existing_extension_name: str | None,
    expected_source_fingerprint: str | None,
) -> LocalRuntimeConfig:
    target = _capture_existing_extension_target(
        capture,
        selected_existing_extension_name,
        expected_source_fingerprint,
    )
    if target is not None and template.extension_source_root is not None:
        raise InfobaseRuntimeInputError(
            "selected existing extension cannot share intake with a separate extension template"
        )
    try:
        updated = template.with_overrides(
            workspace_root=workspace_root,
            preexisting_extensions=capture.extensions,
            change_mode=(ChangeMode.EXTENSION_ONLY if target is not None else None),
            allow_direct_fallback=(False if target is not None else None),
            existing_extension_mutation_target=target,
        )
        return replace(
            updated,
            source_origin=capture.source_origin,
            source_revision=source_revision,
        )
    except LocalRuntimeConfigError as exc:
        if target is None:
            raise
        raise InfobaseRuntimeInputError(
            "captured existing-extension target cannot be bound to the runtime policy"
        ) from exc


def _capture_existing_extension_target(
    capture: PreparedInfobaseCapture,
    extension_name: str | None,
    expected_source_fingerprint: str | None,
) -> ExistingExtensionMutationTarget | None:
    if extension_name is None:
        if expected_source_fingerprint is not None:
            raise InfobaseRuntimeInputError(
                "expected extension fingerprint requires an explicit selected extension name"
            )
        return None
    if not isinstance(extension_name, str) or not extension_name.strip():
        raise InfobaseRuntimeInputError(
            "selected existing extension name must be non-empty trusted text"
        )
    key = extension_name.strip().casefold()
    matches = tuple(item for item in capture.extensions if item.name.casefold() == key)
    if len(matches) != 1:
        raise InfobaseRuntimeInputError(
            "selected existing extension is absent or ambiguous in the captured effective manifest"
        )
    selected = matches[0]
    fingerprint = selected.source_fingerprint
    if fingerprint is None:
        raise InfobaseRuntimeInputError(
            "selected existing extension capture has no authoritative source fingerprint"
        )
    if expected_source_fingerprint is not None:
        try:
            expected = ExistingExtensionMutationTarget(
                selected.name,
                expected_source_fingerprint,
            )
        except EffectiveConfigurationError as exc:
            raise InfobaseRuntimeInputError(
                "selected existing extension expected fingerprint is invalid"
            ) from exc
        if expected.expected_source_fingerprint != fingerprint:
            raise InfobaseRuntimeInputError(
                "selected existing extension fingerprint differs from the captured baseline"
            )
    return ExistingExtensionMutationTarget(selected.name, fingerprint)


async def _resolve_platform_build(
    executable: Path,
    controls: OperationControls,
    resolver: PlatformBuildResolver,
) -> str:
    try:
        value = await resolver(executable, controls)
    except PlatformVersionAttestationError as exc:
        raise InfobaseRuntimeInputError(
            "cannot attest the 1C platform build for selected-infobase runtime input"
        ) from exc
    if not isinstance(value, str) or _PLATFORM_BUILD.fullmatch(value.strip()) is None:
        raise InfobaseRuntimeInputError(
            "1C platform build resolver returned an invalid compatibility identity"
        )
    return value.strip()


def _baseline_fingerprint(capture: PreparedInfobaseCapture, platform_build: str) -> str:
    encoded = json.dumps(
        {
            "schema_version": _RUNTIME_INPUT_SCHEMA_VERSION,
            "capture_fingerprint": capture.capture_fingerprint,
            "destination_identity": capture.destination_identity,
            "platform_build": platform_build,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _materialize_workspace(capture: PreparedInfobaseCapture) -> Path:
    destination = capture.capture_root / _RUNTIME_WORKSPACE
    if destination.exists() or destination.is_symlink():
        raise InfobaseRuntimeInputError(
            "selected-infobase mutable workspace already exists; refusing overwrite"
        )
    try:
        shutil.copytree(capture.base_source_root, destination, symlinks=False)
        actual = source_tree_fingerprint(destination)
    except (OSError, EffectiveConfigurationError) as exc:
        try:
            if destination.exists():
                shutil.rmtree(destination)
        except OSError:
            pass
        raise InfobaseRuntimeInputError(
            "could not materialize selected-infobase mutable workspace safely"
        ) from exc
    if actual != capture.base_source_fingerprint:
        try:
            shutil.rmtree(destination)
        except OSError:
            pass
        raise InfobaseRuntimeInputError(
            "selected-infobase mutable workspace does not match captured baseline"
        )
    return destination


def _validate_mutable_workspace(workspace: Path) -> None:
    try:
        source_tree_fingerprint(workspace)
    except EffectiveConfigurationError as exc:
        raise InfobaseRuntimeInputError(
            "selected-infobase mutable workspace is unavailable or unsafe"
        ) from exc


def _persist_runtime_input(prepared: PreparedInfobaseRuntimeInput) -> None:
    path = prepared.manifest_path
    if path.exists() or path.is_symlink():
        raise InfobaseRuntimeInputError(
            "selected-infobase runtime-input manifest already exists; refusing overwrite"
        )
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    payload = (
        json.dumps(
            prepared.manifest_payload(),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise InfobaseRuntimeInputError(
            "could not persist selected-infobase runtime-input manifest"
        ) from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _read_runtime_input(capture: PreparedInfobaseCapture) -> PreparedInfobaseRuntimeInput:
    path = capture.capture_root / _RUNTIME_INPUT_MANIFEST
    try:
        raw_obj: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InfobaseRuntimeInputError(
            "selected-infobase runtime-input manifest is unavailable or invalid"
        ) from exc
    raw = _string_object_dict(raw_obj)
    if raw.get("schema_version") != _RUNTIME_INPUT_SCHEMA_VERSION:
        raise InfobaseRuntimeInputError("selected-infobase runtime-input schema is invalid")
    capture_fingerprint = raw.get("capture_fingerprint")
    destination_identity = raw.get("destination_identity")
    workspace = _string_object_dict(raw.get("workspace"))
    platform_build = raw.get("platform_build")
    baseline_fingerprint = raw.get("baseline_fingerprint")
    if capture_fingerprint != capture.capture_fingerprint:
        raise InfobaseRuntimeInputError(
            "selected-infobase runtime input is bound to a different capture fingerprint"
        )
    if destination_identity != capture.destination_identity:
        raise InfobaseRuntimeInputError(
            "selected-infobase runtime input is bound to a different destination"
        )
    if workspace.get("relative_root") != _RUNTIME_WORKSPACE:
        raise InfobaseRuntimeInputError("selected-infobase runtime workspace identity is invalid")
    if not isinstance(platform_build, str) or _PLATFORM_BUILD.fullmatch(platform_build) is None:
        raise InfobaseRuntimeInputError("selected-infobase runtime platform build is invalid")
    if not isinstance(baseline_fingerprint, str) or _SHA256.fullmatch(baseline_fingerprint) is None:
        raise InfobaseRuntimeInputError("selected-infobase runtime baseline fingerprint is invalid")
    try:
        return PreparedInfobaseRuntimeInput(
            capture,
            capture.capture_root / _RUNTIME_WORKSPACE,
            platform_build,
            baseline_fingerprint,
        )
    except ValueError as exc:
        raise InfobaseRuntimeInputError(str(exc)) from exc


def _string_object_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise InfobaseRuntimeInputError(
            "selected-infobase runtime-input manifest structure is invalid"
        )
    return cast(dict[str, object], value)


__all__ = [
    "InfobaseCaptureStore",
    "InfobaseRuntimeInputError",
    "PlatformBuildResolver",
    "PreparedInfobaseRuntimeInput",
    "local_runtime_config_from_capture",
    "local_runtime_config_from_runtime_input",
    "prepare_infobase_runtime_input",
    "reopen_infobase_runtime_input",
]
