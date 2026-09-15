from __future__ import annotations

import json
import os
import re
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
_INFOBASE_SCOPE_INTERNAL = r'{"#",3d742418-c17b-498b-961b-4d22e573daf6,1}'
_SUPPORTED_SCOPE_NAMES = frozenset(
    {
        "infobase",
        "informationbase",
        "информационнаябаза",
        "информационная база",
        _INFOBASE_SCOPE_INTERNAL.casefold(),
    }
)
_SECRET_PREFIX = ".onec-ai-connection-"
_SCRIPT_PREFIX = ".onec-ai-extension-inspector-"
_FAILURE_CODE = re.compile(r"extension-inspector:[a-z-]+")

_POWERSHELL = r"""
$ErrorActionPreference = "Stop"
$phase = "input"
trap {
    [Console]::Error.WriteLine("extension-inspector:" + $phase)
    exit 1
}
$secretPath = $args[0]
if ([String]::IsNullOrWhiteSpace($secretPath)) { throw "attachment input is unavailable" }
$payload = $null
try {
    $raw = [IO.File]::ReadAllText($secretPath, [Text.Encoding]::UTF8)
    $payload = $raw | ConvertFrom-Json
}
finally {
    Remove-Item -LiteralPath $secretPath -Force -ErrorAction SilentlyContinue
}
if ($null -eq $payload) { throw "attachment input is unavailable" }
$phase = "connection-string"
function Quote-OneC([string]$value) { return '"' + $value.Replace('"', '""') + '"' }
function Get-OneCProperty($object, [string[]]$names) {
    foreach ($name in $names) {
        try {
            return $object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::GetProperty,
                $null,
                $object,
                $null
            )
        }
        catch { }
    }
    throw "1C property is unavailable"
}
function Invoke-OneCMethod($object, [string[]]$names) {
    foreach ($name in $names) {
        try {
            return $object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::InvokeMethod,
                $null,
                $object,
                [object[]]@()
            )
        }
        catch { }
    }
    throw "1C method is unavailable"
}
function Invoke-OneCMethodWithArgument($object, [string[]]$names, $argument) {
    foreach ($name in $names) {
        try {
            return $object.GetType().InvokeMember(
                $name,
                [Reflection.BindingFlags]::InvokeMethod,
                $null,
                $object,
                [object[]]@($argument)
            )
        }
        catch { }
    }
    throw "1C method is unavailable"
}
$connectionString = ""
if ([string]$payload.transport -eq "file") {
    $connectionString = "File=" + (Quote-OneC ([string]$payload.endpoint)) + ";"
}
elseif ([string]$payload.transport -eq "client_server") {
    $reference = [string]$payload.endpoint
    $separator = $reference.IndexOf('\')
    if ($separator -le 0 -or $separator -ge ($reference.Length - 1)) {
        throw "client-server reference is not server\infobase"
    }
    $server = $reference.Substring(0, $separator)
    $infobase = $reference.Substring($separator + 1)
    $connectionString = "Srvr=" + (Quote-OneC $server) + ";Ref=" + (Quote-OneC $infobase) + ";"
}
else { throw "unsupported infobase transport" }
if (-not [String]::IsNullOrEmpty([string]$payload.username)) {
    $connectionString += "Usr=" + (Quote-OneC ([string]$payload.username)) + ";"
}
if (-not [String]::IsNullOrEmpty([string]$payload.password)) {
    $connectionString += "Pwd=" + (Quote-OneC ([string]$payload.password)) + ";"
}
$connector = $null
$connection = $null
try {
    $phase = "connector"
    $connector = New-Object -ComObject "V83.COMConnector"
    $phase = "connect"
    $connection = $connector.Connect($connectionString)
    $phase = "query"
    $manager = Get-OneCProperty $connection @(
        "ConfigurationExtensions",
        "РасширенияКонфигурации"
    )
    $extensions = @(Invoke-OneCMethod $manager @("Get", "Получить"))
    $phase = "state"
    $items = @()
    foreach ($extension in $extensions) {
        $safe = Get-OneCProperty $extension @("SafeMode", "БезопасныйРежим")
        $scopeValue = Get-OneCProperty $extension @("Scope", "ОбластьДействия")
        $scope = [string](Invoke-OneCMethodWithArgument $connection @(
            "ValueToStringInternal",
            "ЗначениеВСтрокуВнутр"
        ) $scopeValue)
        $safeKind = "unsupported"
        $safeBoolean = $null
        $safeProfile = $null
        if ($safe -is [bool]) {
            $safeKind = "boolean"
            $safeBoolean = [bool]$safe
        }
        elseif ($safe -is [string]) {
            $safeKind = "profile"
            $safeProfile = [string]$safe
        }
        $items += [ordered]@{
            name = [string](Get-OneCProperty $extension @("Name", "Имя"))
            active = [bool](Get-OneCProperty $extension @("Active", "Активно"))
            safe_mode_kind = $safeKind
            safe_mode = $safeBoolean
            safe_mode_profile = $safeProfile
            scope = $scope
        }
    }
    $phase = "serialize"
    [ordered]@{
        schema_version = 1
        extensions = @($items | Sort-Object { $_.name.ToLowerInvariant() }, name)
    } | ConvertTo-Json -Compress -Depth 5
}
finally {
    # The owned inspector process is the cleanup boundary. Its confirmed exit releases
    # the COM apartment even when this automation proxy rejects Marshal release calls.
    $connection = $null
    $connector = $null
}
""".strip()


class PowerShellExtensionAttachmentInspector:
    """Read-only official 1C extension-state inspector for a trusted selected infobase."""

    def __init__(
        self,
        runner: ProcessRunner | None = None,
        *,
        powershell_executable: Path = Path("powershell.exe"),
    ) -> None:
        self._runner = runner or AsyncOwnedProcessRunner()
        self._powershell = powershell_executable

    async def inspect(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        names: tuple[str, ...],
        controls: OperationControls,
    ) -> tuple[ExtensionAttachmentState, ...]:
        expected = _normalize_expected_names(names)
        script_path = _stage_inspector_script()
        try:
            secret_path = _stage_secret_payload(selected, credentials)
            try:
                request = ProcessRequest(
                    self._powershell,
                    (
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(script_path),
                        str(secret_path),
                    ),
                )
                try:
                    outcome = await self._runner.run(request, controls)
                except ProcessStartupError as exc:
                    raise InfobaseIntakeError(
                        "1C extension attachment inspector could not start"
                    ) from exc
                if outcome.cancelled:
                    raise InfobaseIntakeError("1C extension attachment inspection was cancelled")
                if outcome.timed_out or not outcome.termination_confirmed:
                    raise InfobaseIntakeError(
                        "1C extension attachment inspection did not terminate cleanly"
                    )
                if (
                    not outcome.started
                    or outcome.exit_code != 0
                    or outcome.stdout_truncated
                    or outcome.stderr_truncated
                ):
                    failure_code = _inspector_failure_code(outcome.stderr)
                    raise InfobaseIntakeError(
                        "1C extension attachment inspection failed without authoritative state "
                        f"({failure_code}, exit={outcome.exit_code})"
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
                _cleanup_transient_file(
                    secret_path,
                    label="1C connection secret",
                )
        finally:
            _cleanup_transient_file(
                script_path,
                label="1C extension inspector script",
            )


class ProductInfobaseIntake:
    """Product intake that requires two identical read-only captures before use."""

    def __init__(
        self,
        settings: InfobaseIntakeSettings,
        *,
        runner: ProcessRunner,
        extension_inspector: PowerShellExtensionAttachmentInspector,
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
    powershell_executable: Path = Path("powershell.exe"),
) -> ProductInfobaseIntake:
    """Compose Product Alpha intake with read-only attachment and stability attestation."""

    shared_runner = runner or AsyncOwnedProcessRunner()
    inspector = PowerShellExtensionAttachmentInspector(
        shared_runner,
        powershell_executable=powershell_executable,
    )
    return ProductInfobaseIntake(
        settings,
        runner=shared_runner,
        extension_inspector=inspector,
    )


def _stage_inspector_script() -> Path:
    return _stage_private_file(
        prefix=_SCRIPT_PREFIX,
        suffix=".ps1",
        payload=(_POWERSHELL + "\n").encode("utf-8-sig"),
        error_message="could not stage transient 1C extension inspector",
    )


def _stage_secret_payload(
    selected: SelectedInfobase,
    credentials: InfobaseCredentials,
) -> Path:
    return _stage_private_file(
        prefix=_SECRET_PREFIX,
        suffix=".json",
        payload=_secret_payload(selected, credentials).encode("utf-8"),
        error_message="could not stage transient 1C connection secret",
    )


def _stage_private_file(
    *,
    prefix: str,
    suffix: str,
    payload: bytes,
    error_message: str,
) -> Path:
    path = Path(tempfile.gettempdir()) / f"{prefix}{uuid4().hex}{suffix}"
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
        raise InfobaseIntakeError(error_message) from exc
    return path


def _cleanup_transient_file(path: Path, *, label: str) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        active_error = sys.exception()
        if active_error is not None:
            active_error.add_note(f"transient {label} cleanup also failed: {type(exc).__name__}")
        else:
            raise InfobaseIntakeError(f"transient {label} cleanup failed") from exc


def _secret_payload(selected: SelectedInfobase, credentials: InfobaseCredentials) -> str:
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
        if not isinstance(scope, str) or scope.strip().casefold() not in _SUPPORTED_SCOPE_NAMES:
            raise InfobaseIntakeError(
                f"configuration extension '{name}' uses unsupported data-separation scope"
            )
        result.append(ExtensionAttachmentState(name, True, True))
    return tuple(sorted(result, key=lambda item: (item.name.casefold(), item.name)))


def _inspector_failure_code(stderr: str) -> str:
    match = _FAILURE_CODE.search(stderr)
    return match.group(0) if match is not None else "extension-inspector:unclassified"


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
    "PowerShellExtensionAttachmentInspector",
    "ProductInfobaseIntake",
    "create_product_infobase_intake",
]
