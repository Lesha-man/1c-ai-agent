from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from tools.onec import OperationControls

from .infobase_intake import (
    ExtensionAttachmentState,
    InfobaseCredentials,
    InfobaseIntake,
    InfobaseIntakeError,
    InfobaseIntakeSettings,
    InfobaseTransport,
    PreparedInfobaseCapture,
    SelectedInfobase,
)
from .onec_cli.process import (
    AsyncOwnedProcessRunner,
    ProcessRequest,
    ProcessRunner,
    ProcessStartupError,
)

_SCHEMA_VERSION = 1
_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}")
_SUPPORTED_SCOPE_NAMES = frozenset(
    {"infobase", "informationbase", "информационнаябаза", "информационная база"}
)
_SECRET_PREFIX = ".onec-ai-connection-"
_AGENT_PREFIX = ".onec-ai-agent-mode-"
_HELPER_MODULE = "integrations.infobase_agent_query"
_HELPER_ERROR_PREFIX = "agent-query-error:"
_HELPER_ERROR_CODES = frozenset(
    {
        "query",
        "unexpected",
        "ssh-startup",
        "ssh-authentication",
        "ssh-shell",
        "options",
        "connect-infobase",
        "extension-properties",
        "extension-properties-json",
        "extension-properties-operation",
        "extension-properties-canceled",
        "extension-properties-command-format",
        "extension-properties-error-type-missing",
        "extension-properties-error-type-unknown",
        "extension-properties-not-connected",
        "extension-properties-not-found",
        "extension-properties-infobase-not-found",
        "extension-properties-access-required",
        "extension-properties-unknown-error",
        "extension-properties-question",
        "extension-properties-dbstru",
        "extension-properties-loading-issue",
        "extension-properties-type-missing",
        "extension-properties-type-unknown",
        "extension-properties-no-success",
        "extension-properties-body",
        "extension-properties-name",
        "extension-properties-active",
        "extension-properties-safe-mode",
        "extension-properties-security-profile",
        "extension-properties-unsafe-action",
        "extension-properties-scope",
        "disconnect-infobase",
    }
)


class AgentModeExtensionAttachmentInspector:
    """Read extension attachment state through Designer Agent Mode, never app runtime code."""

    def __init__(
        self,
        onec_executable: Path,
        runner: ProcessRunner | None = None,
        *,
        python_executable: Path = Path(sys.executable),
    ) -> None:
        self._onec = Path(onec_executable)
        self._runner = runner or AsyncOwnedProcessRunner()
        self._python = Path(python_executable)

    async def inspect(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        names: tuple[str, ...],
        controls: OperationControls,
    ) -> tuple[ExtensionAttachmentState, ...]:
        expected = _normalize_expected_names(names)
        secret_path = _stage_secret_payload(selected, credentials, expected)
        agent_root: Path | None = None
        try:
            try:
                agent_root = Path(tempfile.mkdtemp(prefix=_AGENT_PREFIX))
            except OSError as exc:
                raise InfobaseIntakeError("could not create transient 1C Agent Mode state") from exc
            request = ProcessRequest(
                self._python,
                (
                    "-m",
                    _HELPER_MODULE,
                    str(self._onec),
                    str(agent_root),
                    str(secret_path),
                ),
            )
            try:
                outcome = await self._runner.run(request, controls)
            except ProcessStartupError as exc:
                raise InfobaseIntakeError(
                    "1C Designer agent extension-state inspector could not start"
                ) from exc
            if outcome.cancelled:
                raise InfobaseIntakeError(
                    "1C Designer agent extension-state inspection was cancelled"
                )
            if outcome.timed_out or not outcome.termination_confirmed:
                raise InfobaseIntakeError(
                    "1C Designer agent extension-state inspection did not terminate cleanly"
                )
            if (
                not outcome.started
                or outcome.exit_code != 0
                or outcome.stdout_truncated
                or outcome.stderr_truncated
            ):
                code = _helper_error_code(outcome.stderr)
                raise InfobaseIntakeError(
                    "1C Designer agent extension-state inspection failed "
                    f"without authoritative state (helper stage: {code})"
                )
            states = _parse_output(outcome.stdout)
            actual = {item.name.casefold() for item in states}
            if actual != {item.casefold() for item in expected}:
                raise InfobaseIntakeError(
                    "authoritative attachment state differs from dumped extension set"
                )
            by_name = {item.name.casefold(): item for item in states}
            return tuple(by_name[name.casefold()] for name in expected)
        finally:
            cleanup_errors: list[OSError] = []
            try:
                secret_path.unlink(missing_ok=True)
            except OSError as exc:
                cleanup_errors.append(exc)
            if agent_root is not None and agent_root.exists():
                try:
                    shutil.rmtree(agent_root)
                except OSError as exc:
                    cleanup_errors.append(exc)
            if cleanup_errors:
                active_error = sys.exception()
                if active_error is not None:
                    active_error.add_note(
                        "transient 1C Agent Mode state cleanup also failed: "
                        f"{type(cleanup_errors[0]).__name__}"
                    )
                else:
                    raise InfobaseIntakeError(
                        "transient 1C Agent Mode state cleanup failed"
                    ) from cleanup_errors[0]


class ProductInfobaseIntake:
    """Product intake that requires two identical read-only captures before use."""

    def __init__(
        self,
        settings: InfobaseIntakeSettings,
        *,
        runner: ProcessRunner,
        extension_inspector: AgentModeExtensionAttachmentInspector,
    ) -> None:
        self.settings = settings
        self._runner = runner
        self._extension_inspector = extension_inspector
        self._primary = InfobaseIntake(
            settings,
            runner=runner,
            extension_inspector=extension_inspector,
        )

    async def prepare(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PreparedInfobaseCapture:
        verifier: InfobaseIntake | None = None
        try:
            primary = await self._primary.prepare(selected, credentials, controls)
            await self._attest_empty_extension_set(primary, selected, credentials, controls)
            token = uuid4().hex
            verification_settings = InfobaseIntakeSettings(
                self.settings.onec_executable,
                self.settings.capture_root.with_name(
                    f".{self.settings.capture_root.name}.stability-{token}"
                ),
                self.settings.evidence_root / f"stability-{token}",
            )
            verifier = InfobaseIntake(
                verification_settings,
                runner=self._runner,
                extension_inspector=self._extension_inspector,
            )
            repeated = await verifier.prepare(selected, credentials, controls)
            if repeated.capture_fingerprint != primary.capture_fingerprint:
                raise InfobaseIntakeError(
                    "selected infobase changed during capture stability attestation"
                )
            await self._attest_empty_extension_set(repeated, selected, credentials, controls)
            verifier.cleanup()
            return primary
        except BaseException as exc:
            if verifier is not None and verifier.settings.capture_root.exists():
                try:
                    verifier.cleanup()
                except (InfobaseIntakeError, OSError) as cleanup_exc:
                    exc.add_note(
                        f"stability capture cleanup also failed: {type(cleanup_exc).__name__}"
                    )
            if self.settings.capture_root.exists():
                try:
                    self._primary.cleanup()
                except (InfobaseIntakeError, OSError) as cleanup_exc:
                    exc.add_note(
                        f"primary capture cleanup also failed: {type(cleanup_exc).__name__}"
                    )
            raise

    async def _attest_empty_extension_set(
        self,
        capture: PreparedInfobaseCapture,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> None:
        if capture.extensions:
            return
        await self._extension_inspector.inspect(selected, credentials, (), controls)

    def reopen(self) -> PreparedInfobaseCapture:
        return self._primary.reopen()

    def cleanup(self) -> None:
        self._primary.cleanup()


def create_product_infobase_intake(
    settings: InfobaseIntakeSettings,
    *,
    runner: ProcessRunner | None = None,
    python_executable: Path = Path(sys.executable),
) -> ProductInfobaseIntake:
    """Compose Product Alpha intake with Agent Mode attachment and stability attestation."""

    shared_runner = runner or AsyncOwnedProcessRunner()
    inspector = AgentModeExtensionAttachmentInspector(
        settings.onec_executable,
        shared_runner,
        python_executable=python_executable,
    )
    return ProductInfobaseIntake(
        settings,
        runner=shared_runner,
        extension_inspector=inspector,
    )


def _helper_error_code(stderr: str) -> str:
    for line in reversed(stderr.splitlines()):
        if line.startswith(_HELPER_ERROR_PREFIX):
            code = line.removeprefix(_HELPER_ERROR_PREFIX)
            if code in _HELPER_ERROR_CODES:
                return code
    return "unclassified"


def _stage_secret_payload(
    selected: SelectedInfobase,
    credentials: InfobaseCredentials,
    extensions: tuple[str, ...],
) -> Path:
    payload = _secret_payload(selected, credentials, extensions).encode("utf-8")
    path = Path(tempfile.gettempdir()) / f"{_SECRET_PREFIX}{uuid4().hex}.json"
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise InfobaseIntakeError("could not stage transient 1C connection secret") from exc
    return path


def _secret_payload(
    selected: SelectedInfobase,
    credentials: InfobaseCredentials,
    extensions: tuple[str, ...],
) -> str:
    if selected.transport is InfobaseTransport.FILE:
        assert selected.file_path is not None
        endpoint = str(selected.file_path)
    else:
        assert selected.client_server_ref is not None
        endpoint = selected.client_server_ref
        separator = endpoint.find("\\")
        if separator <= 0 or separator == len(endpoint) - 1:
            raise InfobaseIntakeError("client-server infobase reference must be server\\infobase")
    return json.dumps(
        {
            "schema_version": _SCHEMA_VERSION,
            "transport": selected.transport.value,
            "endpoint": endpoint,
            "username": credentials.username,
            "password": credentials.password,
            "extensions": list(extensions),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _parse_output(raw: str) -> tuple[ExtensionAttachmentState, ...]:
    if not raw.strip():
        raise InfobaseIntakeError("1C extension attachment inspector returned no state")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InfobaseIntakeError(
            "1C extension attachment inspector returned invalid JSON"
        ) from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != _SCHEMA_VERSION
        or not isinstance(payload.get("extensions"), list)
    ):
        raise InfobaseIntakeError("1C extension attachment inspector schema is invalid")

    result: list[ExtensionAttachmentState] = []
    seen: set[str] = set()
    for value in payload["extensions"]:
        if not isinstance(value, dict):
            raise InfobaseIntakeError("1C extension attachment state entry is invalid")
        name = value.get("name")
        active = value.get("active")
        safe_kind = value.get("safe_mode_kind")
        safe_mode = value.get("safe_mode")
        safe_profile = value.get("safe_mode_profile")
        unsafe_action_protection = value.get("unsafe_action_protection")
        scope = value.get("scope")
        if not isinstance(name, str) or _IDENTIFIER.fullmatch(name) is None:
            raise InfobaseIntakeError("1C extension attachment name is invalid")
        key = name.casefold()
        if key in seen:
            raise InfobaseIntakeError("1C extension attachment state contains duplicate names")
        seen.add(key)
        if active is not True:
            raise InfobaseIntakeError(
                f"configuration extension '{name}' is inactive and cannot be reproduced safely"
            )
        if safe_kind != "boolean" or safe_mode is not True or safe_profile is not None:
            raise InfobaseIntakeError(
                f"configuration extension '{name}' uses an unsupported safe-mode policy"
            )
        if unsafe_action_protection is not True:
            raise InfobaseIntakeError(
                f"configuration extension '{name}' disables unsafe-action protection"
            )
        if not isinstance(scope, str) or scope.strip().casefold() not in _SUPPORTED_SCOPE_NAMES:
            raise InfobaseIntakeError(
                f"configuration extension '{name}' uses unsupported data-separation scope"
            )
        result.append(ExtensionAttachmentState(name, True, True))
    return tuple(sorted(result, key=lambda item: (item.name.casefold(), item.name)))


def _normalize_expected_names(names: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(names, tuple):
        raise InfobaseIntakeError("expected extension names must be a tuple")
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        if not isinstance(name, str) or _IDENTIFIER.fullmatch(name) is None:
            raise InfobaseIntakeError("expected extension name is invalid")
        key = name.casefold()
        if key in seen:
            raise InfobaseIntakeError("expected extension names contain duplicates")
        seen.add(key)
        result.append(name)
    return tuple(sorted(result, key=lambda item: (item.casefold(), item)))


__all__ = [
    "AgentModeExtensionAttachmentInspector",
    "ProductInfobaseIntake",
    "create_product_infobase_intake",
]
