from __future__ import annotations

import json
from typing import Any, cast

import paramiko  # type: ignore[import-untyped]
import pytest

from integrations.infobase_agent_query import (
    AgentQueryError,
    _connect,
    _exec,
    _extension_info,
    _open_shell,
    _require_success,
    main,
)


class _ShellChannel:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.sent: list[bytes] = []

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)

    def recv(self, size: int) -> bytes:
        del size
        return self.chunks.pop(0)


def test_exec_reuses_interactive_shell_and_strips_echo_and_prompt() -> None:
    channel = _ShellChannel(
        [
            b'common connect-ib\r\n[{"type":"success"}]\r\n',
            b"designer> ",
            b"config extensions properties get --all-extensions\r\n[]\r\n",
            b"designer> ",
        ]
    )

    connected = _exec(channel, "common connect-ib")
    properties = _exec(channel, "config extensions properties get --all-extensions")

    assert channel.sent == [
        b"common connect-ib\n",
        b"config extensions properties get --all-extensions\n",
    ]
    assert connected == '[{"type":"success"}]'
    assert properties == "[]"
    assert channel.chunks == []


class _InteractiveChannel:
    def __init__(self, *, shell_error: Exception | None = None) -> None:
        self.shell_error = shell_error
        self.timeout: float | None = None
        self.invoke_shell_calls = 0
        self.close_calls = 0
        self.chunks = [b"designer> "]

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def invoke_shell(self) -> None:
        self.invoke_shell_calls += 1
        if self.shell_error is not None:
            raise self.shell_error

    def recv(self, size: int) -> bytes:
        del size
        return self.chunks.pop(0)

    def close(self) -> None:
        self.close_calls += 1


class _ShellTransport:
    def __init__(self, channel: _InteractiveChannel) -> None:
        self.channel = channel
        self.open_timeouts: list[float] = []

    def is_active(self) -> bool:
        return True

    def open_session(self, *, timeout: float) -> _InteractiveChannel:
        self.open_timeouts.append(timeout)
        return self.channel


class _ShellClient:
    def __init__(self, channel: _InteractiveChannel) -> None:
        self.transport = _ShellTransport(channel)

    def get_transport(self) -> _ShellTransport:
        return self.transport


def test_open_shell_invokes_designer_shell_without_requesting_pty() -> None:
    channel = _InteractiveChannel()
    client = _ShellClient(channel)

    opened = _open_shell(client)

    assert opened is channel
    assert client.transport.open_timeouts == [30.0]
    assert channel.timeout == 30.0
    assert channel.invoke_shell_calls == 1
    assert channel.close_calls == 0


def test_open_shell_classifies_paramiko_failure_and_closes_channel() -> None:
    channel = _InteractiveChannel(shell_error=paramiko.SSHException("shell rejected"))

    with pytest.raises(AgentQueryError, match="SSH shell failed") as captured:
        _open_shell(_ShellClient(channel))

    assert captured.value.code == "ssh-shell"
    assert channel.close_calls == 1


class _HostKeys:
    def add(self, hostname: str, key_type: str, host_key: object) -> None:
        del hostname, key_type, host_key


class _RejectingClient:
    def __init__(self) -> None:
        self.connect_calls = 0
        self.close_calls = 0
        self.host_keys = _HostKeys()

    def set_missing_host_key_policy(self, policy: object) -> None:
        del policy

    def get_host_keys(self) -> _HostKeys:
        return self.host_keys

    def connect(self, **kwargs: object) -> None:
        del kwargs
        self.connect_calls += 1
        raise paramiko.AuthenticationException("invalid credentials")

    def close(self) -> None:
        self.close_calls += 1


class _PendingProcess:
    def poll(self) -> None:
        return None


class _HostKey:
    def get_name(self) -> str:
        return "ssh-rsa"


def test_connect_does_not_retry_authentication_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _RejectingClient()
    monkeypatch.setattr(paramiko, "SSHClient", lambda: client)

    with pytest.raises(AgentQueryError, match="authentication failed"):
        _connect(
            {"username": "developer", "password": "wrong"},
            1543,
            _HostKey(),
            cast(Any, _PendingProcess()),
        )

    assert client.connect_calls == 1
    assert client.close_calls == 1


def test_main_emits_only_safe_stage_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fail_query(*args: object) -> dict[str, object]:
        del args
        raise AgentQueryError("sensitive internal detail", code="connect-infobase")

    monkeypatch.setattr("integrations.infobase_agent_query.query", _fail_query)

    assert main(["helper", "onec", "run-root", "secret"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "agent-query-error:connect-infobase\n"
    assert "sensitive internal detail" not in captured.err


def _payload(body: dict[str, object]) -> str:
    return json.dumps(
        [
            {"type": "extension-info", "body": body},
            {"type": "success", "message": "ok"},
        ]
    )


def _extension_body() -> dict[str, object]:
    return {
        "name": "Existing",
        "active": "yes",
        "safe-mode": "yes",
        "security-profile-name": "",
        "unsafe-action-protection": "yes",
        "scope": "infobase",
    }


def test_extension_info_normalizes_agent_json_shape() -> None:
    result = _extension_info(_payload(_extension_body()))

    assert result == {
        "schema_version": 1,
        "extensions": [
            {
                "name": "Existing",
                "active": True,
                "safe_mode_kind": "boolean",
                "safe_mode": True,
                "safe_mode_profile": None,
                "unsafe_action_protection": True,
                "scope": "infobase",
            }
        ],
    }


def test_extension_info_accepts_concatenated_agent_json_batches() -> None:
    raw = json.dumps([{"type": "extension-info", "body": _extension_body()}]) + json.dumps(
        [{"type": "success", "message": "ok"}]
    )

    result = _extension_info(raw)

    assert result["extensions"] == [
        {
            "name": "Existing",
            "active": True,
            "safe_mode_kind": "boolean",
            "safe_mode": True,
            "safe_mode_profile": None,
            "unsafe_action_protection": True,
            "scope": "infobase",
        }
    ]


def test_extension_info_accepts_camel_case_agent_keys() -> None:
    result = _extension_info(
        _payload(
            {
                "Name": "Existing",
                "Active": True,
                "SafeMode": True,
                "SecurityProfileName": "",
                "UnsafeActionProtection": True,
                "Scope": "infobase",
            }
        )
    )

    extension = result["extensions"]
    assert isinstance(extension, list)
    assert extension[0]["name"] == "Existing"


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        json.dumps([{"type": "error", "message": "boom"}]),
        json.dumps([{"type": "extension-info", "body": {}}]),
    ],
)
def test_agent_success_contract_fails_closed(raw: str) -> None:
    with pytest.raises(AgentQueryError):
        _require_success(raw)


def test_extension_info_requires_authoritative_fields() -> None:
    with pytest.raises(AgentQueryError, match="safe-mode"):
        _extension_info(
            _payload(
                {
                    "name": "Existing",
                    "active": "yes",
                    "scope": "infobase",
                }
            )
        )
