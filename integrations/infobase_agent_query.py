from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import paramiko  # type: ignore[import-untyped]

_SCHEMA_VERSION = 1
_HOST = "127.0.0.1"
_STARTUP_TIMEOUT_SECONDS = 15.0
_COMMAND_TIMEOUT_SECONDS = 30.0
_PROMPT = b"designer> "
_RECEIVE_CHUNK_SIZE = 65_536
_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}")
_EXTENSION_PROPERTY_ERROR_TYPES = {
    "commandformaterror": "extension-properties-command-format",
    "designernotconnectedtoinfobase": "extension-properties-not-connected",
    "extensionnotfound": "extension-properties-not-found",
    "infobasenotfound": "extension-properties-infobase-not-found",
    "administrationaccessrightrequired": "extension-properties-access-required",
    "unknownerror": "extension-properties-unknown-error",
}
_EXTENSION_PROPERTY_RESPONSE_TYPES = {
    "question": "extension-properties-question",
    "dbstru": "extension-properties-dbstru",
    "loading-issue": "extension-properties-loading-issue",
}
_RETRYABLE_ALL_EXTENSION_ERRORS = frozenset(
    {
        "extension-properties-operation",
        "extension-properties-command-format",
        "extension-properties-error-type-missing",
        "extension-properties-error-type-unknown",
        "extension-properties-unknown-error",
        "extension-properties-question",
        "extension-properties-dbstru",
        "extension-properties-loading-issue",
        "extension-properties-type-missing",
        "extension-properties-type-unknown",
    }
)
_EXTENSION_PROPERTY_ERROR_CODES = frozenset(
    {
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
    }
)


class AgentQueryError(RuntimeError):
    def __init__(self, message: str, *, code: str = "query") -> None:
        super().__init__(message)
        self.code = code


def _read_secret(path: Path) -> dict[str, object]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AgentQueryError("agent input is unavailable") from exc
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise AgentQueryError("agent input schema is invalid")
    payload = cast(dict[str, object], raw)
    if payload.get("schema_version") != _SCHEMA_VERSION:
        raise AgentQueryError("agent input schema is invalid")
    return payload


def _require_text(payload: dict[str, object], name: str, *, allow_empty: bool = False) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or (not allow_empty and not value):
        raise AgentQueryError("agent input schema is invalid")
    if "\x00" in value or "\r" in value or "\n" in value:
        raise AgentQueryError("agent input contains an unsafe string")
    return value


def _extension_hints(payload: dict[str, object]) -> tuple[str, ...]:
    raw = payload.get("extensions")
    if not isinstance(raw, list):
        raise AgentQueryError("agent extension hint set is invalid")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or _IDENTIFIER.fullmatch(item) is None:
            raise AgentQueryError("agent extension hint is invalid")
        key = item.casefold()
        if key in seen:
            raise AgentQueryError("agent extension hint set contains duplicates")
        seen.add(key)
        result.append(item)
    return tuple(result)


def _pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((_HOST, 0))
        return int(probe.getsockname()[1])


def _designer_arguments(
    payload: dict[str, object],
    port: int,
    host_key: Path,
    base_dir: Path,
) -> list[str]:
    transport = _require_text(payload, "transport")
    endpoint = _require_text(payload, "endpoint")
    username = _require_text(payload, "username", allow_empty=True)
    password = _require_text(payload, "password", allow_empty=True)
    if password and not username:
        raise AgentQueryError("agent input credentials are invalid")
    if transport == "file":
        connection = ["/F", endpoint]
    elif transport == "client_server":
        connection = ["/S", endpoint]
    else:
        raise AgentQueryError("agent input transport is invalid")
    del username, password
    return [
        "DESIGNER",
        *connection,
        "/AgentMode",
        "/AgentPort",
        str(port),
        "/AgentListenAddress",
        _HOST,
        "/AgentSSHHostKey",
        str(host_key),
        "/AgentBaseDir",
        str(base_dir),
    ]


def _receive_until_prompt(channel: Any) -> bytes:
    payload = bytearray()
    try:
        while not payload.endswith(_PROMPT):
            chunk = cast(bytes, channel.recv(_RECEIVE_CHUNK_SIZE))
            if not chunk:
                raise AgentQueryError("Designer agent shell closed unexpectedly")
            payload.extend(chunk)
    except TimeoutError as exc:
        raise AgentQueryError("Designer agent command timed out") from exc
    return bytes(payload[: -len(_PROMPT)])


def _exec(channel: Any, command: str) -> str:
    channel.sendall((command + "\n").encode("utf-8"))
    decoded = _receive_until_prompt(channel).decode("utf-8", errors="replace")
    lines = decoded.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if lines and lines[0].strip() == command:
        lines = lines[1:]
    return "\n".join(lines).strip()


def _open_shell(client: Any) -> Any:
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        raise AgentQueryError(
            "Designer agent SSH transport is unavailable",
            code="ssh-shell",
        )
    try:
        channel = transport.open_session(timeout=_COMMAND_TIMEOUT_SECONDS)
    except (OSError, ValueError, paramiko.SSHException) as exc:
        raise AgentQueryError("Designer agent SSH shell failed", code="ssh-shell") from exc
    try:
        channel.settimeout(_COMMAND_TIMEOUT_SECONDS)
        # Designer Agent Mode is a command shell, not a terminal. Some 1C SSH servers
        # reject PTY requests, so invoke the shell directly instead of requesting one.
        channel.invoke_shell()
        _receive_until_prompt(channel)
    except AgentQueryError as exc:
        channel.close()
        raise AgentQueryError(str(exc), code="ssh-shell") from exc
    except (OSError, ValueError, paramiko.SSHException) as exc:
        channel.close()
        raise AgentQueryError("Designer agent SSH shell failed", code="ssh-shell") from exc
    return channel


def _run_command(channel: Any, command: str, code: str) -> str:
    try:
        return _exec(channel, command)
    except (AgentQueryError, OSError, ValueError, paramiko.SSHException) as exc:
        raise AgentQueryError(f"Designer agent {code} stage failed", code=code) from exc


def _require_stage_success(channel: Any, command: str, code: str) -> None:
    try:
        _require_success(_run_command(channel, command, code))
    except AgentQueryError as exc:
        raise AgentQueryError(f"Designer agent {code} stage failed", code=code) from exc


def _messages(raw: str) -> list[dict[str, object]]:
    decoder = json.JSONDecoder()
    offset = 0
    messages: list[dict[str, object]] = []
    while True:
        while offset < len(raw) and raw[offset].isspace():
            offset += 1
        if offset >= len(raw):
            break
        try:
            payload, offset = decoder.raw_decode(raw, offset)
        except json.JSONDecodeError as exc:
            raise AgentQueryError("Designer agent returned invalid JSON") from exc
        if not isinstance(payload, list):
            raise AgentQueryError("Designer agent JSON response is invalid")
        for item in payload:
            if not isinstance(item, dict) or any(not isinstance(key, str) for key in item):
                raise AgentQueryError("Designer agent JSON message is invalid")
            messages.append(cast(dict[str, object], item))
    return messages


def _require_success(raw: str) -> list[dict[str, object]]:
    messages = _messages(raw)
    if any(item.get("type") in {"error", "canceled"} for item in messages):
        raise AgentQueryError("Designer agent operation failed")
    if not any(item.get("type") == "success" for item in messages):
        raise AgentQueryError("Designer agent operation did not confirm success")
    return messages


def _normal_key(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())


def _message_field(message: dict[str, object], *names: str) -> object | None:
    expected = {_normal_key(name) for name in names}
    for key, value in message.items():
        if _normal_key(key) in expected:
            return value
    return None


def _body_map(body: object) -> dict[str, object]:
    if isinstance(body, dict):
        if any(not isinstance(key, str) for key in body):
            raise AgentQueryError("Designer agent extension-info body is invalid")
        return {_normal_key(key): value for key, value in body.items()}
    if isinstance(body, str):
        result: dict[str, object] = {}
        for raw_line in body.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if ":" not in line:
                raise AgentQueryError("Designer agent extension-info text body is invalid")
            key, value = line.split(":", 1)
            normalized = _normal_key(key.strip())
            if not normalized or normalized in result:
                raise AgentQueryError("Designer agent extension-info text body is invalid")
            result[normalized] = value.strip()
        if not result:
            raise AgentQueryError("Designer agent extension-info text body is invalid")
        return result
    raise AgentQueryError("Designer agent extension-info body is invalid")


def _field(body: dict[str, object], *names: str) -> object | None:
    for name in names:
        key = _normal_key(name)
        if key in body:
            return body[key]
    return None


def _bool_value(value: object, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"yes", "true", "1"}:
            return True
        if normalized in {"no", "false", "0"}:
            return False
    raise AgentQueryError(f"Designer agent {label} value is unsupported")


def _optional_text(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AgentQueryError(f"Designer agent {label} value is unsupported")
    stripped = value.strip()
    return stripped or None


def _extension_operation_error_code(messages: list[dict[str, object]]) -> str:
    if any(item.get("type") in {"canceled", "cancel"} for item in messages):
        return "extension-properties-canceled"
    for item in messages:
        if item.get("type") != "error":
            continue
        error_type = _message_field(item, "error-type", "error_type", "errorType")
        if error_type is None:
            return "extension-properties-error-type-missing"
        if not isinstance(error_type, str) or not error_type.strip():
            return "extension-properties-error-type-unknown"
        return _EXTENSION_PROPERTY_ERROR_TYPES.get(
            _normal_key(error_type),
            "extension-properties-error-type-unknown",
        )
    return "extension-properties-operation"


def _extension_response_type_error_code(messages: list[dict[str, object]]) -> str:
    allowed_types = {"extension-info", "success", "log", "progress"}
    for item in messages:
        response_type = item.get("type")
        if response_type in allowed_types:
            continue
        if response_type is None:
            return "extension-properties-type-missing"
        if not isinstance(response_type, str) or not response_type.strip():
            return "extension-properties-type-unknown"
        normalized = response_type.strip().casefold()
        return _EXTENSION_PROPERTY_RESPONSE_TYPES.get(
            normalized,
            "extension-properties-type-unknown",
        )
    return "extension-properties-operation"


def _extension_info(raw: str) -> dict[str, object]:
    try:
        messages = _messages(raw)
    except AgentQueryError as exc:
        raise AgentQueryError(
            "Designer agent extension-properties JSON is invalid",
            code="extension-properties-json",
        ) from exc
    if any(item.get("type") in {"error", "canceled", "cancel"} for item in messages):
        raise AgentQueryError(
            "Designer agent extension-properties operation failed",
            code=_extension_operation_error_code(messages),
        )
    allowed_types = {"extension-info", "success", "log", "progress"}
    if any(item.get("type") not in allowed_types for item in messages):
        raise AgentQueryError(
            "Designer agent extension-properties operation returned an unexpected response",
            code=_extension_response_type_error_code(messages),
        )
    extension_messages = [item for item in messages if item.get("type") == "extension-info"]
    if (
        messages
        and not extension_messages
        and not any(item.get("type") == "success" for item in messages)
    ):
        raise AgentQueryError(
            "Designer agent extension-properties did not return terminal state",
            code="extension-properties-no-success",
        )

    extensions: list[dict[str, object]] = []
    for item in extension_messages:
        try:
            body = _body_map(item.get("body"))
        except AgentQueryError as exc:
            raise AgentQueryError(
                "Designer agent extension-properties body is unsupported",
                code="extension-properties-body",
            ) from exc
        name = _field(body, "name", "extension", "extension-name")
        active = _field(body, "active")
        safe_mode = _field(body, "safe-mode", "safe_mode")
        scope = _field(body, "scope")
        security_profile = _field(
            body,
            "security-profile-name",
            "security_profile_name",
            "security-profile",
        )
        unsafe_action = _field(
            body,
            "unsafe-action-protection",
            "unsafe_action_protection",
        )
        if not isinstance(name, str) or not name.strip():
            raise AgentQueryError(
                "Designer agent extension name is invalid",
                code="extension-properties-name",
            )
        try:
            active_value = _bool_value(active, "active")
        except AgentQueryError as exc:
            raise AgentQueryError(
                "Designer agent extension active value is unsupported",
                code="extension-properties-active",
            ) from exc
        try:
            safe_mode_value = _bool_value(safe_mode, "safe-mode")
        except AgentQueryError as exc:
            raise AgentQueryError(
                "Designer agent extension safe-mode value is unsupported",
                code="extension-properties-safe-mode",
            ) from exc
        try:
            security_profile_value = _optional_text(security_profile, "security profile")
        except AgentQueryError as exc:
            raise AgentQueryError(
                "Designer agent extension security profile is unsupported",
                code="extension-properties-security-profile",
            ) from exc
        try:
            unsafe_action_value = _bool_value(unsafe_action, "unsafe-action")
        except AgentQueryError as exc:
            raise AgentQueryError(
                "Designer agent extension unsafe-action value is unsupported",
                code="extension-properties-unsafe-action",
            ) from exc
        if not isinstance(scope, str) or not scope.strip():
            raise AgentQueryError(
                "Designer agent extension scope is invalid",
                code="extension-properties-scope",
            )
        extensions.append(
            {
                "name": name.strip(),
                "active": active_value,
                "safe_mode_kind": "boolean",
                "safe_mode": safe_mode_value,
                "safe_mode_profile": security_profile_value,
                "unsafe_action_protection": unsafe_action_value,
                "scope": scope.strip(),
            }
        )
    return {"schema_version": _SCHEMA_VERSION, "extensions": extensions}


def _extension_items(result: dict[str, object]) -> list[dict[str, object]]:
    raw = result.get("extensions")
    if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
        raise AgentQueryError(
            "Designer agent normalized extension state is invalid",
            code="extension-properties-operation",
        )
    return cast(list[dict[str, object]], raw)


def _extension_properties_by_name(
    channel: Any,
    hints: tuple[str, ...],
) -> dict[str, object]:
    extensions: list[dict[str, object]] = []
    for hint in hints:
        result = _extension_info(
            _run_command(
                channel,
                f"config extensions properties get --extension {hint}",
                "extension-properties",
            )
        )
        items = _extension_items(result)
        if len(items) != 1 or items[0].get("name") != hint:
            raise AgentQueryError(
                "Designer agent per-extension state does not match requested extension",
                code="extension-properties-name",
            )
        extensions.extend(items)
    return {"schema_version": _SCHEMA_VERSION, "extensions": extensions}


def _extension_properties(channel: Any, hints: tuple[str, ...]) -> dict[str, object]:
    raw = _run_command(
        channel,
        "config extensions properties get --all-extensions",
        "extension-properties",
    )
    try:
        return _extension_info(raw)
    except AgentQueryError as exc:
        if not hints or exc.code not in _RETRYABLE_ALL_EXTENSION_ERRORS:
            raise
    # Some 8.3.27 builds reject the all-extension property form when extensions exist.
    # The source capture already enumerated all extension names with /DumpConfigToFiles
    # -AllExtensions; query each of those safe identifiers authoritatively for attachment state.
    return _extension_properties_by_name(channel, hints)


def _connect(
    payload: dict[str, object],
    port: int,
    host_key: Any,
    process: subprocess.Popen[bytes],
) -> Any:
    username = _require_text(payload, "username", allow_empty=True)
    password = _require_text(payload, "password", allow_empty=True)
    client = paramiko.SSHClient()
    try:
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.get_host_keys().add(f"[{_HOST}]:{port}", host_key.get_name(), host_key)
        deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AgentQueryError(
                    "Designer agent exited before SSH became ready",
                    code="ssh-startup",
                )
            try:
                client.connect(
                    hostname=_HOST,
                    port=port,
                    username=username,
                    password=password,
                    allow_agent=False,
                    look_for_keys=False,
                    timeout=1.0,
                    banner_timeout=2.0,
                    auth_timeout=2.0,
                )
                return client
            except (
                paramiko.AuthenticationException,
                paramiko.BadHostKeyException,
            ) as exc:
                raise AgentQueryError(
                    "Designer agent SSH authentication failed",
                    code="ssh-authentication",
                ) from exc
            except (OSError, paramiko.SSHException) as exc:
                last_error = exc
                time.sleep(0.1)
        raise AgentQueryError(
            "Designer agent SSH did not become ready",
            code="ssh-startup",
        ) from last_error
    except BaseException:
        client.close()
        raise


def query(
    onec_executable: Path,
    run_root: Path,
    secret_path: Path,
) -> dict[str, object]:
    payload = _read_secret(secret_path)
    hints = _extension_hints(payload)
    if not run_root.is_dir():
        raise AgentQueryError("owned Agent Mode run root is unavailable")
    process: subprocess.Popen[bytes] | None = None
    client: Any | None = None
    channel: Any | None = None
    try:
        host_key_path = run_root / "host-key.pem"
        host_key = paramiko.RSAKey.generate(2048)
        host_key.write_private_key_file(str(host_key_path))
        agent_base = run_root / "agent-base"
        agent_base.mkdir()
        port = _pick_port()
        process = subprocess.Popen(
            [
                str(onec_executable),
                *_designer_arguments(payload, port, host_key_path, agent_base),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        client = _connect(payload, port, host_key, process)
        channel = _open_shell(client)
        _run_command(channel, "options set --output-format=json", "options")
        _require_stage_success(channel, "common connect-ib", "connect-infobase")
        try:
            result = _extension_properties(channel, hints)
        except AgentQueryError as exc:
            if exc.code in _EXTENSION_PROPERTY_ERROR_CODES:
                raise
            raise AgentQueryError(
                "Designer agent extension-properties stage failed",
                code="extension-properties",
            ) from exc
        _require_stage_success(channel, "common disconnect-ib", "disconnect-infobase")
        return result
    finally:
        if channel is not None:
            channel.close()
        if client is not None:
            client.close()
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5.0)
        shutil.rmtree(run_root, ignore_errors=True)


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        return 2
    try:
        result = query(Path(argv[1]), Path(argv[2]), Path(argv[3]))
    except AgentQueryError as exc:
        sys.stderr.write(f"agent-query-error:{exc.code}\n")
        return 1
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        paramiko.SSHException,
    ):
        sys.stderr.write("agent-query-error:unexpected\n")
        return 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
